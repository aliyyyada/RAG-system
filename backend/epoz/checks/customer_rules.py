"""Правила инструкции заказчика и доказательства из документов одной проверки."""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.flags import get_flag
from epoz import loader, okpd2, okved2
from epoz.checks import ens
from epoz.checks.customer_llm import compare_delivery, compare_okpd2_name, review_goz_clause
from epoz.checks.extract import DAYS_RE, payment_clauses
from epoz.checks.pkg import FileData, clean_text
from epoz.checks.rules import CLARIFY, FAIL, INSUFFICIENT, NOT_REQUIRED, OK, WARN, Ctx, Res
from epoz.checks.textutil import INN_RE, KPP_RE, md_tables, norm_ws, parse_ru_number, sq

NOTE = r"пояснительная\s+записка"
CONDITIONS = r"^основные\s+условия\s+закупки\s*$"
COMPETITION = r"^конкурентный лист(?:\s+и\s+заключение|\s+к\s+заявке|\s*$)"
CONTRACT = r"^(?:договорное\s+письмо|договор\s*(?:№|поставки|оказания|подряда))|настоящее письмо считать договорным"
REQUEST_TITLE = r"запрос\s+(?:КП|цен|коммерческих предложений)|ЗКП"
REQUEST_ACTION = (
    r"(?:прошу|просим)[^\n]{0,150}(?:направить|предоставить)"
    r"[^\n]{0,50}(?:коммерческое|ценовое) предложение"
)
DECLARED_ATTACHMENTS = r"^приложения\s*:\s*([\s\S]+?)(?=^\s*(?:основные условия закупки\s*$|--- стр\. |#{1,6}[ \t])|\Z)"
CONDITION_FIELDS = {
    "Предмет": r"предмет\s+(?:договора|закупки)",
    "Объём": r"объ[её]м\s+закупаемой",
    "Срок исполнения": r"срок\s+исполнения\s+договора",
    "Оплата": r"форма,\s*сроки\s+и\s+порядок\s+оплаты|условия\s+оплаты",
    "ОКПД2": r"окпд\s*2",
    "Место поставки": r"место\s+поставки",
    "Срок поставки": r"условия\s+и\s+сроки.*поставки",
    "Цена договора": r"сведения\s+о\s+цене\s+договора",
}


def _match(pattern: str, text: str) -> re.Match[str] | None:
    return re.search(pattern, text, re.I | re.M)


def _find(ctx: Ctx, pattern: str) -> FileData | None:
    if any(f.logical_id for f in ctx.files):
        role = {
            NOTE: "note",
            CONDITIONS: "conditions",
            COMPETITION: "competition",
            CONTRACT: "contract",
        }.get(pattern)
        if role:
            return ctx.first_ok(role)
    return next((f for f in ctx.files if f.ok and _match(pattern, f.text)), None)


def _field(file: FileData | None, pattern: str) -> tuple[str, str] | None:
    if file is None:
        return None
    for table in file.tables:
        for row in table:
            for label, value in zip(row, row[1:], strict=False):
                if _match(pattern, label) and value.strip():
                    return label, norm_ws(value)
    return None


def _evidence(res: Res, file: FileData, text: str, *, width: int = 170) -> dict[str, Any]:
    result = file.quote(text[:55], width=width)
    if result not in res.quotes:
        res.quotes.append(result)
    return result


def _available(ctx: Ctx, res: Res) -> None:
    res.values["available_files"] = [
        {"file": f.name, "file_id": f.id, "role": f.role, "parse_status": f.parse_status}
        for f in ctx.files
    ]


def _unresolved(file: FileData) -> bool:
    return not file.ok or file.role_unresolved


def _missing(ctx: Ctx, res: Res, label: str, note: str, required: bool = False) -> None:
    _available(ctx, res)
    unresolved = any(not f.ok or f.role == "other" for f in ctx.files)
    res.add(label, INSUFFICIENT if required and unresolved else FAIL if required else CLARIFY, note)


def _conditions_result(
    ctx: Ctx, res: Res, conditions: FileData | None, note: FileData | None
) -> None:
    if conditions is None:
        declared = note and _match(r"приложение\s*№\s*1\s*:\s*основные условия закупки", note.text)
        if declared and note:
            _evidence(res, note, declared.group(0))
        _missing(
            ctx,
            res,
            "Основные условия закупки",
            "Основные условия среди доступных файлов не обнаружены.",
            bool(declared),
        )
        return
    for label in ("Предмет", "Объём", "Срок исполнения", "Оплата"):
        field = _field(conditions, CONDITION_FIELDS[label])
        if field is None:
            res.add(label, INSUFFICIENT, f"Не удалось извлечь поле «{label}» из основных условий.")
            continue
        heading, value = field
        status = OK
        if label == "Объём" and not _match(r"\d[\d\s.,]*\(\s*[а-яё][а-яё\s-]*\)", value):
            status = INSUFFICIENT
        res.add(label, status, value, _evidence(res, conditions, heading))


SUPPLIER = re.compile(
    r"(?:заключени[яеи] договора.{1,300}?\s+с|поставщика.{0,100}?:)\s*"
    r'(?:ООО|АО|ПАО|ИП)\s*(?:[А-Яа-я]{1,12}\s+){0,3}["«“]([^"»”]+)["»”]'
    r"[^;]{0,70}?ИНН\s*[:№]?\s*(\d{10}|\d{12})\b",
    re.I,
)
REGISTRY = r"выписка\s+из\s+(?:егрюл|единого\s+государственного\s+реестра\s+юридических\s+лиц)|выгрузка[^\n]*АС\s+ФЗД"
ORG_FIELDS = {
    "ИНН": INN_RE,
    "КПП": KPP_RE,
    "ОГРН": re.compile(r"\bОГРН\s*[:№]?\s*(\d{13})\b", re.I),
    "Адрес": re.compile(r"(?:адрес места нахождения|юридический адрес)\s*:\s*([^;\n]+)", re.I),
}


def _registry_address_key(value: str) -> tuple[str, ...]:
    aliases = {"обл": "область", "зд": "дом", "д": "дом", "оф": "офис", "ул": "улица", "г": "город"}
    parts = [aliases.get(part, part) for part in re.findall(r"[а-яё\d]+", value.casefold())]
    house = [parts[i + 1] for i, part in enumerate(parts[:-1]) if part == "дом"]
    office = [parts[i + 1] for i, part in enumerate(parts[:-1]) if part == "офис"]
    if len(parts) < 8 or not re.fullmatch(r"\d{6}", parts[0]) or len(house) != 1 or len(office) > 1:
        return ()
    return (parts[0], house[0], *office, *sorted(parts[1:]))


def _registry(ctx: Ctx, res: Res, note: FileData) -> None:
    if note.logical_id:
        from epoz.checks.registry import compare_registry

        compare_registry(ctx, res, note)
        return
    sources = [
        f
        for f in ctx.files
        if f.ok and f.identity != note.identity and _match(REGISTRY, f.text[:4000])
    ]
    unresolved = [file for file in ctx.files if file.role == "registry" and file not in sources]
    for file in unresolved:
        res.add(
            "Выписка ЕГРЮЛ",
            INSUFFICIENT,
            f"«{file.name}»: не удалось прочитать выписку или подтвердить её вид по заголовку.",
        )
    if not sources:
        if unresolved:
            return
        status = INSUFFICIENT if any(_unresolved(f) for f in ctx.files) else NOT_REQUIRED
        res.add(
            "Реквизиты поставщика",
            status,
            "В читаемых файлах не найдена выписка ЕГРЮЛ или выгрузка АС ФЗД. Инструкция предусматривает сверку при наличии сведений.",
        )
        return
    supplier = SUPPLIER.search(norm_ws(note.text))
    if not supplier:
        res.add(
            "Реквизиты поставщика",
            INSUFFICIENT,
            "Из записки не извлечены имя и ИНН выбранного поставщика.",
        )
        return
    company, inn = supplier.groups()
    _evidence(res, note, supplier.group(0))
    note_block = re.split(
        r"как с единственным поставщиком|обоснование закупки",
        norm_ws(note.text)[supplier.start() :],
        maxsplit=1,
        flags=re.I,
    )[0]
    for source in sources:
        registry_text = re.split(
            r"сведения (?:о лице,? имеющем право|об учредителях|об участниках|о держателе реестра)",
            source.text,
            maxsplit=1,
            flags=re.I,
        )[0]
        registry_text = re.sub(r"[ 	]*\|[ 	]*", " ", registry_text)
        org_numbers: dict[str, set[str]] = defaultdict(set)
        for label, length in (("ИНН", 10), ("КПП", 9)):
            for match in re.finditer(
                rf"\|\s*{label}\s+юридического лица\s*\|\s*(\d{{{length}}})\s*\|", source.text, re.I
            ):
                org_numbers[label].add(match[1])
        org_numbers["ИНН"].update(
            re.sub(r"\s+", "", match[1])
            for match in re.finditer(
                r"\bИНН[ \t]*((?:\d[ \t]*){10})(?![ \t]*\d)", source.text[:1400], re.I
            )
        )
        inns = org_numbers["ИНН"] or {m.group(1) for m in INN_RE.finditer(registry_text)}
        name_matches = bool(_named_quotes(source, company))
        ogrn = ORG_FIELDS["ОГРН"].search(note_block)
        source_ogrns = {m.group(1) for m in ORG_FIELDS["ОГРН"].finditer(registry_text)}
        if len(inns) != 1 or not (
            inn in inns or (name_matches and ogrn and source_ogrns == {ogrn[1]})
        ):
            res.add(
                "Реквизиты поставщика",
                INSUFFICIENT,
                f"Не удалось однозначно связать документ «{source.name}» с поставщиком из записки.",
            )
            continue
        for label, pattern in ORG_FIELDS.items():
            a = {norm_ws(m[1]) for m in pattern.finditer(note_block)}
            b = org_numbers.get(label) or {norm_ws(m[1]) for m in pattern.finditer(registry_text)}
            if label == "Адрес":
                explicit = set(
                    re.findall(
                        r"(?im)^\|\s*\d+\s*\|\s*адрес юридического лица\s*\|\s*([^|\r\n]+)\|",
                        source.text,
                    )
                )
                if explicit:
                    b = {norm_ws(value) for value in explicit}
            if label == "Адрес" and not b:
                b = {
                    norm_ws(m[1])
                    for m in re.finditer(
                        r"адрес юридического лица(?:[ \t]*:[ \t]*|[ \t\r\n]+)([^\n]+)",
                        registry_text,
                        re.I,
                    )
                }
            if len(a) != 1 or len(b) != 1:
                res.add(
                    label,
                    INSUFFICIENT,
                    f"Нет однозначного значения поля в записке или в документе «{source.name}».",
                )
                continue
            left, right = next(iter(a)), next(iter(b))
            _evidence(res, note, left)
            quote = _evidence(res, source, right)
            same = sq(left) == sq(right)
            if label == "Адрес" and not same:
                left_address = _registry_address_key(left)
                same = bool(left_address and left_address == _registry_address_key(right))
            status = (
                OK
                if same
                else INSUFFICIENT
                if label == "Адрес" or note.scanned or source.scanned
                else FAIL
            )
            res.add(label, status, f"Записка: {left}. {source.name}: {right}.", quote)


def _note_result(ctx: Ctx, res: Res, note: FileData | None, competition: FileData | None) -> None:
    if note is None:
        _missing(
            ctx,
            res,
            "Пояснительная записка",
            "Уточните основание закупки и обязательность пояснительной записки.",
        )
        return
    res.add("Наличие записки", OK, quote=_evidence(res, note, "Пояснительная записка"))
    for label, pattern in (
        (
            "Обоснование выбора поставщика",
            r"^2\.\s*обоснование выбора поставщика[^:\n]*:\s*(\S[^\n]*)",
        ),
        (
            "Обоснование потребности и ГОЗ",
            r"^3\.\s*закупка осуществляется в целях\s*:\s*(\S[^\n]*)",
        ),
    ):
        m = _match(pattern, note.text)
        res.add(
            label,
            OK if m else INSUFFICIENT,
            m.group(1) if m else "Поле не извлечено.",
            _evidence(res, note, m.group(0)) if m else None,
        )
    _registry(ctx, res, note)
    _competition_result(ctx, res, note, competition)
    declared = _match(DECLARED_ATTACHMENTS, note.text)
    if not declared:
        res.add("Приложения", INSUFFICIENT, "В записке не извлечён перечень приложений.")
        return
    listing = declared[1]
    matches = [
        ("Основные условия закупки", r"^основные условия закупки\s*$", "Основные условия закупки"),
        ("Проект договора", CONTRACT, "Проект договора"),
    ]
    for label, pattern, mention in matches:
        if mention.casefold() not in listing.casefold():
            continue
        file = _find(ctx, pattern)
        proof = _match(pattern, file.text) if file else None
        res.add(
            label,
            OK if proof else INSUFFICIENT,
            f"Найдено в «{file.name}»." if proof else "Заявленный документ не подтверждён.",
            _evidence(res, file, proof[0]) if file and proof else None,
        )
    invoices = defaultdict(list)
    for file, section in _offer_sections(ctx):
        for header in OFFER_HEADER.finditer(section):
            number = _match(r"№\s*([\w/-]+)", header[0])
            if number:
                invoices[_invoice_key(number[1])].append((file, header[0]))
    for match in re.finditer(
        r"сч[её]т\s*(?:№\s*)?([\w/-]+)\s+от\s+(\d{2}\.\d{2}\.\d{4})", listing, re.I
    ):
        number, date = match.groups()
        candidates = invoices[_invoice_key(number)]
        months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
        day, month, year = date.split(".")
        spelled = f"{int(day)} {months[int(month) - 1]} {year}" if 1 <= int(month) <= 12 else ""
        entry = next(
            (
                (file, header)
                for file, header in candidates
                if date in header or (spelled and spelled in header.casefold())
            ),
            None,
        )
        if entry:
            file, header = entry
            res.add(
                f"Счёт №{number}",
                OK,
                f"Номер и дата {date} подтверждены в «{file.name}».",
                _evidence(res, file, header),
            )
        elif candidates:
            file, header = candidates[0]
            res.add(
                f"Счёт №{number}",
                INSUFFICIENT,
                f"Номер найден в «{file.name}», дата {date} не подтверждена.",
                _evidence(res, file, header),
            )
        else:
            res.add(
                f"Счёт №{number}",
                INSUFFICIENT,
                f"Счёт от {date} не найден среди извлечённых предложений.",
            )
    references = re.finditer(
        r"\b(запрос\s+КП|СоЗ)\s*(?:№\s*)?((?=[\w./()–—-]*\d)[\w./()–—-]+)"
        r"(?:\s+от\s+(\d{2}\.\d{2}\.\d{4}))?",
        listing,
        re.I,
    )
    sources = list(_attachment_texts(ctx, note))
    for reference in references:
        label, number, date = reference.groups()
        number = number.rstrip(".")
        is_soz = label.casefold() == "соз"
        identifier = _attachment_number_pattern(number)
        if is_soz:
            pattern = identifier
        else:
            when = rf"\s*(?:от\s*)?{re.escape(date)}" if date else ""
            pattern = (
                rf"^[ \t]*(?:#+[ \t]*)?(?:{REQUEST_TITLE})[ \t]*(?:№[ \t]*)?{identifier}{when}"
            )
        proof = next(
            ((file, match[0]) for file, text in sources if (match := _match(pattern, text))),
            None,
        )
        if proof:
            proof_file, excerpt = proof
            res.add(
                f"{label} №{number}",
                OK,
                f"Номер найден в «{proof_file.name}».",
                _evidence(res, proof_file, clean_text(excerpt)),
            )
        elif is_soz:
            unreadable = [file.name for file in ctx.files if _unresolved(file)]
            res.add(
                f"{label} №{number}",
                INSUFFICIENT if unreadable else FAIL,
                "Номер не найден. Не удалось прочитать или классифицировать: "
                + ", ".join(unreadable)
                + "."
                if unreadable
                else "Номер указан только в перечне приложений. СоЗ в пакете отсутствует.",
                _evidence(res, note, reference[0]),
            )
            if not unreadable:
                res.summary = f"СоЗ №{number} указан в перечне приложений, но отсутствует в пакете."
        else:
            absent = (
                all(not _unresolved(file) for file in ctx.files)
                and _find_request(ctx, note) is None
            )
            res.add(
                f"{label} №{number}",
                FAIL if absent else INSUFFICIENT,
                "Запрос указан в перечне приложений, но отсутствует в пакете."
                if absent
                else "Текст запроса с указанными реквизитами не найден.",
                _evidence(res, note, reference[0]),
            )


def _attachment_number_pattern(number: str) -> str:
    parts = {
        "-": r"[ \t]*[-–—][ \t]*",
        "–": r"[ \t]*[-–—][ \t]*",
        "—": r"[ \t]*[-–—][ \t]*",
        "(": r"[ \t]*\([ \t]*",
        ")": r"[ \t]*\)[ \t]*",
        "/": r"[ \t]*/[ \t]*",
        ".": r"[ \t]*\.[ \t]*",
    }
    key = "".join(parts.get(char, re.escape(char)) for char in number)
    return rf"(?<![\w/–—-]){key}(?![\w/–—-]|\.\d)"


def _attachment_texts(ctx: Ctx, note: FileData | None):
    for file in ctx.files:
        if not file.ok:
            continue
        text = file.source_text or file.text
        if note is not None and file.identity == note.identity:
            listing = _match(DECLARED_ATTACHMENTS, text)
            if listing:
                # Перечень приложений даёт ссылку на документ. Его текст ищем отдельно.
                text = text[: listing.start()] + "\n" + text[listing.end() :]
        yield file, text


def _find_request(ctx: Ctx, note: FileData | None) -> tuple[FileData, str] | None:
    title = rf"^[ \t]*(?:#+[ \t]*)?(?:{REQUEST_TITLE})(?=[ \t]*(?:[:№]|\d|на\b|по\b|$))[^\n]*"
    for file, text in _attachment_texts(ctx, note):
        for page in re.split(r"(?m)^--- стр\. \d+ ---[ \t]*$", text):
            body = _match(title, page) or _match(REQUEST_ACTION, page)
            if body:
                # У встроенного запроса проверяем его условия, а не условия соседних документов.
                if file.role != "request":
                    section = re.split(
                        r"(?im)\n(?:#+[ \t]*)?(?:основные условия закупки|"
                        r"приложение[ \t]+№|конкурентный лист|сч[её]т на оплату)",
                        page[body.start() :],
                        maxsplit=1,
                    )[0]
                    file = replace(file, text=clean_text(section))
                return file, clean_text(body[0])
        if file.role == "request" and (note is None or file.identity != note.identity):
            return file, ""
    return None


def _competition_result(
    ctx: Ctx, res: Res, note: FileData | None, competition: FileData | None
) -> None:
    if competition:
        title = _match(COMPETITION + r"[^\n]*", competition.text)
        if title:
            res.add("Конкурентный лист", OK, quote=_evidence(res, competition, title.group(0)))
        return
    declared = note and _match(
        r"(?im)\bприложения\s*:\s*(?P<list>[\s\S]+?)(?:^основные условия закупки|\Z)", note.text
    )
    mention = declared and _match(r"конкурентный лист[^;\n]*", declared.group("list"))
    if mention and note:
        _evidence(res, note, mention.group(0))
    if mention:
        _missing(
            ctx,
            res,
            "Конкурентный лист",
            "В перечне приложений указан конкурентный лист, среди доступных файлов лист не обнаружен.",
            True,
        )
        return
    message = (
        "Уточните обязательность конкурентного листа по применимой методике "
        "и наличие его внутри приложений."
    )
    if (ctx.run.params or {}).get("procurement_type") == "sole_supplier":
        message = (
            "Указан единственный поставщик. Подтвердите по основанию закупки "
            "и методике расчёта НМЦ, требуется ли конкурентный лист."
        )
    _missing(ctx, res, "Конкурентный лист", message)


def _quantity(value: str, unit: str) -> tuple[Decimal, str] | None:
    number = parse_ru_number(value)
    if number is None:
        return None
    key = re.sub(r"[\s.]", "", unit.casefold())
    if key in {"г", "грамм", "граммов", "кг", "килограмм", "килограммов"}:
        return number / 1000 if key in {"г", "грамм", "граммов"} else number, "кг"
    if key in {"шт", "штука", "штук", "штуки"}:
        return number, "шт"
    if key in {"уп", "упак", "упаковка", "упаковок", "упаковки"}:
        return number, "уп"
    return None


def _conditions_quantity(value: str) -> tuple[Decimal, str] | None:
    m = _match(r"^([\d\s.,]+)\s*(?:\([^)]*\)\s*)?([а-яё]+)\.?\s*$", value)
    return _quantity(*m.groups()) if m else None


def _ordinal(row: list[str]) -> int | None:
    if row and (number := re.fullmatch(r"(\d+)\.?", row[0].strip())):
        return int(number.group(1))
    return None


def _column_rows(file: FileData | None, patterns: tuple[str, ...], *, allow_partial: bool = False):
    if file is None:
        return
    indices: tuple[int, ...] = ()
    width = 0
    last: int | None = None
    for table in file.tables:
        if not table:
            continue
        start = 0
        first = _ordinal(table[0])
        is_continuation = (
            indices and last is not None and first == last + 1 and len(table[0]) == width
        )
        if not is_continuation:
            indices = ()
            last = None
            for row_no, header in enumerate(table[:5]):
                names = [sq(cell) for cell in header]
                found = tuple(
                    next((i for i, cell in enumerate(names) if _match(pattern, cell)), -1)
                    for pattern in patterns
                )
                if -1 not in found and len(set(found)) == len(found):
                    indices, start, width = found, row_no + 1, len(header)
                    break
        if not indices:
            continue
        for row in table[start:]:
            number = _ordinal(row)
            if number is not None:
                last = number
            if max(indices) < len(row):
                cells = tuple(row[i] for i in indices)
                if allow_partial or all(cells):
                    yield row, cells


def _columns(file: FileData | None, patterns: tuple[str, ...]):
    for _, cells in _column_rows(file, patterns):
        yield cells


def _row_evidence(res: Res, file: FileData, row: list[str]) -> dict[str, Any]:
    return _evidence(res, file, "| " + " | ".join(row) + " |", width=1000)


def _contract_quantities(
    contract: FileData | None,
) -> list[tuple[list[str], tuple[Decimal, str]]]:
    values = []
    for row, (unit, value) in _column_rows(contract, (r"^ед\.?изм", r"кол-?во|количеств")):
        quantity = _quantity(value, unit)
        if quantity is not None:
            values.append((row, quantity))
    return values


def _compare_quantity(
    res: Res, conditions: FileData | None, contract: FileData | None, subject_matches: bool
) -> None:
    source = _field(conditions, CONDITION_FIELDS["Объём"])
    rows = _contract_quantities(contract)
    expected = _conditions_quantity(source[1]) if source else None
    if (
        not conditions
        or not contract
        or not source
        or not expected
        or not rows
        or any(q[1] != expected[1] for _, q in rows)
    ):
        res.add(
            "Сопоставление объёмов",
            INSUFFICIENT,
            "Нужен общий объём основных условий и полная табличная спецификация в сопоставимых единицах.",
        )
        return
    total = sum(q[0] for _, q in rows)
    _evidence(res, conditions, source[0])
    for row, _ in rows:
        _row_evidence(res, contract, row)
    status = (
        OK
        if total == expected[0]
        else INSUFFICIENT
        if conditions.scanned or contract.scanned or not subject_matches
        else FAIL
    )
    res.add(
        "Сопоставление объёмов",
        status,
        f"Основные условия: {expected[0]} {expected[1]}. Сумма строк спецификации: {total} {expected[1]}.",
    )


def _contract_value(contract: FileData | None, pattern: str) -> str | None:
    match = _match(pattern, contract.text) if contract else None
    return norm_ws(match.group(1)) if match else None


def _compare_conditions(
    res: Res, conditions: FileData | None, contract: FileData | None, fields: tuple[str, ...]
) -> None:
    patterns = {
        "Оплата": r"^\s*\d+\.\s+условия оплаты\s*:\s*([^\n]+)",
        "Срок поставки": r"^\s*\d+\.\s+срок поставки продукции\s*:\s*([^\n]+)",
        "Срок исполнения": r"((?:договор|договорное письмо|спецификация)\s+вступает в силу[^\n]+?действует до[^\n]+)",
    }
    for label in fields:
        source = _field(conditions, CONDITION_FIELDS[label])
        target = _contract_value(contract, patterns[label])
        if not conditions or not contract or not source or not target:
            res.add(
                label,
                INSUFFICIENT,
                "Не извлечены однозначные значения из основных условий и договора.",
            )
            continue
        _evidence(res, conditions, source[0])
        _evidence(res, contract, target)
        left = sq(source[1]).rstrip(".")
        right = sq(target).rstrip(".")
        if label == "Срок исполнения":
            left, right = (re.sub(r'["«»“”]', "", value) for value in (left, right))
        if left == right:
            res.add(label, OK, f"Условие совпадает: {target}")
        else:
            res.add(
                label,
                INSUFFICIENT,
                f"Основные условия: {source[1]} Договор: {target} Нужна проверка смысловой эквивалентности.",
            )


async def _check_payment_appendix(
    ctx: Ctx,
    res: Res,
    conditions: FileData | None,
    contract: FileData | None,
) -> None:
    field = _field(conditions, CONDITION_FIELDS["ОКПД2"])
    if not field or not contract or not conditions:
        return
    codes = set(re.findall(r"(?<![.\d])\d{2}(?:\.\d{2,3})*(?![.\d])", field[1]))
    payments = [
        (clause, match)
        for clause in payment_clauses(contract.text)
        if _match(r"(?: с| со| от) (?:даты|дня|момента) .{0,80}(?:при[её]мк|при[её]моч)", clause)
        for match in DAYS_RE.finditer(clause)
    ]
    for code in sorted(codes):
        limit = await ctx.app14_limit(code)
        if limit is None:
            continue
        _reference(
            res,
            "Приложение №14 ЕПоЗ",
            limit["code"],
            f"{limit['name']}. {limit['term']}",
        )
        _evidence(res, conditions, field[0])
        if len(payments) != 1 or not (payments[0][1][2] or "").lower().startswith("календарн"):
            res.add(
                "Срок оплаты по Приложению №14",
                INSUFFICIENT,
                "Для автоматического сопоставления нужен однозначный срок в календарных днях с даты приёмки.",
            )
            continue
        clause, match = payments[0]
        days = int(match[1])
        if _match(r"конкретный срок|решением", limit["term"]):
            res.add(
                "Срок оплаты по Приложению №14",
                INSUFFICIENT,
                "Конкретный срок нужно подтвердить решением уполномоченного органа.",
                _evidence(res, contract, clause),
            )
            continue
        status = OK if days <= limit["days"] else INSUFFICIENT if contract.scanned else FAIL
        res.add(
            "Срок оплаты по Приложению №14",
            status,
            f"В документе «{contract.name}»: {days} календарных дней с приёмки. Предел по коду {limit['code']}: {limit['days']} дней.",
            _evidence(res, contract, clause),
        )


def _goz(res: Res, note: FileData | None) -> str | None:
    m = note and _match(r"^3\.\s*закупка осуществляется в целях\s*:\s*([^\n]+)", note.text)
    if m and note:
        text = m.group(1)
        category = (
            "неГОЗ"
            if _match(r"\bне\s*гоз\b", text)
            else "ГОЗ"
            if _match(r"\bгоз\b|государственн\w+ оборонн\w+ заказ", text)
            else None
        )
        if category:
            res.add("Категория закупки", OK, category, _evidence(res, note, m.group(0)))
            return category
    res.add(
        "Категория закупки",
        CLARIFY,
        "В п. 3 пояснительной записки не найдена явно указанная категория ГОЗ/неГОЗ.",
    )
    return None


def _contract_kind(contract: FileData | None) -> tuple[str, str] | None:
    if not contract:
        return None
    m = _match(
        r"(?:^|\n)\s*(?:проект\s+)?(договорное\s+письмо|договор\s*(?:№|поставки|оказания|подряда))",
        contract.text,
    )
    if m:
        return (
            "Договорное письмо" if "письмо" in m.group(1).casefold() else "Проект договора",
            m.group(1),
        )
    letter = _match(r"настоящее письмо считать договорным", contract.text)
    return ("Договорное письмо", letter.group(0)) if letter else None


def _check_contract_form(
    res: Res,
    code: str,
    note: FileData | None,
    contract: FileData | None,
) -> None:
    classification = Res()
    category = _goz(classification, note)
    kind = _contract_kind(contract)
    res.quotes.extend(classification.quotes)
    if kind and contract:
        _evidence(res, contract, kind[1])
    if code == "4.2" and (category == "неГОЗ" or (kind and kind[0] == "Проект договора")):
        res.add(
            "Применимость приказа №155к",
            NOT_REQUIRED,
            "Приказ относится к договорному письму по ГОЗ.",
        )
        return
    if not contract or not kind:
        res.add("Выбор формы", CLARIFY, "Нужно установить вид договорного документа.")
        return
    if not category:
        res.add("Выбор формы", CLARIFY, "Нужна документально подтверждённая категория ГОЗ/неГОЗ.")
        return
    goz = category == "ГОЗ"
    if kind[0] == "Проект договора":
        _check_705_form(res, code, contract, goz)
        return
    source = "Приказ №155к от 18.02.2025" if goz else "Приказ №582к от 18.06.2024"
    appendix = "Приложение" if goz else "Приложение №1"
    _reference(
        res,
        source,
        appendix,
        "Для договорного письма по ГОЗ применяется новая редакция по №155к; для коммерческой закупки сохраняется приложение №1 к №582к.",
    )
    text = norm_ws(contract.text)
    markers = [
        (
            "Оферта заказчика",
            r"настоящее письмо считать договорным.{0,100}оферт[ыа].{0,70}чтз[-–— ]уралтра[kк]",
        ),
        ("Акцепт отгрузкой", r"по отгрузке.{0,100}акцептом оферты"),
        (
            "Условия передачи продукции",
            r"датой исполнения.{0,90}обязательств по поставке продукции",
        ),
    ]
    if goz:
        markers.extend(
            [
                ("Условия расчёта по ГОЗ", r"без открытия отдельного сч[её]та поставщиком"),
                ("Документ качества ОТК", r"документом качества отк поставщика"),
                (
                    "Гарантийный срок для претензий",
                    r"претензии к качеству продукции.{0,100}гарантийного срока",
                ),
            ]
        )
    if code == "4.3":
        offer = _match(markers[0][1], text)
        if offer:
            res.add(
                "Форма заказчика",
                OK,
                f"В документе найдена оферта заказчика. Эталон: {source}, {appendix.lower()}.",
                _evidence(res, contract, offer[0]),
            )
        else:
            res.add(
                "Форма заказчика или поставщика",
                INSUFFICIENT,
                "В тексте не подтверждён признак оферты заказчика.",
            )
        return
    for label, pattern in markers:
        match = _match(pattern, text)
        res.add(
            label,
            OK if match else INSUFFICIENT,
            "Формулировка найдена."
            if match
            else "Формулировка не подтверждена. Проверьте раздел документа.",
            _evidence(res, contract, match[0]) if match else None,
        )
    res.add(
        "Полнота сверки формы",
        INSUFFICIENT,
        "Проверены признаки типового письма. Состав обязательных условий и допустимые изменения требуют подтверждения.",
    )


def _check_705_form(res: Res, code: str, contract: FileData, goz: bool) -> None:
    appendix = "Приложение №1" if goz else "Приложение №2"
    form = r"4\s*\.\s*2" if goz else r"2"
    _reference(
        res,
        "Приказ №705к от 19.07.2024",
        appendix,
        "Полученная форма используется как эталон сверки. В приказе указан срок до 31.12.2024.",
    )
    if code == "4.3":
        match = _match(rf"\bформа\s*[-–—]\s*пр\.?\s*{form}\s*[аa]\b", contract.text)
        if match:
            res.add(
                "Форма заказчика",
                OK,
                f"Найден код формы из {appendix.lower()}.",
                _evidence(res, contract, match[0]),
            )
        else:
            res.add(
                "Форма заказчика или поставщика",
                INSUFFICIENT,
                f"В договоре не подтверждён код формы из {appendix.lower()}.",
            )
        return
    sections = (
        "Предмет договора",
        "Сроки и порядок поставки",
        "Качество и комплектность поставки",
        "Тара и консервация",
        "Техническая и товаросопроводительная документация",
        "Цена и порядок расчёта",
        "Форс-мажор",
        "Ответственность сторон и решение споров",
        "Другие условия",
        "Антикоррупционная оговорка",
        "Срок действия договора",
        "Юридические адреса и реквизиты сторон",
    )
    headings = {
        (int(m[1]), sq(m[2])): m[2]
        for m in re.finditer(
            r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?(\d{1,2})\.[ \t]*([^\n]+)", contract.text
        )
    }
    for number, title in enumerate(sections, 1):
        heading = headings.get((number, sq(title)))
        if heading:
            res.add(f"{number}. {title}", OK, quote=_evidence(res, contract, heading))
        else:
            res.add(f"{number}. {title}", INSUFFICIENT, "Заголовок раздела формы не подтверждён.")
    text = norm_ws(contract.text)
    checks = [
        ("1.1. Предмет и спецификация", r"продукци\w*.{0,55}указанн\w* в спецификац"),
        ("2.1. Сроки отгрузки", r"отгрузка продукции производится.{0,100}сроки.{0,60}в спецификац"),
        (
            "5.2. Товаросопроводительные документы",
            r"товаросопроводительные документы.{0,160}документ качества",
        ),
        ("6.1. Фиксированная цена", r"цен[аы]\s+на продукцию является фиксированн\w+"),
        (
            "9.1. Письменные изменения",
            r"изменения и дополнения.{0,120}в письменной форме.{0,90}подписан",
        ),
        ("10.1. Противодействие коррупции", r"требования.{0,140}о противодействии коррупции"),
        ("11.1. Вступление договора в силу", r"договор вступает в силу с момента подписания"),
    ]
    if goz:
        checks.append(
            (
                "1.3. Поставка в обеспечение ГОЗ",
                r"поставка продукции.{0,100}в обеспечение государственного оборонного заказа",
            )
        )
    price_conflict = _match(
        r"6\.1\.\s+цена на продукцию\s+(?:не является фиксированной|может изменяться в одностороннем порядке)",
        text,
    )
    for label, pattern in checks:
        match = _match(pattern, text)
        if label.startswith("6.1") and price_conflict and not contract.scanned:
            res.add(
                label,
                FAIL,
                "В п. 6.1 договора указана изменяемая цена. Полученная форма предусматривает фиксированную цену.",
                _evidence(res, contract, price_conflict[0]),
            )
        elif match:
            res.add(
                label, OK, "Условие подтверждено в договоре.", _evidence(res, contract, match[0])
            )
        else:
            res.add(label, INSUFFICIENT, "Формулировка из эталона не подтверждена.")
    if all(item["status"] == OK for item in res.items):
        res.summary = "Структура и проверяемые условия по форме №705к подтверждены."


def _check_legal_memo(
    ctx: Ctx,
    res: Res,
    note: FileData | None,
    contract: FileData | None,
) -> None:
    pattern = r"^\s*служебная записка[\s\S]{0,800}(?:юр[уУ]\b|юридическ\w+\s+управлен\w*)"
    memo = _find(ctx, pattern)
    if memo:
        proof = _match(pattern, memo.text)
        if proof:
            res.add(
                "Записка в ЮрУ",
                OK,
                f"Найдена в «{memo.name}».",
                _evidence(res, memo, proof[0], width=min(len(norm_ws(proof[0])), 900)),
            )
            return
    assessment = Res()
    _check_contract_form(assessment, "4.4", note, contract)
    assessment.finish("Проверяемые условия формы соблюдены.")
    res.epoz.extend(assessment.epoz)
    res.quotes.extend(assessment.quotes)
    if assessment.status == OK:
        res.add(
            "Согласование формы", OK, "Проверяемые условия договора соответствуют полученной форме."
        )
    elif assessment.status == FAIL and all(
        not _unresolved(file) and not file.scanned for file in ctx.files
    ):
        for item in assessment.items:
            if item["status"] == FAIL:
                res.add(item["label"], FAIL, item.get("note", ""), item.get("quote"))
        res.add(
            "Записка в ЮрУ",
            FAIL,
            "В читаемом пакете записка не найдена при подтверждённом отклонении формы.",
        )
    else:
        res.add(
            "Записка в ЮрУ",
            INSUFFICIENT,
            "Записка не подтверждена. Нужно установить соответствие формы или проверить файлы со сканами.",
        )


async def _check_goz_section(
    ctx: Ctx, res: Res, note: FileData | None, contract: FileData | None
) -> None:
    classification = Res()
    category = _goz(classification, note)
    res.quotes.extend(classification.quotes)
    if category is None and contract:
        provision = _match(
            r"\bпоставка\b.{0,100}\b(?:во исполнение|в обеспечение)\s+государственного оборонного заказа\b",
            norm_ws(contract.text),
        )
        if provision:
            category = "ГОЗ"
            _evidence(res, contract, provision[0])
    if category == "неГОЗ":
        res.add("Раздел 19.2 ЕПоЗ", NOT_REQUIRED, "Закупка вне ГОЗ.")
        return
    if category is None:
        res.add("Раздел 19.2 ЕПоЗ", CLARIFY, "Нужно подтвердить категорию ГОЗ/неГОЗ.")
        return

    clauses = await loader.get_clauses(
        ctx.session, "main", "19.2", edition_id=ctx.run.epoz_edition_id
    )
    body = defaultdict(list)
    for clause in clauses:
        if not clause.is_heading and clause.text.strip():
            body[clause.label].append(norm_ws(clause.text))
    if not body:
        res.add(
            "Раздел 19.2 ЕПоЗ",
            INSUFFICIENT,
            "В редакции ЕПоЗ этой проверки не найден текст раздела 19.2.",
        )
        return
    res.values["publication_assumption"] = "Документ не публикуется"
    res.add("Публикация", OK, "Для проверки принято, что документ не публикуется.")
    for label, paragraphs in body.items():
        _reference(res, loader.PARTS["main"], label, " ".join(paragraphs)[:600])
    if not contract or not contract.ok:
        res.add(
            "Раздел 19.2 ЕПоЗ",
            INSUFFICIENT,
            "Для закупки по ГОЗ требуется читаемый договорной документ.",
        )
        return
    if not ctx.settings.epoz_use_llm:
        res.add(
            "Раздел 19.2 ЕПоЗ",
            INSUFFICIENT,
            "Сверка формулировок с разделом 19.2 требует включённой проверки через Ollama.",
        )
        return
    completed = set()
    try:
        # Не задерживаем остальные критерии, если очередь модели перегружена.
        async with asyncio.timeout(360):
            for label, paragraphs in body.items():
                parent_text = " ".join(
                    " ".join(parent_paragraphs)
                    for parent, parent_paragraphs in body.items()
                    if label.startswith((parent + ".", parent + "("))
                )
                await review_goz_clause(
                    ctx.settings, res, contract, label, " ".join(paragraphs), parent_text
                )
                completed.add(label)
    except TimeoutError:
        for label in body:
            if label not in completed:
                res.add(f"ЕПоЗ {label}", INSUFFICIENT, "Время автоматической сверки истекло.")


def _arithmetic_footer(competition: FileData, row_count: int) -> tuple[list[str], Decimal] | None:
    footer = _match(r"^итого\s*:\s*([^\n]+)", competition.text)
    if not footer:
        return None
    values = re.findall(r"(?<!\d)\d[\d \u00a0]*[.,]\d{2}(?!\d)", footer[1].split("Условия")[0])
    if len(values) < 2:
        return None
    for start, table in enumerate(competition.tables):
        suppliers = []
        columns = ()
        for row in table[:5]:
            if not columns or -1 in columns:
                columns = tuple(
                    next((i for i, cell in enumerate(row) if _match(pattern, sq(cell))), -1)
                    for pattern in (r"кол-?во|количеств", r"^общаястоимость")
                )
            if not suppliers:
                suppliers = [
                    i for i, cell in enumerate(row) if _match(r"^посредник.*(?:цена|ндс)", cell)
                ]
            if -1 not in columns and suppliers:
                break
        if not suppliers or -1 in columns or len(values) != len(suppliers) + 1:
            continue
        quantity_col, total_col = columns
        if any(col >= total_col for col in suppliers):
            continue
        rows = [
            row
            for part in competition.tables[start:]
            for row in part
            if len(row) == len(table[0]) and _ordinal(row) is not None and len(row) > total_col
        ]
        if len(rows) != row_count:
            continue
        sums = []
        for col in suppliers:
            numbers = [
                (parse_ru_number(row[quantity_col]), parse_ru_number(row[col])) for row in rows
            ]
            if any(qty is None or price is None for qty, price in numbers):
                break
            sums.append(sum(qty * price for qty, price in numbers))
        if sums == [parse_ru_number(v) for v in values[:-1]]:
            total = parse_ru_number(values[-1])
            if total is not None:
                return [footer[0]], total
    return None


def _arithmetic(res: Res, competition: FileData | None) -> None:
    columns = (r"кол-?во|количеств", r"^нмц\(", r"^общаястоимость")
    rows = 0
    numbered: dict[int, Decimal] = {}
    totals: list[tuple[list[str], Decimal]] = []
    for row, cells in _column_rows(competition, columns, allow_partial=True):
        qty, price, total = (parse_ru_number(s) for s in cells)
        if competition is None:
            continue
        if total is not None and any(_match(r"^итого\s*:?$", cell.strip()) for cell in row):
            totals.append((row, total))
            continue
        if qty is None or price is None or total is None:
            continue
        position = _ordinal(row)
        if position is not None:
            numbered[position] = total
        rows += 1
        expected = qty * price
        diff = total - expected
        status = (
            OK
            if not diff
            else INSUFFICIENT
            if competition.scanned or abs(diff) <= Decimal("0.01")
            else FAIL
        )
        res.add(
            f"Стоимость строки {rows}",
            status,
            f"{qty} × {price} = {expected}; в листе {total}; расхождение {diff}.",
            _row_evidence(res, competition, row),
        )
    if competition and not totals and rows:
        footer = _arithmetic_footer(competition, rows)
        if footer:
            totals.append(footer)
    if (
        competition
        and len(totals) == 1
        and len(numbered) == rows
        and set(numbered) == set(range(1, rows + 1))
        and rows
    ):
        row, stated = totals[0]
        calculated = sum(numbered.values(), Decimal(0))
        status = OK if calculated == stated else INSUFFICIENT
        for source_row, _ in _column_rows(competition, columns):
            if _ordinal(source_row) in numbered:
                _row_evidence(res, competition, source_row)
        res.add(
            "Сумма строк конкурентного листа",
            status,
            f"Сумма стоимостей {rows} строк: {calculated}; указанный итог: {stated}; разница: {stated - calculated}. При расхождении проверьте учёт доставки и иных начислений.",
            _evidence(res, competition, row[0])
            if len(row) == 1
            else _row_evidence(res, competition, row),
        )
    else:
        res.add(
            "Сумма строк конкурентного листа",
            INSUFFICIENT,
            "Не извлечены полный ряд нумерованных позиций и единственный итог из колонки общей стоимости.",
        )
    if not rows:
        res.add(
            "Исходные значения",
            INSUFFICIENT,
            "В конкурентном листе не найдены строки с количеством, НМЦ за единицу и стоимостью.",
        )
    elif competition:
        text = norm_ws(competition.text)
        if _match(r"ТЗР включен|с уч[её]том доставки", text):
            res.add(
                "Доставка",
                OK,
                "В конкурентном листе указано включение транспортных расходов в цену.",
                _evidence(res, competition, "ТЗР включено"),
            )
        elif not _match(r"самовывоз", text):
            res.add(
                "Доставка", INSUFFICIENT, "Не подтверждено, включены ли расходы на доставку в НМЦ."
            )
        if not _match(r"[сc] НДС|без НДС|НДС не облагается", text):
            res.add(
                "Налоги", INSUFFICIENT, "Не указан порядок учёта НДС в ценах конкурентного листа."
            )
        if not competition.logical_id:
            res.add("Формула НМЦ", INSUFFICIENT, "Способ расчёта НМЦ по ценам КП не подтверждён.")


UNAVAILABLE = {
    "4.5": (
        CLARIFY,
        "Нужно правило направления записки на ЮрУ для установленного вида и формы договора.",
    ),
    "5.2": (
        CLARIFY,
        "Нужно установить, предусмотрены ли расходы к отдельной оплате или включены в цену по согласованным условиям.",
    ),
    "6.1": (
        CLARIFY,
        "Нужно установить порядок закупки и обязательность запроса по применимой методике.",
    ),
    "6.2": (
        CLARIFY,
        "Предоставленное Приложение №14 ЕПоЗ регулирует сроки оплаты. Нужно уточнить источник требований к содержанию запроса КП.",
    ),
    "7.5": (
        INSUFFICIENT,
        "Нужно подтвердить цепочку между потребностью, каждым КП, расчётом и выбранным поставщиком.",
    ),
}


def _reference(res: Res, title: str, label: str, text: str) -> None:
    res.epoz.append({"part": title, "part_title": title, "label": label, "text": text})


async def _ens(
    ctx: Ctx,
    res: Res,
    code: str,
    note: FileData | None,
    conditions: FileData | None,
    contract: FileData | None,
) -> None:
    if code == "2.2":
        res.add(
            "Обязательность ЕНС",
            CLARIFY,
            "Нужен утверждённый перечень ОКПД2. Наличие записи в ЕНС не подтверждает обязательность.",
        )
        return
    if code == "2.4" and any(f.logical_id for f in ctx.files):
        from epoz.checks.positions import check_ens

        await check_ens(ctx, res)
        return
    basis = note and _match(r"6\.6\.2\s*\(\s*39\s*\)", note.text)
    subject = _field(conditions, CONDITION_FIELDS["Предмет"])
    if not note or not basis or not subject or not _match(r"^поставка\s+", subject[1]):
        res.add(
            "Обязательность ЕНС",
            CLARIFY,
            "Уточните основание закупки, вид продукции и утверждённый перечень ОКПД2 для ЕНС.",
        )
        return
    _evidence(res, note, basis.group(0))
    _reference(
        res,
        "Приказ №242к, приложение к форме пояснительной записки",
        "Приложение №2",
        "При закупке товара табличная часть ТЗ формируется из ЕНС с отдельными столбцами кода, полного наименования и базовой единицы измерения.",
    )
    res.add(
        "Обязательность ЕНС для товара",
        OK,
        f"Предмет: {subject[1]}. Основание 6.6.2(39) указано в записке.",
    )
    if code == "2.4":
        sources = [
            f
            for f in ctx.files
            if f.ok and (f is contract or f.role in ("contract", "tz", "competition"))
        ]
        async for file, pos, row, index, linked in ens.grouped(ctx, sources, contract):
            await ens.compare(ctx, res, file, pos, row, index, linked)
        if not res.values.get("ens"):
            res.add("Сопоставление с ЕНС", INSUFFICIENT, "Позиции не извлечены.")
        return
    values = list(_column_rows(contract, (r"^коденс", r"наименование.*енс")))
    if not contract or not values:
        res.add(
            "Код и наименование ЕНС",
            INSUFFICIENT,
            "Не извлечены заполненные столбцы кода и наименования ЕНС из спецификации.",
        )
        return
    for row, (ens_code, name) in values:
        absent = bool(
            _match(r"^отсутствует$|^нет$|^[-—]$", ens_code)
            or _match(r"^отсутствует$|^нет$|^[-—]$", name)
        )
        status = OK if not absent and len(ens_code.strip()) <= 20 else INSUFFICIENT
        if absent and not contract.scanned and code == "2.3":
            status = FAIL
        res.add(
            f"Код и наименование ЕНС, позиция {_ordinal(row)}"
            if _ordinal(row) is not None
            else "Код и наименование ЕНС",
            status,
            f"Код: {ens_code}, наименование: {name}.",
            _row_evidence(res, contract, row),
        )


def _ens_card(
    ctx: Ctx, res: Res, contract: FileData, row: list[str], name: str, *, unit_only: bool = False
) -> None:
    cards = []
    for file in ctx.files:
        if not file.ok or file.identity == contract.identity:
            continue
        if not _match(r"^.*(?:карточка.*(?:ЕНС|номенклатуры)|выгрузка.*ЕНС).*$", file.text[:2500]):
            continue
        card_names = list(
            re.finditer(r"^наименование(?: номенклатуры)?\s*:\s*([^\n]+)", file.text, re.I | re.M)
        )
        if len(card_names) == 1 and sq(card_names[0][1]) == sq(name):
            cards.append((file, card_names[0][0]))
    if len(cards) != 1:
        res.add(
            "2.4.3 Единица измерения" if unit_only else "Карточка ЕНС",
            INSUFFICIENT,
            f"Для позиции «{name}» нужна однозначно связанная карточка ЕНС с таким наименованием.",
        )
        return
    card, name_field = cards[0]
    _row_evidence(res, contract, row)
    if not unit_only:
        res.add("2.4.2 Наименование ЕНС", OK, name, _evidence(res, card, name_field))
    units = {
        cells[1]
        for candidate, cells in _column_rows(contract, (r"^наименование", r"^ед\.?изм"))
        if candidate == row
    }
    card_unit = _match(r"^(?:базовая )?единица измерения\s*:\s*([^\n]+)", card.text)
    if card_unit and len(units) == 1:
        unit = next(iter(units))
        scale = _quantity("1", unit)
        same = sq(unit) == sq(card_unit[1]) or (
            scale is not None and scale == _quantity("1", card_unit[1])
        )
        res.add(
            "2.4.3 Единица измерения",
            OK if same else INSUFFICIENT,
            f"Договор: {unit}. Карточка: {card_unit[1]}. Для разных единиц нужен акт альтернативных единиц.",
            _evidence(res, card, card_unit[0]),
        )
    else:
        res.add(
            "2.4.3 Единица измерения",
            INSUFFICIENT,
            "Нет однозначной базовой единицы в карточке или в строке договора.",
        )
    if unit_only:
        return
    for number, classifier in (("2.4.4", "ОКПД"), ("2.4.5", "ОКВЭД")):
        syntax = okved2.CODE.pattern if classifier == "ОКВЭД" else r"\d{2}(?:\.\d{2,3})+"
        pattern = rf"\b{classifier}\s*2?\s*[:№]?\s*({syntax})(?![.\d])"
        card_codes = set(re.findall(pattern, card.text, re.I))
        actual = set()
        scanned_values = False
        for file in [contract, *ctx.role("competition")]:
            for candidate, (position_name, value) in _column_rows(
                file, (r"^наименование|^товар$|^номенклатура$", rf"^{classifier.lower()}2?$")
            ):
                if sq(position_name) != sq(name) or (
                    file.identity == contract.identity and candidate != row
                ):
                    continue
                actual.update(re.findall(rf"(?<![.\d]){syntax}(?![.\d])", value))
                scanned_values |= file.scanned
                _row_evidence(res, file, candidate)
            if file.identity != contract.identity:
                for table in file.tables:
                    for candidate in table:
                        names = [
                            re.split(r"\b(?:ОКПД|ОКВЭД)\s*2?\b", cell, maxsplit=1, flags=re.I)[0]
                            for cell in candidate
                        ]
                        if sq(name) in map(sq, names):
                            codes = re.findall(pattern, " ".join(candidate), re.I)
                            if codes:
                                actual.update(codes)
                                scanned_values |= file.scanned
                                _row_evidence(res, file, candidate)
        actual.update(re.findall(pattern, " ".join(row), re.I))
        if len(card_codes) != 1 or len(actual) != 1:
            res.add(
                f"{number} {classifier}2",
                INSUFFICIENT,
                "Не извлечён однозначный код в карточке или в строке закупки с тем же наименованием.",
            )
            continue
        expected, observed = next(iter(card_codes)), next(iter(actual))
        if classifier == "ОКВЭД":
            res.values.setdefault("okved2_codes", []).extend([expected, observed])
        status = (
            OK
            if observed == expected
            else INSUFFICIENT
            if card.scanned or contract.scanned or scanned_values
            else FAIL
        )
        res.add(
            f"{number} {classifier}2",
            status,
            f"Карточка: {expected}. Закупочная позиция: {observed}.",
            _evidence(res, card, expected),
        )


OFFER_HEADER = re.compile(
    r"(?im)(?:^[ \t]*(?:сч[её]т[ \t]+(?:на[ \t]+оплату|договор)|коммерческое[ \t]+предложение)"
    r"[ \t]*(?:(?:№|N[°o]|\d|от\b)[^\n]*|$)|"
    r"\bсч[её]т[ \t]*№[ \t]*[\w/-]+[ \t]+от[ \t]+[^\n]{1,25})"
)


def _invoice_key(value: str) -> str:
    return value.upper().translate(str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX"))


def _offer_sections(ctx: Ctx):
    for file in ctx.files:
        if file.logical_id:
            if file.ok and file.role == "kp":
                yield file, file.text
            continue
        if not file.ok or file.role not in {"kp", "note", "other"}:
            continue
        pages: dict[int | None, list[str]] = {}
        for chunk in file.chunks:
            pages.setdefault(chunk.page, []).append(chunk.text)
        sections = ["\n".join(chunks) for chunks in pages.values()] or [file.text]
        for section in sections:
            if file.role == "note" and _match(r"^приложения\s*:", section):
                continue
            section = re.sub(r"(?i)\bИНН[ \t]*[_:№][ \t]*(?=\d)", "ИНН ", section)
            yield file, section


def _offer_records(ctx: Ctx):
    if any(f.logical_id for f in ctx.files):
        for f in ctx.role("kp"):
            header = OFFER_HEADER.search(f.text) or _match(
                r"^(?:КП\s*№|ценовое предложение|коммерческое предложение|сч[её]т\s*№)[^\n]*",
                f.text,
            )
            if f.ok and f.supplier_inn and header:
                yield f, f.supplier_inn, f.text, header[0]
        return
    for file, section in _offer_sections(ctx):
        headers = list(OFFER_HEADER.finditer(section))
        for index, header in enumerate(headers):
            start = header.start() if index else 0
            end = headers[index + 1].start() if index + 1 < len(headers) else len(section)
            text = section[start:end]
            supplier_area = _offer_seller(text)
            inns = {m[1] for m in INN_RE.finditer(supplier_area)}
            if not inns and file.scanned:
                for m in re.finditer(r"\bWHH\s+(\d{10})\s+КП[ПИ]\s+\d{9}\b", supplier_area):
                    digits = list(map(int, m[1]))
                    if (
                        sum(
                            a * b
                            for a, b in zip(digits[:9], (2, 4, 10, 3, 5, 9, 4, 6, 8), strict=True)
                        )
                        % 11
                        % 10
                        == digits[9]
                    ):
                        inns.add(m[1])
            if len(inns) == 1:
                yield file, next(iter(inns)), text, header[0]


def _offer_seller(text: str) -> str:
    return re.split(r"(?i)\b(?:поку[пл]атель|заказчик|плательщик)\b", text, maxsplit=1)[0]


OFFER_DATE = r"\bот\s*(\d{1,2}\.\d{1,2}\.\d{4}|\d{1,2}\s+[а-яё]+\s+\d{4})\b"
APPROVAL_DATE = (
    r"(?:дата\s+(?:запуска|направления)(?:\s+закупки)?\s+на\s+согласование|"
    r"закупка\s+(?:запущена|направлена)\s+на\s+согласование)"
    r"[ \t:–—-]*(\d{1,2}\.\d{1,2}\.\d{4})\b"
)


def _procurement_date(value: str) -> date | None:
    parts = value.casefold().split() if "." not in value else value.split(".")
    names = (
        "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    )
    try:
        day, month, year = parts
        return date(int(year), int(month) if month.isdigit() else names.index(month) + 1, int(day))
    except ValueError:
        return None


def _check_offer_replies(ctx: Ctx, res: Res, note: FileData | None) -> None:
    records = list(_offer_records(ctx))
    if not records:
        res.add("Ответы поставщиков", INSUFFICIENT, "Читаемые ответы или счета не найдены.")
        return
    for file, inn, _, header in records:
        dated = _match(OFFER_DATE, header)
        document_number = _match(r"(?:№|N[°o])\s*([\w/-]+)", header)
        number = document_number[1] if document_number else "не прочитан"
        res.add(
            "Реквизиты предложения",
            OK if dated and document_number else INSUFFICIENT,
            f"ИНН {inn}, номер {number}, дата {dated[1] if dated else 'не прочитана'}.",
            _evidence(res, file, header),
        )
    request = _find_request(ctx, note)
    if not request:
        res.add(
            "Ответы на запрос",
            INSUFFICIENT,
            "Счета поставщиков найдены. Для сверки ответов с запросом и проверки УИД нужен текст запроса.",
        )
        return
    request_file, excerpt = request
    uid = _match(
        r"\bУИД\s*[:№]?\s*([a-zа-яё0-9][a-zа-яё0-9/-]*\d[a-zа-яё0-9/-]*)", request_file.text
    )
    if not uid:
        res.add(
            "УИД запроса",
            INSUFFICIENT,
            "В тексте запроса не прочитан обязательный УИД.",
            _evidence(res, request_file, excerpt) if excerpt else None,
        )
        return
    _evidence(res, request_file, uid[0])
    for file, inn, text, header in records:
        matches = _match(rf"\bУИД\s*[:№]?\s*{re.escape(uid[1])}(?![\w/-])", text)
        res.add(
            "Связь ответа с запросом",
            OK if matches else INSUFFICIENT,
            f"ИНН {inn}. "
            + (f"УИД {uid[1]} совпадает." if matches else "УИД запроса в ответе не подтверждён."),
            _evidence(res, file, matches[0] if matches else header),
        )


def _threshold(
    ctx: Ctx, res: Res, note: FileData | None, competition: FileData | None, code: str
) -> None:
    basis = note and _match(r"6\.6\.2\s*\(\s*39\s*\)", note.text)
    if not note or not basis:
        declared_basis = (ctx.run.params or {}).get("procurement_basis")
        message = "Нужно установить основание закупки и применимую методику."
        if declared_basis:
            message = (
                f"При загрузке указано основание «{declared_basis}». "
                "Нужно подтвердить его по документам и определить применимую методику НМЦ."
            )
        res.add("Методика НМЦ", CLARIFY, message)
        return
    _evidence(res, note, basis.group(0))
    amount_match = _match(r"НМЦ\s+договора\s*:\s*([\d ,.]+)\s*руб", note.text)
    amount = parse_ru_number(amount_match[1]) if amount_match else None
    prepared = (ctx.run.params or {}).get("draft", {}).get("amounts", {}).get("note", [])
    if prepared:
        amount = Decimal(prepared[0]["value"])
    if amount is None:
        res.add("Методика НМЦ", INSUFFICIENT, "В записке не удалось подтвердить сумму закупки.")
        return
    if amount >= 500_000:
        res.add(
            "Методика НМЦ",
            CLARIFY,
            "Сумма закупки не ниже 500 000 руб. Уточните применимую методику.",
        )
        return
    _evidence(res, note, prepared[0]["quote"] if prepared else amount_match[0])
    _reference(
        res,
        "Методические рекомендации к приказу №512к от 28.05.2024",
        "5.2",
        "Анализ рынка: корректировка цены ранее приобретённой продукции по пп. 5.5–5.7 либо не менее трёх предложений разных поставщиков. Во втором случае датировка КП — не ранее 30 дней до запуска закупки на согласование.",
    )
    if code == "6.5":
        _check_offer_freshness(ctx, res, competition)
        return
    names: set[str] = set()
    for table in competition.tables if competition else []:
        for row in table[:5]:
            for cell in row:
                org = _match(r"^\s*(?:ООО|АО|ПАО|ИП)\s+(.+?)(?=\s+усл\.|\s+условие|$)", cell)
                if org:
                    names.add(norm_ws(org.group(0)).rstrip("."))
    if competition and names:
        for name in sorted(names):
            _evidence(res, competition, name)
    res.values["suppliers_in_competition"] = sorted(names)
    suppliers = {}
    for file, inn, _, header in _offer_records(ctx):
        suppliers.setdefault(inn, (file, header))
    for file, header in suppliers.values():
        _evidence(res, file, header)
    count = len(suppliers)
    res.add(
        "Количество предложений",
        OK if count >= 3 else INSUFFICIENT,
        f"Найдено отдельных КП от разных поставщиков: {count}. Для метода по п. 5.2(2) нужно не менее трёх.",
    )


LEDGER_ORG = r'(?:ООО|АО|ПАО|ИП)\s*(?:[а-яё]{1,12}\s+){0,3}["«“]([^"»”]+)["»”]'


def _suppliers(competition: FileData | None) -> list[str]:
    if not competition:
        return []
    names = set()
    for table in competition.tables:
        for row in table[:5]:
            for cell in row:
                org = _match(LEDGER_ORG, cell)
                if org:
                    names.add(org.group(1))
    return sorted(names)


def _org_key(name: str) -> str:
    return re.sub(r"[^а-яёa-z0-9]", "", name.casefold())


def _offer_org_key(name: str) -> str:
    return _org_key(name).translate(str.maketrans("abcehkmoptxy", "авсенкмортху"))


def _offer_from_supplier(text: str, supplier: str) -> bool:
    return any(
        _offer_org_key(company) == _offer_org_key(supplier)
        for company in re.findall(r'["«“*]([^"«»“”*\n]{2,100})["»”*]', _offer_seller(text))
    )


def _check_offer_freshness(ctx: Ctx, res: Res, competition: FileData | None) -> None:
    approvals = {
        parsed: (file, match[0])
        for file in ctx.files
        if file.ok and file.role not in {"kp", "registry"}
        for match in re.finditer(APPROVAL_DATE, file.text, re.I)
        if (parsed := _procurement_date(match[1])) is not None
    }
    if len(approvals) != 1:
        res.add(
            "Дата запуска на согласование",
            INSUFFICIENT,
            "Дата запуска закупки на согласование не найдена."
            if not approvals
            else "В пакете указаны разные даты запуска закупки на согласование.",
        )
        return
    approved, (source, excerpt) = next(iter(approvals.items()))
    _evidence(res, source, excerpt)
    suppliers = _suppliers(competition)
    if not suppliers:
        res.add(
            "Применённые КП",
            INSUFFICIENT,
            "В конкурентном листе не определены поставщики, чьи КП учтены.",
        )
        return
    records = list(_offer_records(ctx))
    for supplier in suppliers:
        offers = [
            (file, header)
            for file, _, text, header in records
            if _offer_from_supplier(text, supplier)
        ]
        if len(offers) != 1:
            res.add(
                "Применённое КП",
                INSUFFICIENT,
                f"Для «{supplier}» не определено единственное КП из расчёта.",
            )
            continue
        file, header = offers[0]
        matched = _match(OFFER_DATE, header)
        issued = _procurement_date(matched[1]) if matched else None
        if issued is None:
            res.add(
                "Дата КП",
                INSUFFICIENT,
                f"Не прочитана дата КП «{supplier}».",
                _evidence(res, file, header),
            )
            continue
        lag = (approved - issued).days
        res.add(
            "Актуальность КП",
            OK if 0 <= lag <= 30 else INSUFFICIENT if file.scanned or source.scanned else FAIL,
            f"«{supplier}»: КП от {issued:%d.%m.%Y}, запуск на согласование {approved:%d.%m.%Y}. "
            + (
                f"Разница {lag} дн., предел 30 дн."
                if lag >= 0
                else "КП датировано позже запуска на согласование."
            ),
            _evidence(res, file, header),
        )


def _named_quotes(file: FileData, company: str) -> str | None:
    key = _org_key(company)
    return next(
        (
            name.group(1)
            for name in re.finditer(
                r'(?:ООО|АО|ПАО|ИП)\s*(?:[А-Яа-я]{1,12}\s+){0,3}["«“]([^"»”]+)["»”]',
                file.text,
                re.I,
            )
            if _org_key(name.group(1)) == key
        ),
        None,
    )


def _compare_ledger(ctx: Ctx, res: Res, competition: FileData) -> None:
    names = _suppliers(competition)
    offers = list(_offer_records(ctx))
    for name in names:
        ledger_ref = _evidence(res, competition, name)
        matches = [
            (offer, inn, text, header)
            for offer, inn, text, header in offers
            if _offer_from_supplier(text, name)
        ]
        res.add(
            "Поставщик в конкурентном листе",
            OK if len(matches) == 1 else INSUFFICIENT,
            f"«{name}»: "
            + (
                f"найдено отдельное предложение, ИНН {matches[0][1]}."
                if len(matches) == 1
                else f"однозначная связь с КП не подтверждена, найдено совпадений: {len(matches)}."
            ),
            ledger_ref,
        )
        if len(matches) == 1:
            offer, _, text, header = matches[0]
            _evidence(res, offer, header)
            _ledger_prices(res, competition, name, replace(offer, tables=md_tables(text)))
            _ledger_offer_total(res, competition, name, offer, text)
    if not any(i["label"] == "Цена поставщика за единицу" for i in res.items):
        res.add(
            "Позиции, объёмы и цены",
            INSUFFICIENT,
            "По отдельным строкам КП пока не подтверждены артикул, количество и цена за единицу.",
        )
    res.add(
        "Полнота сопоставления КП и листа",
        INSUFFICIENT,
        "Для полной сверки нужно подтвердить состав всех КП, характеристики, объёмы и состав цены по каждой позиции.",
    )


def _ledger_offer_total(
    res: Res, ledger: FileData, supplier: str, offer: FileData, text: str
) -> tuple[Decimal, tuple[tuple[str, ...], ...], bool] | None:
    """Reconcile the supplier column with the tax-inclusive total for that invoice only."""
    gross = {
        amount: match[0]
        for match in re.finditer(
            r"(?:всего\s+к\s+оплате|сумма\s+сч[её]та|итого\s+с\s+НДС)\s*:\s*(\d[\d \u00a0]*[.,]\d{2})(?!\d)",
            text,
            re.I,
        )
        if (amount := parse_ru_number(match[1])) is not None
    }
    if len(gross) != 1:
        return None
    for table in ledger.tables:
        start = next((i for i, row in enumerate(table) if _ordinal(row) == 1), 0)
        if not start:
            continue
        width = len(table[start])
        header = [
            norm_ws(" ".join(row[j] for row in table[:start] if j < len(row))) for j in range(width)
        ]
        price_columns = [
            i
            for i, label in enumerate(header)
            if (company := _match(LEDGER_ORG, label))
            and _org_key(company[1]) == _org_key(supplier)
            and _match(r"цен[аы]\s+[сc]\s+ндс\b", label)
        ]
        qty_columns = [
            i for i, label in enumerate(header) if _match(r"кол-?во|количеств", sq(label))
        ]
        if len(price_columns) != 1 or len(qty_columns) != 1:
            continue
        totals = []
        rows = [row for row in table[start:] if _ordinal(row) is not None]
        for row in rows:
            if len(row) != width:
                break
            qty, price = (parse_ru_number(row[i]) for i in (qty_columns[0], price_columns[0]))
            if qty is None or price is None:
                break
            totals.append(qty * price)
        if len(totals) != len(rows) or [_ordinal(row) for row in rows] != list(
            range(1, len(rows) + 1)
        ):
            continue
        stated, excerpt = next(iter(gross.items()))
        expected = sum(totals, Decimal(0))
        _evidence(res, offer, excerpt)
        proof = _row_evidence(res, ledger, rows[0])
        for row in rows[1:]:
            _row_evidence(res, ledger, row)
        res.add(
            "Итог по поставщику",
            OK if expected == stated else INSUFFICIENT,
            f"«{supplier}»: счёт {stated} руб., по ценам и объёмам листа {expected} руб."
            + (" Требуется проверить состав суммы." if expected != stated else ""),
            proof,
        )
        delivery_included = bool(_match(r"\bТЗР\s+включен[оы]?\b", header[price_columns[0]]))
        return (stated, tuple(map(tuple, rows)), delivery_included) if expected == stated else None
    return None


def _ledger_prices(res: Res, competition: FileData, supplier: str, offer: FileData) -> None:
    items = _item_index(offer)
    columns = (
        r"^наименованиекаждойединицы|^наименование(?:товара|продукции)?$",
        r"^ед\.?изм",
        r"кол-?во|количеств",
        re.escape(sq(supplier)),
    )
    candidates = list(_column_rows(competition, columns))
    seen = set()
    for row, (name, unit, qty, price) in candidates:
        key = sq(name).casefold()
        if key in seen or len(items.get(key, [])) != 1:
            continue
        if sum(sq(values[0]).casefold() == key for _, values in candidates) != 1:
            continue
        seen.add(key)
        offer_row, offer_unit, offer_qty, offer_price = items[key][0]
        scale = _quantity("1", unit)
        recorded, original = parse_ru_number(price), parse_ru_number(offer_price)
        if (
            scale is None
            or scale != _quantity("1", offer_unit)
            or recorded is None
            or original is None
        ):
            continue
        _row_evidence(res, offer, offer_row)
        proof = _row_evidence(res, competition, row)
        res.add(
            "Цена поставщика за единицу",
            OK if recorded == original else INSUFFICIENT,
            f"«{supplier}», {name}: КП {original}, конкурентный лист {recorded}, за {unit}. При расхождении требуется подтвердить одинаковый состав цены.",
            proof,
        )
        left, right = _quantity(offer_qty, offer_unit), _quantity(qty, unit)
        if left and right:
            res.add(
                "Объём позиции КП и листа",
                OK if left == right else INSUFFICIENT,
                f"КП: {offer_qty} {offer_unit}. Лист: {qty} {unit}. При расхождении проверьте учёт объёмов в сравнении цен.",
                proof,
            )


def _price_from_total(text: str) -> tuple[Decimal, str] | None:
    match = _match(
        r"(?:всего наименований[^\n]{0,45}на сумму|итого(?: с ндс)?)\s*:?\s*(\d[\d \u00a0]*[,.]\d{2})\s*(?:руб|rub)",
        text,
    )
    if match and (value := parse_ru_number(match[1])) is not None:
        return value, match[0]
    cents = _match(
        r"^\s*(?:\d+\.\s*)?общая\s+стоимость\s+(?:продукции|договора)\s*:\s*"
        r"(\d[\d \u00a0]*)(?:\s*\([^\n)]*\))?\s*руб\.?\s+(\d{1,2})\s*коп\b",
        text,
    )
    if cents and (rubles := parse_ru_number(cents[1])) is not None:
        return rubles + Decimal(cents[2]) / 100, cents[0].strip()
    return None


def _item_index(file: FileData) -> dict[str, list[tuple[list[str], str, str, str]]]:
    result: dict[str, list[tuple[list[str], str, str, str]]] = {}
    columns = (
        r"^(?:наименование(?:продукции|товара|работ|каждойединицы)?(?:поенс)?$|товары|номенклатура)",
        r"^ед\.?изм",
        r"кол-?во|количеств",
        r"^ценазаед|^ценаед",
    )
    for row, (name, unit, quantity, price) in _column_rows(file, columns, allow_partial=True):
        if name and parse_ru_number(quantity) is not None:
            result.setdefault(sq(name).casefold(), []).append((row, unit, quantity, price))
    return result


ARTICLE_RE = re.compile(
    r"(?<!\d)(\d{4}|\d[ \t]+\d{3}|\d{2}[ \t]+\d{2}|\d{3}[ \t]+\d)"
    r"[ \t]*[-–—][ \t]*(\d{4})(?!\d)"
)


def _article_numbers(text: str) -> set[str]:
    return {f"{''.join(first.split())}-{last}" for first, last in ARTICLE_RE.findall(text)}


def _offer_item_rows(text: str) -> list[str]:
    # OCR может склеить шапку и первую позицию. Берём позиции внутри таблицы цен.
    table = re.findall(
        r"(?is)(?:товары\b|наименование\b)[^\n]{0,100}?\bцен[аы]\b[^\n]{0,30}?\bсумма\b"
        r"(.+?)(?:\bитого\s*:|\bстоимость заказа\s*:|\bвсего к оплате\s*:)",
        text,
    )
    if len(table) != 1:
        return []
    return [
        line.strip()
        for line in table[0].splitlines()
        if re.match(r"^\s*(?:\|\s*)?\d{1,3}(?:[.)|\[]|[ \t])+\s*[а-яёa-z]", line, re.I)
    ]


def _offer_quantity(row: str, expected_unit: str, *, scanned: bool) -> tuple[Decimal, str] | None:
    for pattern in (
        r"\b(?P<qty>\d+)\s+[|\[]?\s*(?P<unit>шт|кг|г|wt|wт|шt|tut|ш)",
        r"\b(?P<unit>шт|кг|г)\s+(?P<qty>\d+)",
    ):
        for match in re.finditer(
            pattern + r"\s+(?P<price>\d+[.,]\d{2})\s+(?P<total>\d[\d \u00a0]*[.,]\d{2})(?!\d)",
            row,
            re.I,
        ):
            unit = match["unit"]
            if unit.casefold() in {"wt", "wт", "шt", "tut", "ш"}:
                if not scanned or _quantity("1", expected_unit) != _quantity("1", "шт"):
                    continue
                unit = "шт"
            price, total = parse_ru_number(match["price"]), parse_ru_number(match["total"])
            if price is not None and total is not None and int(match["qty"]) * price == total:
                return _quantity(match["qty"], unit)
    return None


def _compare_offer_items(ctx: Ctx, res: Res, contract: FileData | None, code: str) -> None:
    records = list(_offer_records(ctx))
    expected = [
        (row, unit, quantity)
        for entries in (_item_index(contract) if contract else {}).values()
        for row, unit, quantity, _ in entries
    ]
    if not contract or not expected or not records:
        res.add("Позиции КП", INSUFFICIENT, "Нужны читаемая спецификация и отдельные предложения.")
        return
    expected_articles = [_article_numbers(" ".join(row)) for row, _, _ in expected]
    for file, inn, text, header in records:
        rows = _offer_item_rows(text)
        structured = [
            (row, unit, quantity)
            for entries in _item_index(replace(file, tables=md_tables(text))).values()
            for row, unit, quantity, _ in entries
        ]
        used = set()
        reference = re.split(r"\s+покупатель\b", header, maxsplit=1, flags=re.I)[0].strip()
        for (row, unit, quantity), numbers in zip(expected, expected_articles, strict=True):
            position = " ".join(row)
            matches = [
                line for line in rows if len(numbers) == 1 and _article_numbers(line) == numbers
            ]
            table_rows = [
                (parts, offered_unit, count)
                for parts, offered_unit, count in structured
                if len(numbers) == 1 and _article_numbers(" ".join(parts)) == numbers
            ]
            _row_evidence(res, contract, row)
            if expected_articles.count(numbers) != 1 or (
                len(table_rows) != 1 if structured else len(matches) != 1
            ):
                res.add(
                    "Позиция в КП",
                    INSUFFICIENT,
                    f"{reference}, ИНН {inn}. Строка для артикула {', '.join(sorted(numbers)) or 'из спецификации'} не определена однозначно.",
                    _evidence(res, file, header),
                )
                continue
            line = " ".join(table_rows[0][0]) if len(table_rows) == 1 else matches[0]
            proof = (
                _row_evidence(res, file, table_rows[0][0])
                if len(table_rows) == 1
                else _evidence(res, file, line)
            )
            if matches:
                used.update(matches)
            if code in {"6.6", "7.2"}:
                res.add(
                    "Артикул в КП",
                    OK,
                    f"{reference}, ИНН {inn}. В строке КП артикул {', '.join(sorted(numbers))} совпадает со спецификацией.",
                    proof,
                )
            if code in {"6.7", "7.2"}:
                _compare_offer_standard(res, contract, file, reference, position, line, proof)
            if code in {"6.8", "7.2"}:
                actual = (
                    _quantity(table_rows[0][2], table_rows[0][1])
                    if len(table_rows) == 1
                    else _offer_quantity(line, unit, scanned=file.scanned)
                )
                requested = _quantity(quantity, unit)
                same = actual and requested and actual == requested
                res.add(
                    "Объём в КП",
                    OK if same else INSUFFICIENT,
                    f"{reference}, ИНН {inn}. "
                    + (
                        f"Объём совпадает со спецификацией: {quantity} {unit}."
                        if same
                        else "Количество или единица измерения не подтверждены."
                        if not actual
                        else f"В КП {actual[0]} {actual[1]}, в спецификации {quantity} {unit}. "
                        "Нужно проверить, как разница учтена при сравнении цен."
                    ),
                    proof,
                )
        declared_rows = _match(r"всего наименований\s*[:–—]?\s*(\d+)\b", text)
        extracted_count = len(structured) if structured else len(rows)
        if (
            extracted_count != len(expected)
            or (declared_rows and int(declared_rows[1]) != extracted_count)
            or (not structured and len(used) != len(rows))
        ):
            res.add(
                "Состав КП",
                INSUFFICIENT,
                f"{reference}, ИНН {inn}. Полный состав КП по строкам пока не подтверждён.",
                _evidence(res, file, header),
            )
    if code in {"6.7", "7.2"}:
        res.add(
            "Остальные требования",
            INSUFFICIENT,
            "Нужно сверить характеристики и условия поставки, которые прямо не следуют из артикула или ГОСТ.",
        )


def _compare_offer_standard(
    res: Res,
    contract: FileData,
    offer: FileData,
    reference: str,
    required: str,
    actual: str,
    proof: dict[str, Any],
) -> None:
    pattern = r"(?i)\bГОСТ\s*(\d{3,5})\s*[-–—]\s*(\d{2,4})\b"
    expected, observed = (set(re.findall(pattern, value)) for value in (required, actual))
    if len(expected) == len(observed) == 1:
        same = expected == observed
        res.add(
            "ГОСТ в КП",
            OK if same else INSUFFICIENT if offer.scanned or contract.scanned else FAIL,
            f"{reference}. КП: ГОСТ {'-'.join(next(iter(observed)))}. "
            f"Спецификация: ГОСТ {'-'.join(next(iter(expected)))}.",
            proof,
        )
    elif expected:
        res.add(
            "ГОСТ в КП",
            INSUFFICIENT,
            f"{reference}. Обозначение ГОСТ в строке КП не прочитано.",
            proof,
        )


def _winner_positions(res: Res, offer: FileData, text: str, contract: FileData) -> None:
    offered = _item_index(replace(offer, tables=md_tables(text)))
    ordered = _item_index(contract)
    checked = 0
    pairs = [
        (offered[name][0], ordered[name][0])
        for name in sorted(offered.keys() & ordered.keys())
        if len(offered[name]) == len(ordered[name]) == 1
    ]
    article_pattern = r"(?<!\d)\d{4}\s*[-–—]\s*\d{4}(?!\d)"
    contract_articles = {}
    for items in ordered.values():
        for item in items:
            for article in set(
                re.sub(r"\s+", "", part).replace("–", "-").replace("—", "-")
                for part in re.findall(article_pattern, " ".join(item[0]))
            ):
                contract_articles.setdefault(article, []).append(item)
    for article, items in contract_articles.items():
        if len(items) != 1 or any(second == items[0] for _, second in pairs):
            continue
        candidates = [item for name, rows in offered.items() for item in rows if article in name]
        if (
            not candidates
            and offer.scanned
            and _match(r"товары.{0,70}кол-?во.{0,40}ед\.?.{0,30}цена.{0,30}сумма", text)
        ):
            code = r"\s*[-–—]\s*".join(map(re.escape, article.split("-")))
            for match in re.finditer(
                rf"(?<!\d){code}(?!\d)[^\n]{{0,150}}?\s+(\d+)\s+[\[|]?\s*(шт|кг|г|wt|wт|шt)\s+(\d+[.,]\d{{2}})\s+(\d[\d ]*[.,]\d{{2}})",
                text,
                re.I,
            ):
                quantity, unit, price, total = match.groups()
                if unit.casefold() in {"wt", "wт", "шt"}:
                    if _quantity("1", items[0][1]) != _quantity("1", "шт"):
                        continue
                    unit = "шт"
                price_value, total_value = parse_ru_number(price), parse_ru_number(total)
                if (
                    price_value is not None
                    and total_value is not None
                    and int(quantity) * price_value == total_value
                ):
                    candidates.append(([match[0]], unit, quantity, price))
        if len(candidates) == 1 and not any(first == candidates[0] for first, _ in pairs):
            pairs.append((candidates[0], items[0]))
    for (first, unit, qty, price), (second, contract_unit, contract_qty, contract_price) in pairs:
        a, b = _quantity(qty, unit), _quantity(contract_qty, contract_unit)
        if not a or not b or a[1] != b[1]:
            continue
        checked += 1
        if len(first) == 1:
            _evidence(res, offer, first[0])
        else:
            _row_evidence(res, offer, first)
        proof = _row_evidence(res, contract, second)
        res.add(
            "Количество связанной позиции",
            OK if a == b else INSUFFICIENT,
            f"КП: {qty} {unit}. Договор: {contract_qty} {contract_unit}. Для отличающихся объёмов нужно проверить согласованное изменение.",
            proof,
        )
        offer_standards = set(
            re.findall(r"(?i)\bГОСТ\s*(\d{3,5})\s*[-–—]\s*(\d{2,4})\b", " ".join(first))
        )
        contract_standards = set(
            re.findall(r"(?i)\bГОСТ\s*(\d{3,5})\s*[-–—]\s*(\d{2,4})\b", " ".join(second))
        )
        if len(offer_standards) == len(contract_standards) == 1:
            same = offer_standards == contract_standards
            res.add(
                "ГОСТ связанной позиции",
                OK if same else WARN if offer.scanned or contract.scanned else FAIL,
                "КП: ГОСТ "
                + "-".join(next(iter(offer_standards)))
                + ". Договор: ГОСТ "
                + "-".join(next(iter(contract_standards)))
                + ".",
                proof,
            )
        if _quantity("1", unit) == _quantity("1", contract_unit):
            p1, p2 = parse_ru_number(price), parse_ru_number(contract_price)
            if p1 is not None and p2 is not None:
                res.add(
                    "Цена за единицу связанной позиции",
                    OK if p1 == p2 else INSUFFICIENT,
                    f"КП: {p1}. Договор: {p2}. При расхождении требуется подтвердить одинаковые налоговые и транспортные условия и согласованную цену.",
                    proof,
                )
    if not checked:
        res.add(
            "Связанные позиции",
            INSUFFICIENT,
            "Не извлечены однозначно связанные строки КП и спецификации в сопоставимых единицах.",
        )
    elif checked < max(sum(map(len, ordered.values())), sum(map(len, offered.values()))):
        res.add(
            "Полнота сверки позиций",
            INSUFFICIENT,
            "Часть строк КП или спецификации не удалось однозначно связать.",
        )


def _winning_offer(
    ctx: Ctx, res: Res, contract: FileData | None, note: FileData | None
) -> tuple[FileData, str] | None:
    if not contract or not note:
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Нужны договор и записка с идентификацией выбранного поставщика.",
        )
        return None
    if note.logical_id:
        inn = ctx.run.params["draft"]["selected"]
        matches = [f for f in ctx.role("kp") if f.is_winner and f.ok]
        if (
            len(matches) == 1
            and inn in INN_RE.findall(contract.text)
            and inn in INN_RE.findall(note.text)
        ):
            for source in (note, contract, matches[0]):
                _evidence(res, source, inn)
            return matches[0], matches[0].text
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Нужны совпадающие ИНН в записке, договоре и одном КП выбранного поставщика.",
        )
        return None
    supplier = SUPPLIER.search(norm_ws(note.text))
    if not supplier or not (
        _named_quotes(contract, supplier.group(1))
        or supplier.group(2) in {m[1] for m in INN_RE.finditer(contract.text)}
    ):
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Не подтверждена связь выбранного поставщика из записки с договором.",
        )
        return None
    company, inn = supplier.groups()
    _evidence(res, note, inn)
    winner_name = (ctx.run.params or {}).get("winner_name")
    if winner_name:
        declared_name = re.sub(r"^(?:ООО|АО|ПАО|ИП)\b\s*", "", winner_name, flags=re.I)
        entered_inn = re.search(
            r"(?:\s+ИНН\s*[:№]?\s*|\s+)(\d{10}|\d{12})\s*$", declared_name, re.I
        )
        if entered_inn:
            declared_name = declared_name[: entered_inn.start()]
        if _org_key(declared_name) != _org_key(company) or (entered_inn and entered_inn[1] != inn):
            res.add(
                "Победитель",
                CLARIFY,
                f"При загрузке указан «{winner_name}», в записке найден «{company}». "
                "Уточните, чьё КП сверять с договором.",
            )
            return None
    _evidence(res, contract, company)
    records = [
        (file, text) for file, supplier_inn, text, _ in _offer_records(ctx) if supplier_inn == inn
    ]
    marked = [item for item in records if item[0].is_winner]
    matches = marked or records
    if len(matches) != 1:
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Не выделено единственное КП победителя по названию и ИНН.",
        )
        return None
    offer, text = matches[0]
    res.add(
        "Поставщик", OK, f"Выбранный поставщик «{company}», ИНН {inn}.", _evidence(res, offer, inn)
    )
    return offer, text


async def _winner_comparison(
    ctx: Ctx,
    res: Res,
    contract: FileData | None,
    note: FileData | None,
    conditions: FileData | None = None,
) -> None:
    selected = _winning_offer(ctx, res, contract, note)
    if selected is None or contract is None:
        return
    offer, text = selected
    if not contract.logical_id:
        _winner_positions(res, offer, text, contract)
    op = _price_from_total(text)
    cp = _price_from_total(contract.text)
    if op and cp:
        _evidence(res, offer, op[1])
        _evidence(res, contract, cp[1])
        same = op[0] == cp[0]
        status = OK if same else INSUFFICIENT
        res.add(
            "Извлечённая итоговая стоимость",
            status,
            f"КП: {op[0]} руб.; договор: {cp[0]} руб. Сверяется итог закупки с учётом состава позиций и налогов.",
        )
    agreed_payment = agreed_delivery = False
    if conditions:
        _compare_conditions(res, conditions, contract, ("Оплата",))
        agreed_payment = any(
            item["label"] == "Оплата" and item["status"] == OK for item in res.items
        )
        agreed_delivery = await _check_delivery_conditions(
            ctx, res, conditions, contract, allow_model=False
        )
    _compare_winner_terms(res, offer, text, contract, "5.1", agreed_payment=agreed_payment)
    _compare_winner_terms(res, offer, text, contract, "5.2")
    _compare_winner_terms(res, offer, text, contract, "5.3", agreed_delivery=agreed_delivery)
    res.add(
        "Технические характеристики",
        INSUFFICIENT,
        "Нужно подтвердить сопоставимость характеристик каждой позиции по КП и спецификации.",
    )


def _award_trace(
    ctx: Ctx,
    res: Res,
    note: FileData | None,
    conditions: FileData | None,
    competition: FileData | None,
    contract: FileData | None,
) -> None:
    subject_matches = _compare_subject(res, conditions, contract)
    _compare_quantity(res, conditions, contract, subject_matches)
    _competition_result(ctx, res, note, competition)
    winner = _winning_offer(ctx, res, contract, note)
    if not winner or not note or not contract or not competition:
        return

    company = SUPPLIER.search(norm_ws(note.text))
    reason = _match(r"^2\.\s*обоснование выбора поставщика[^\n]*", note.text)
    preference = reason and _match(r"предлож\w*\s+(?:наименьш\w*|минимальн\w*)\s+цен\w*", reason[0])
    if not company or not preference:
        res.add(
            "Основание выбора",
            INSUFFICIENT,
            "В записке не подтверждён выбор поставщика по минимальной цене.",
        )
        return

    _evidence(res, note, reason[0])
    subject = _field(conditions, CONDITION_FIELDS["Предмет"])
    ledger_subject = _match(r"\bпредмет\s+(?:договора|закупки)\s*:\s*([^\n]+)", competition.text)
    if not subject or not ledger_subject or _key(subject[1]) != _key(ledger_subject[1]):
        res.add(
            "Предмет сравнения",
            INSUFFICIENT,
            "Предмет конкурентного листа не удалось связать с основными условиями.",
        )
        return
    _evidence(res, competition, ledger_subject[0])
    suppliers = _suppliers(competition)
    records = list(_offer_records(ctx))
    totals = {}
    scopes = set()
    missing = []
    delivery = []
    for supplier in suppliers:
        offers = [
            (file, text) for file, _, text, _ in records if _offer_from_supplier(text, supplier)
        ]
        result = (
            _ledger_offer_total(res, competition, supplier, *offers[0])
            if len(offers) == 1
            else None
        )
        if result is None:
            missing.append(supplier)
        else:
            totals[_org_key(supplier)] = result[0]
            scopes.add(result[1])
            delivery.append(result[2])

    winner_total = totals.get(_org_key(company[1]))
    if missing or winner_total is None or len(totals) < 2 or len(scopes) != 1 or not all(delivery):
        res.add(
            "Сопоставление предложений",
            INSUFFICIENT,
            "Не подтверждены итоги сопоставимых КП по одному набору позиций с учётом НДС и доставки."
            + (f" Требуется сверка КП: {', '.join(missing)}." if missing else ""),
        )
        return
    lowest = min(totals.values())
    res.add(
        "Основание выбора",
        OK if winner_total == lowest else FAIL,
        f"В записке указан выбор по минимальной цене. Итог КП победителя {winner_total:.2f} руб., "
        f"минимальный сопоставимый итог по листу {lowest:.2f} руб.",
    )
    scope = next(iter(scopes))
    ledger_total = _column_rows(competition, (r"^общаястоимость",))
    scoped_totals = [
        parse_ru_number(values[0]) for row, values in ledger_total if tuple(row) in scope
    ]
    if len(scoped_totals) != len(scope) or any(total is None for total in scoped_totals):
        res.add(
            "Итог расчёта",
            INSUFFICIENT,
            "Не извлечена общая стоимость выбранных позиций конкурентного листа.",
        )
    elif sum(scoped_totals, Decimal(0)) == winner_total:
        res.add(
            "Итог расчёта",
            OK,
            f"Стоимость позиций по конкурентному листу совпадает с КП победителя: {winner_total:.2f} руб.",
        )
    else:
        res.add(
            "Итог расчёта",
            INSUFFICIENT,
            "Итог расчёта отличается от суммы КП победителя. Нужно подтвердить, какие начисления включены.",
        )
    contract_total = _price_from_total(contract.text)
    if not contract_total:
        res.add("Стоимость договора", INSUFFICIENT, "Итоговая стоимость в договоре не извлечена.")
        return
    res.add(
        "Стоимость договора",
        OK if contract_total[0] == winner_total else INSUFFICIENT,
        f"В договоре {contract_total[0]:.2f} руб., по КП победителя {winner_total:.2f} руб."
        + (" Требуется подтвердить изменение цены." if contract_total[0] != winner_total else ""),
        _evidence(res, contract, contract_total[1]),
    )


def _delivery_price(text: str) -> tuple[str, str] | None:
    values = {}
    for value, pattern in (
        (
            "включена",
            r"(?:доставк\w*|ТЗР)\s+включен[аоы]?\s*(?:в\s+(?:цену|стоимость))|"
            r"(?:цен[аы]|стоимость)\b[^.!?;]{0,80}?(?<!не )включа\w+[^.!?;]{0,160}?"
            r"(?:доставк|транспортиров)\w*",
        ),
        (
            "отдельно",
            r"(?:доставк\w*|ТЗР)\s+(?:оплачива(?:ется|ются)\s+(?:покупателем\s+)?отдельно|"
            r"не\s+включен[аоы]?\s+в\s+(?:цену|стоимость))|"
            r"(?:цен[аы]|стоимость)\b[^.!?;]{0,80}?не\s+включа\w+[^.!?;]{0,160}?"
            r"(?:доставк|транспортиров)\w*",
        ),
    ):
        match = _match(pattern, norm_ws(text))
        if match:
            values[value] = match[0]
    return next(iter(values.items())) if len(values) == 1 else None


DELIVERY_PAYER = r"доставк\w*.{0,70}?за\s+сч[её]т\s+(поставщика|покупателя)"
DELIVERY_ADDRESS = (
    r"(?:порядок отгрузки|место поставки|доставка).{0,130}?по адресу\s*[:,]?\s*([^\n]+)"
)


async def _check_delivery_conditions(
    ctx: Ctx,
    res: Res,
    conditions: FileData | None,
    contract: FileData | None,
    *,
    allow_model: bool = True,
) -> bool:
    if not conditions or not contract:
        res.add("Место и порядок поставки", INSUFFICIENT, "Нужны основные условия и договор.")
        return False
    delivery = _field(conditions, CONDITION_FIELDS["Место поставки"])
    order = _match(r"порядок отгрузки\s*:\s*([^\n]+)", contract.text)
    if delivery and order:
        left, right = delivery[1], order[1]
        lp, rp = (_match(DELIVERY_PAYER, text) for text in (left, right))
        la, ra = (_match(r"по адресу\s*[:,]?\s*([^\n]+)", text) for text in (left, right))
        _evidence(res, conditions, left)
        proof = _evidence(res, contract, order[0])
        if (
            lp
            and rp
            and _key(lp[1]) != _key(rp[1])
            and not (conditions.scanned or contract.scanned)
        ):
            res.add(
                "Сторона, несущая расходы на доставку",
                FAIL,
                f"Основные условия: за счёт {lp[1]}. Договор: за счёт {rp[1]}.",
                proof,
            )
            return False
        if lp and rp and la and ra and _key(lp[1]) == _key(rp[1]) and _key(la[1]) == _key(ra[1]):
            simple = (
                r"доставка(?: продукции)?(?: осуществляется\s*:?)?(?: автотранспортом)?\s+"
                r"за сч[её]т (?:поставщика|покупателя),?\s+до склада (?:покупателя|заказчика)"
                r"(?:\s*\(заказчика\))?"
            )
            if all(
                re.fullmatch(simple, text[: addr.start()].strip(), re.I)
                for text, addr in ((left, la), (right, ra))
            ):
                res.add(
                    "Место и порядок поставки",
                    OK,
                    f"В основных условиях и договоре согласована доставка до склада покупателя "
                    f"за счёт {rp[1]} по адресу {ra[1].rstrip('.')}.",
                    proof,
                )
                return True
            res.add(
                "Место и расходы на доставку",
                OK,
                "В основных условиях и договоре совпадают адрес и сторона, несущая расходы.",
                proof,
            )
    if (
        allow_model
        and conditions.identity != contract.identity
        and await compare_delivery(ctx.settings, res, conditions, contract)
    ):
        return False
    res.add(
        "Место и порядок поставки",
        INSUFFICIENT,
        "Порядок доставки по двум документам не подтверждён.",
    )
    return False


def _compare_winner_terms(
    res: Res,
    offer: FileData,
    text: str,
    contract: FileData,
    code: str,
    *,
    agreed_payment: bool = False,
    agreed_delivery: bool = False,
) -> None:
    """Сравниваем только однозначные условия и сохраняем доказательства из обоих файлов."""
    if code in {"5.1", "5.5"}:
        fields = (
            (
                "Размер аванса",
                r"(?<!\d)(\d{1,3})\s*%\s*(?:предоплат\w*|предварительн\w+\s+оплат\w*)",
            ),
            ("Срок оплаты", None),
        )
    elif code == "5.2":
        fields = (
            (
                "Сторона, несущая расходы на доставку",
                DELIVERY_PAYER,
            ),
            (
                "Включение доставки в цену",
                r"доставк\w*\s+(включена в(?: стоимость| цену)|оплачивается отдельно)",
            ),
        )
    else:
        fields = (
            ("Срок и событие для поставки", None),
            (
                "Сторона, несущая расходы на доставку",
                DELIVERY_PAYER,
            ),
            (
                "Адрес поставки",
                DELIVERY_ADDRESS,
            ),
        )
    for label, pattern in fields:
        if label == "Включение доставки в цену":
            left, right = (_delivery_price(source) for source in (text, contract.text))
        elif pattern:
            values = []
            for source in (text, contract.text):
                matches = {_key(m[1]): m[0] for m in re.finditer(pattern, source, re.I)}
                values.append(next(iter(matches.items())) if len(matches) == 1 else None)
            left, right = values
        else:
            term = "оплат" if code in {"5.1", "5.5"} else "поставк"
            left, right = (_term_value(source, term) for source in (text, contract.text))
        for file, value in ((offer, left), (contract, right)):
            if value:
                _evidence(res, file, value[1])
        if (
            label == "Адрес поставки"
            and agreed_delivery
            and left is None
            and right is not None
            and _match(DELIVERY_PAYER, text)
            and not _match(
                r"\b(?:самовывоз|место поставки|адрес доставки|доставк\w*[^\n]{0,70}адрес)\b", text
            )
        ):
            res.add(
                label,
                NOT_REQUIRED,
                f"КП определяет сторону, несущую расходы. Адрес согласован в основных условиях и договоре: {right[1]}",
            )
            continue
        if label == "Срок оплаты" and agreed_payment and left is None and right is not None:
            clauses = re.findall(r"(?im)^\s*(?:условия|форма)\s+оплаты\s*[:–—-]\s*([^\n]+)", text)
            other_payment = _match(
                r"^[ \t]*(?:оплатить|плат[её]ж|предоплата|аванс|"
                r"окончательный расч[её]т|срок оплаты)\b",
                text,
            )
            if (
                len(clauses) == 1
                and not other_payment
                and re.fullmatch(
                    r"100\s*%\s*(?:предоплата|предварительная\s+оплата)[.\s]*", clauses[0], re.I
                )
                and _match(r"100\s*%\s*(?:предоплат\w*|предварительн\w+\s+оплат\w*)", right[1])
            ):
                res.add(
                    label,
                    NOT_REQUIRED,
                    f"В КП указана 100% предоплата. Срок согласован в основных условиях и договоре: {right[1]}",
                    _evidence(res, offer, clauses[0]),
                )
                continue
        if not left or not right:
            missing = (
                "КП и договоре" if not left and not right else "КП" if not left else "договоре"
            )
            known = f" КП: {left[1]}." if left else f" Договор: {right[1]}." if right else ""
            res.add(
                label,
                INSUFFICIENT,
                f"Для сравнения КП с договором условие не подтверждено в {missing}.{known}",
            )
        elif left[0] == right[0]:
            res.add(label, OK, f"КП: {left[1]}. Договор: {right[1]}.")
        else:
            res.add(
                label,
                INSUFFICIENT
                if label == "Адрес поставки"
                else WARN
                if offer.scanned or contract.scanned
                else FAIL,
                f"КП: {left[1]}. Договор: {right[1]}.",
            )


def _key(value: str) -> str:
    return re.sub(r"[^\w]", "", value.casefold().replace("ё", "е"))


def _compare_ledger_specification(
    res: Res, conditions: FileData | None, ledger: FileData | None, contract: FileData | None
) -> None:
    if not conditions or not ledger or not contract:
        res.add(
            "Характеристики",
            INSUFFICIENT,
            "Нужны основные условия, конкурентный лист и спецификация.",
        )
        return
    names = {
        file.identity: [
            (row, label)
            for row, (label,) in _column_rows(file, (column,))
            if _ordinal(row) is not None
        ]
        for file, column in (
            (ledger, r"^наименованиекаждойединицы"),
            (contract, r"^наименованиепродукциипоенс"),
        )
    }
    if ledger.identity == contract.identity:
        res.add(
            "Характеристики",
            INSUFFICIENT,
            "В одном файле не выделены отдельные таблицы листа и спецификации.",
        )
        return
    expected, actual = names[ledger.identity], names[contract.identity]

    def normalize(label: str) -> str:
        return norm_ws(label).casefold().replace("c", "с").replace("x", "х")

    contract_lines = {normalize(label): row for row, label in actual}
    requirements = r"^технические(?:требования|характеристики)"
    separately_specified = _field(
        conditions, r"^технические\s+(?:требования|характеристики)"
    ) or any(_ordinal(row) is not None for row, _ in _column_rows(ledger, (requirements,)))
    if (
        expected
        and len(expected) == len(actual) == len(contract_lines)
        and len({normalize(label) for _, label in expected}) == len(expected)
        and all(
            _article_numbers(label) and normalize(label) in contract_lines for _, label in expected
        )
    ):
        for row, label in expected:
            _row_evidence(res, ledger, row)
            res.add(
                "Характеристики позиции",
                OK,
                f"Артикул и описание в конкурентном листе совпадают со спецификацией: {label}.",
                _row_evidence(res, contract, contract_lines[normalize(label)]),
            )
        if not separately_specified:
            return
        res.add(
            "Технические требования",
            INSUFFICIENT,
            "Нужно сопоставить требования, приведённые отдельно от описания позиции.",
        )
    else:
        res.add(
            "Характеристики",
            INSUFFICIENT,
            "Не найдены однозначно связанные описания позиций конкурентного листа и спецификации.",
        )


def _term_value(text: str, term: str) -> tuple[str, str] | None:
    separators = r"(?im)(?:^|\n)\s*(?:\d+\.\s*)?"
    heading = (
        r"(?:условия\s+оплаты|форма\s+оплаты)"
        if term == "оплат"
        else r"срок\s+поставки(?:\s+продукции)?"
    )
    events = (
        (r"подписан\w+\s+договор", "подписание"),
        (
            r"перечислен\w+\s+(?:\d+\s*%\s*)?(?:предоплат|предварительн\w+\s+оплат)",
            "перечисление предоплаты",
        ),
        (
            r"получен\w+\s+(?:\d+\s*%\s*)?(?:предоплат|предварительн\w+\s+оплат)",
            "получение предоплаты",
        ),
        (
            r"внесен\w+\s+(?:\d+\s*%\s*)?(?:предоплат|предварительн\w+\s+оплат)",
            "внесение предоплаты",
        ),
        (r"при[её]мк|при[её]моч", "приёмка"),
    )
    candidates = {}
    for match in re.finditer(separators + heading + r"\s*[:–—-]\s*([^\n]+)", text):
        clause = match[1]
        dates = list(DAYS_RE.finditer(clause))
        if len(dates) != 1:
            continue
        days = dates[0]
        if re.search(r"\d\s*[-–—]\s*$", clause[: days.start()]):
            continue
        unit = (days[2] or "").lower()
        event = next(
            (name for pattern, name in events if _match(pattern, clause[days.end() :])), None
        )
        if unit and event:
            candidates[f"{int(days[1])}:{unit[:3]}:{event}"] = match[0].strip()
    return next(iter(candidates.items())) if len(candidates) == 1 else None


async def evaluate(ctx: Ctx, code: str) -> Res:
    res = Res()
    note = _find(ctx, NOTE)
    conditions = _find(ctx, CONDITIONS)
    competition = _find(ctx, COMPETITION)
    contract = next((file for file in ctx.role("contract") if file.ok), None) or _find(
        ctx, CONTRACT
    )

    if code == "1.1":
        _note_result(ctx, res, note, competition)
    elif code == "1.2":
        _conditions_result(ctx, res, conditions, note)
    elif code in {"1.3", "4.1"}:
        kind = _contract_kind(contract)
        if not contract:
            _missing(
                ctx,
                res,
                "Договорной документ",
                "Инструкция, п. 1.3, требует проект договора или договорное письмо. Подходящий файл не обнаружен.",
                True,
            )
        elif kind:
            res.add("Вид договора", OK, kind[0], _evidence(res, contract, kind[1]))
        else:
            res.add(
                "Вид договора",
                INSUFFICIENT,
                "Не найден надёжный признак договорного письма или проекта.",
            )
        if code == "1.3" and contract:
            _compare_subject(res, conditions, contract)
    elif code == "2.1":
        source = _field(conditions, CONDITION_FIELDS["ОКПД2"])
        codes = (
            set(re.findall(r"\b\d{2}\.\d{2}\.\d{2}(?:\.\d{3})?\b", source[1])) if source else set()
        )
        if source and codes and conditions:
            _evidence(res, conditions, source[0])
            ledger = set(competition.extracted.get("okpd2", [])) if competition else set()
            res.add(
                "Коды в документах",
                OK if codes <= ledger else INSUFFICIENT,
                f"Основные условия: {', '.join(sorted(codes))}. Конкурентный лист: {', '.join(sorted(ledger)) or 'код не извлечён'}.",
            )
            if competition:
                for known in sorted(codes & ledger):
                    _evidence(res, competition, known)
        else:
            res.add("ОКПД2", INSUFFICIENT, "Код из основных условий не извлечён.")
        known_codes = {}
        for code_value in sorted(codes):
            record = await okpd2.get_code(ctx.session, code_value)
            if record:
                known_codes[code_value] = record.name
                res.add("Код в справочнике ОКПД2", OK, f"{code_value} — {record.name}")
            else:
                res.add(
                    "Код в справочнике ОКПД2",
                    INSUFFICIENT,
                    f"Код {code_value} не найден в действующей редакции справочника.",
                )
        subject = _field(conditions, CONDITION_FIELDS["Предмет"])
        if subject:
            query = re.sub(r"\b(?:поставка|закупка|приобретение)\b", "", subject[1], flags=re.I)
            query = re.sub(r"\(\d+\)", "", query).strip()
            candidates = await okpd2.search(ctx.session, query, limit=3) if query else []
            if len(codes) == 1 and len(candidates) == 1 and candidates[0][0].code in codes:
                res.add(
                    "Номенклатура по справочнику",
                    OK,
                    f"Найдено однозначное совпадение по названию: {candidates[0][0].name}.",
                    _evidence(res, conditions, subject[1]) if conditions else None,
                )
            else:
                if len(codes) == 1 and len(known_codes) == 1:
                    known, official_name = next(iter(known_codes.items()))
                    semantic = await compare_okpd2_name(
                        ctx.settings, res, query, known, official_name
                    )
                    if semantic and semantic[0] != "insufficient":
                        res.add(
                            "Номенклатура по справочнику",
                            OK if semantic[0] == "match" else WARN,
                            f"ОКПД2 {known} — {official_name}. {semantic[1]}",
                            _evidence(res, conditions, subject[1]) if conditions else None,
                        )
                        return res.finish(
                            "Проверенные поля соответствуют требованию.",
                            "Проверьте соответствие предмета закупки коду ОКПД2.",
                        )
                detail = "; ".join(f"{row.code} — {row.name}" for row, _ in candidates)
                res.add(
                    "Номенклатура по справочнику",
                    INSUFFICIENT,
                    f"Нужно подтвердить код для «{query}». "
                    + (
                        f"Кандидаты: {detail}."
                        if detail
                        else "Однозначного совпадения по названию нет."
                    ),
                    _evidence(res, conditions, subject[1]) if conditions else None,
                )
    elif code in {"2.2", "2.3", "2.4"}:
        await _ens(ctx, res, code, note, conditions, contract)
        if not ctx.cache.get("ens", {}).get("error") and (
            codes_to_check := res.values.get("okved2_codes")
        ):
            catalog = (await get_flag(ctx.session, okved2.FLAG, {})).get("codes", {})
            if catalog:
                for value in sorted(set(codes_to_check)):
                    name = catalog.get(value)
                    res.add(
                        "Код в справочнике ОКВЭД2",
                        OK if name else INSUFFICIENT,
                        f"{value} — {name}"
                        if name
                        else f"Код {value} отсутствует в загруженном справочнике.",
                    )
    elif code.startswith("3."):
        label = f"9.3.4({code[-1]})"
        res.epoz = await ctx.cite([("main", label)])
        res.add(
            "История закупок",
            INSUFFICIENT,
            f"Автоматическая проверка истории и дробления недоступна. Нужна история закупок по ОКПД2 и данные для проверки подп. {label}."
            + (" Текст подпункта в редакции не найден." if not res.epoz else ""),
        )
    elif code in {"4.2", "4.3", "4.4"}:
        _check_contract_form(res, code, note, contract)
    elif code == "4.5":
        _check_legal_memo(ctx, res, note, contract)
    elif code == "4.6":
        _goz(res, note)
    elif code == "4.7":
        await _check_goz_section(ctx, res, note, contract)
    elif code == "5.2":
        price = _field(conditions, r"порядок формирования цены")
        source_price = _delivery_price(price[1]) if price else None
        if conditions and source_price:
            res.add(
                "ТЗР в основных условиях",
                OK,
                f"Основные условия: {source_price[1]}.",
                _evidence(res, conditions, source_price[1]),
            )
        contract_price = _delivery_price(contract.text) if contract else None
        if contract and contract_price:
            compared = source_price and source_price[0] != contract_price[0]
            res.add(
                "ТЗР в договоре",
                (INSUFFICIENT if contract.scanned or conditions.scanned else FAIL)
                if compared
                else OK,
                f"Основные условия и договор расходятся: {source_price[1]}; {contract_price[1]}."
                if compared
                else f"Договор: {contract_price[1]}.",
                _evidence(res, contract, contract_price[1]),
            )
        selected = _winning_offer(ctx, res, contract, note)
        if selected and contract:
            _compare_winner_terms(res, *selected, contract, "5.2")
    elif code in {"5.1", "5.3", "5.4", "5.5", "7.1"}:
        if code in {"5.1", "5.5", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Оплата",))
        agreed_delivery = False
        if code in {"5.3", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Срок поставки",))
            agreed_delivery = await _check_delivery_conditions(
                ctx, res, conditions, contract, allow_model=code == "5.3"
            )
        if code in {"5.4", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Срок исполнения",))
        if code in {"5.1", "5.3", "5.5"}:
            selected = _winning_offer(ctx, res, contract, note)
            if selected and contract:
                agreed_payment = code in {"5.1", "5.5"} and any(
                    item["label"] == "Оплата" and item["status"] == OK for item in res.items
                )
                _compare_winner_terms(
                    res,
                    *selected,
                    contract,
                    code,
                    agreed_payment=agreed_payment,
                    agreed_delivery=agreed_delivery,
                )
        if code == "7.1":
            subject_matches = _compare_subject(res, conditions, contract)
            _compare_quantity(res, conditions, contract, subject_matches)
            if not (contract and contract.logical_id and competition):
                _compare_ledger_specification(res, conditions, competition, contract)
    elif code in {"5.7", "7.4"}:
        await _winner_comparison(ctx, res, contract, note, conditions)
    elif code in {"1.4", "6.4", "6.5"}:
        _threshold(ctx, res, note, competition, code)
        if code == "1.4" and not any(f.logical_id for f in ctx.files):
            _compare_offer_items(ctx, res, contract, "7.2")
    elif code in {"6.1", "6.2"}:
        found = _find_request(ctx, note)
        if found is None:
            unreadable = any(_unresolved(f) for f in ctx.files)
            attachments = _match(DECLARED_ATTACHMENTS, note.text) if note else None
            declared = attachments and _match(REQUEST_TITLE, attachments[1])
            res.add(
                "Запрос КП",
                INSUFFICIENT
                if unreadable
                else FAIL
                if declared and code == "6.1"
                else NOT_REQUIRED,
                "В прочитанных файлах запрос не найден. Часть файлов не удалось прочитать или классифицировать."
                if unreadable
                else "Запрос указан в перечне приложений, но отсутствует в пакете."
                if declared and code == "6.1"
                else "Запрос КП отсутствует. Проверка Приложения №14 неприменима."
                if code == "6.2"
                else "Запрос КП необязателен и в пакете отсутствует.",
            )
        elif code == "6.1":
            request, excerpt = found
            res.add(
                "Запрос КП",
                OK,
                f"Найден запрос: {request.name}.",
                _evidence(res, request, excerpt) if excerpt else None,
            )
        else:
            await _check_payment_appendix(ctx, res, conditions, found[0])
            if not res.items:
                res.add(
                    "Оплата в запросе КП",
                    INSUFFICIENT,
                    "Не установлен код ОКПД2 или применимый предел оплаты из Приложения №14.",
                )
    elif code == "6.3":
        _check_offer_replies(ctx, res, note)
    elif code == "7.5":
        _award_trace(ctx, res, note, conditions, competition, contract)
    elif code == "6.9":
        _arithmetic(res, competition)
    elif code in {"6.6", "6.7", "6.8", "7.2"}:
        if code == "7.2":
            _compare_subject(res, conditions, contract)
        if not any(f.logical_id for f in ctx.files):
            _compare_offer_items(ctx, res, contract, code)
    elif code == "7.3":
        _competition_result(ctx, res, note, competition)
        if competition:
            _compare_ledger(ctx, res, competition)
    else:
        res.add("Данные для проверки", *UNAVAILABLE[code])

    return res.finish(
        "Проверенные поля соответствуют требованию.", "Зафиксировано расхождение с требованием."
    )


def _compare_subject(res: Res, conditions: FileData | None, contract: FileData | None) -> bool:
    source = _field(conditions, CONDITION_FIELDS["Предмет"])
    rows = list(_columns(contract, (r"^наименованиепродукции|^наименованиекаждойединицы",)))
    if not conditions or not source or not contract or not rows:
        res.add(
            "Предмет и спецификация",
            INSUFFICIENT,
            "Нужны предмет из основных условий и номенклатура спецификации.",
        )
        return False
    _evidence(res, conditions, source[0])
    subject = re.sub(r"\(\d+\)", "", source[1].casefold())
    words = re.findall(r"[а-яёa-z]{3,}", subject)
    group = next((w for w in words if w not in {"поставка", "закупка", "приобретение"}), "")
    key = group[:3] if len(group) <= 4 else group[:4]
    codes = re.findall(r"(?:[а-яёa-z]+-)?\d+-\d+|[а-яёa-z]+-\d+", subject)
    unmatched = [
        row[0]
        for row in rows
        if not key
        or key not in row[0].casefold()
        or any(code not in row[0].casefold() for code in codes)
    ]
    if unmatched:
        res.add(
            "Предмет и спецификация",
            INSUFFICIENT,
            f"Предмет «{source[1]}» не удалось связать со строками спецификации ({len(unmatched)} из {len(rows)}). "
            + "Примеры — "
            + ", ".join(label[:80] for label in unmatched[:3])
            + ".",
        )
        return False
    for (name,) in rows:
        _evidence(res, contract, name)
    res.add(
        "Предмет и спецификация",
        OK,
        f"Основные условия: {source[1]}; группы номенклатуры прослеживаются в {len(rows)} строках спецификации.",
    )
    return True
