"""Правила инструкции заказчика и доказательства из документов одной проверки."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from epoz.checks.extract import payment_days
from epoz.checks.pkg import FileData
from epoz.checks.rules import CLARIFY, FAIL, INSUFFICIENT, NOT_REQUIRED, OK, Ctx, Res
from epoz.checks.textutil import INN_RE, norm_ws, parse_ru_number, sq

NOTE = r"пояснительная\s+записка"
CONDITIONS = r"^основные\s+условия\s+закупки\s*$"
COMPETITION = r"^конкурентный лист(?:\s+и\s+заключение|\s+к\s+заявке|\s*$)"
CONTRACT = r"^(?:договорное\s+письмо|договор\s*(?:№|поставки|оказания|подряда))|настоящее письмо считать договорным"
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
    res.add(
        "Реквизиты поставщика",
        INSUFFICIENT,
        "Для сверки ИНН, КПП, ОГРН и адреса нужен источник АС ФЗД или ЕГРЮЛ.",
    )
    _competition_result(ctx, res, note, competition)
    res.add(
        "Даты и номера приложений",
        INSUFFICIENT,
        "Проверить все позиции перечня можно после выделения каждого вложенного запроса, счёта и ответа.",
    )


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
    _missing(
        ctx,
        res,
        "Конкурентный лист",
        "В перечне приложений указан конкурентный лист, среди доступных файлов лист не обнаружен."
        if mention
        else "Уточните обязательность конкурентного листа по применимой методике и наличие его внутри приложений.",
        bool(mention),
    )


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


def _column_rows(file: FileData | None, patterns: tuple[str, ...]):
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
                if all(cells):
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
        if norm_ws(source[1]).casefold().rstrip(".") == target.casefold().rstrip("."):
            res.add(label, OK, f"Условие совпадает: {target}")
        else:
            res.add(
                label,
                INSUFFICIENT,
                f"Основные условия: {source[1]} Договор: {target} Нужна проверка смысловой эквивалентности.",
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


def _arithmetic(res: Res, competition: FileData | None) -> None:
    columns = (r"кол-?во|количеств", r"^нмц\(", r"^общаястоимость")
    rows = 0
    for row, cells in _column_rows(competition, columns):
        qty, price, total = (parse_ru_number(s) for s in cells)
        if qty is None or price is None or total is None or competition is None:
            continue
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
    res.add(
        "Полнота расчёта",
        INSUFFICIENT,
        "Для полной проверки нужны исходные цены КП и применимая формула НМЦ, правила доставки, налогов и округления."
        if rows
        else "Не извлечены связанные количество, цена НМЦ за единицу и общая стоимость строки.",
    )


UNAVAILABLE = {
    "4.3": (INSUFFICIENT, "Нужны утверждённые формы и идентифицируемая редакция формы в пакете."),
    "4.4": (CLARIFY, "Нужны применимая утверждённая форма и перечень её обязательных пунктов."),
    "4.5": (
        CLARIFY,
        "Нужно правило направления записки на ЮрУ для установленного вида и формы договора.",
    ),
    "4.7": (CLARIFY, "Уточните условия применения раздела 19.2 к этой закупке."),
    "5.2": (
        CLARIFY,
        "Нужно установить, предусмотрены ли расходы к отдельной оплате или включены в цену по согласованным условиям.",
    ),
    "6.1": (
        CLARIFY,
        "Нужно установить порядок закупки и обязательность запроса по применимой методике.",
    ),
    "6.2": (CLARIFY, "Уточните, приложение №14 какого документа задаёт требования к запросу КП."),
    "6.3": (
        INSUFFICIENT,
        "Нужна разбивка приложений по запросам, ответам, счетам и поставщикам, включая даты и реквизиты.",
    ),
    "6.6": (
        INSUFFICIENT,
        "Нужно выделить номенклатуру, модели и артикулы каждого отдельного предложения.",
    ),
    "6.7": (
        INSUFFICIENT,
        "Нужны сопоставимые технические параметры по каждой позиции и каждому КП.",
    ),
    "6.8": (
        INSUFFICIENT,
        "Нужны количества по отдельным КП и объяснение учёта различий в расчёте.",
    ),
    "7.5": (
        INSUFFICIENT,
        "Нужно подтвердить цепочку между потребностью, каждым КП, расчётом и выбранным поставщиком.",
    ),
}


def _reference(res: Res, title: str, label: str, text: str) -> None:
    res.epoz.append({"part": title, "part_title": title, "label": label, "text": text})


def _ens(
    res: Res,
    code: str,
    note: FileData | None,
    conditions: FileData | None,
    contract: FileData | None,
) -> None:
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
    if code == "2.2":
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
        status = INSUFFICIENT if not _match(r"^\d{4,}$", ens_code) else OK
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
    if code == "2.4":
        res.add(
            "Сопоставление с ЕНС",
            INSUFFICIENT,
            "Нужны карточки ЕНС из АС ФЗД и акт альтернативных единиц для сверки всех полей.",
        )


def _threshold(res: Res, note: FileData | None, competition: FileData | None, code: str) -> None:
    basis = note and _match(r"6\.6\.2\s*\(\s*39\s*\)", note.text)
    if not note or not basis:
        res.add(
            "Методика НМЦ", CLARIFY, "Нужно установить основание закупки и применимую методику."
        )
        return
    _evidence(res, note, basis.group(0))
    _reference(
        res,
        "Методические рекомендации к приказу №512к от 28.05.2024",
        "5.2",
        "Анализ рынка: корректировка цены ранее приобретённой продукции по пп. 5.5–5.7 либо не менее трёх предложений разных поставщиков. Во втором случае датировка КП — не ранее 30 дней до запуска закупки на согласование.",
    )
    if code == "6.5":
        res.add(
            "Актуальность",
            INSUFFICIENT,
            "Для способа с ценовыми предложениями нужны даты каждого применённого КП и дата запуска на согласование. Дата расчёта НМЦ её не заменяет.",
        )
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
    res.add(
        "Количество предложений",
        INSUFFICIENT,
        f"В шапке конкурентного листа распознано поставщиков: {len(names)}. Требуется не менее 3 отдельных КП для способа по п. 5.2(2). Нужна сверка с самими предложениями и подтверждение способа расчёта.",
    )


def _suppliers(competition: FileData | None) -> list[str]:
    if not competition:
        return []
    names = set()
    for table in competition.tables:
        for row in table[:5]:
            for cell in row:
                org = _match(r'(?:ООО|АО|ПАО|ИП)\s*["«]([^"»]+)["»]', cell)
                if org:
                    names.add(org.group(1))
    return sorted(names)


def _org_key(name: str) -> str:
    return re.sub(r"[^а-яёa-z0-9]", "", name.casefold())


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


def _compare_offer_subject(ctx: Ctx, res: Res, conditions: FileData | None) -> None:
    subject = _field(conditions, CONDITION_FIELDS["Предмет"])
    offers = [f for f in ctx.role("kp") if f.ok]
    if not conditions or not subject or not offers:
        res.add(
            "Предмет запроса и КП",
            INSUFFICIENT,
            "Не извлечены предмет или доступный текст предложений.",
        )
        return
    _evidence(res, conditions, subject[0])
    words = re.findall(r"[а-яёa-z0-9-]{4,}", subject[1].casefold())
    keys = [w[:4] for w in words if w not in {"поставка", "закупка", "приобретение"}]
    for offer in offers:
        same = next(
            (
                line
                for line in offer.text.splitlines()
                if keys and all(k in line.casefold() for k in keys)
            ),
            None,
        )
        if same:
            res.add("Упоминание предмета в приложении", OK, subject[1], _evidence(res, offer, same))
        else:
            res.add(
                "Документ с предложениями",
                INSUFFICIENT,
                f"Не установлена связь предмета «{subject[1]}» с отдельной позицией файла «{offer.name}».",
            )
    res.add(
        "Объём и требования по каждому КП",
        INSUFFICIENT,
        "Нужна разбивка файла на отдельные КП и сопоставление их позиций, технических требований и условий поставки.",
    )


def _compare_ledger(ctx: Ctx, res: Res, competition: FileData) -> None:
    names = _suppliers(competition)
    offers = [f for f in ctx.role("kp") if f.ok]
    for name in names:
        ledger_ref = _evidence(res, competition, name)
        match = next(
            ((offer, found) for offer in offers if (found := _named_quotes(offer, name))), None
        )
        if match:
            _evidence(res, *match)
        res.add(
            "Поставщик в конкурентном листе",
            OK if match else INSUFFICIENT,
            f"«{name}»: "
            + (
                "наименование найдено в приложении с КП."
                if match
                else "нет уверенного соответствия отдельному КП."
            ),
            ledger_ref,
        )
    res.add(
        "Позиции, объёмы и цены",
        INSUFFICIENT,
        "Для сверки каждой цены нужны отдельные предложения и связь их строк с колонками и позициями листа.",
    )


def _price_from_total(text: str) -> tuple[Decimal, str] | None:
    match = _match(
        r"(?:всего наименований[^\n]{0,45}на сумму|итого(?: с ндс)?)\s*:?\s*(\d[\d \u00a0]*[,.]\d{2})\s*(?:руб|rub)",
        text,
    )
    value = parse_ru_number(match.group(1)) if match else None
    return (value, match.group(0)) if value is not None and match else None


def _winner_comparison(
    ctx: Ctx, res: Res, contract: FileData | None, note: FileData | None
) -> None:
    if not contract or not note:
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Нужны договор и записка с идентификацией выбранного поставщика.",
        )
        return
    supplier = _match(
        r'(?:заключени[яеи] договора[^\n]+?\s+с|поставщика[^\n]*?:)\s*(?:ООО|АО|ПАО|ИП)\s*(?:[А-Яа-я]{1,12}\s+){0,3}["«“]([^"»”]+)["»”][^\n]{0,100}?ИНН\s*(\d{10,12})',
        note.text,
    )
    if not supplier or not _named_quotes(contract, supplier.group(1)):
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Не подтверждена связь выбранного поставщика из записки с договором.",
        )
        return
    company, inn = supplier.groups()
    _evidence(res, note, inn)
    _evidence(res, contract, company)
    offers = [f for f in ctx.role("kp") if f.ok]
    marked = [offer for offer in offers if offer.is_winner]
    matches: list[tuple[FileData, str]] = []
    for offer in marked or offers:
        pages = {chunk.page for chunk in offer.chunks if inn in chunk.text}
        snippets = [
            "\n".join(chunk.text for chunk in offer.chunks if chunk.page == page)
            for page in pages
            if page is not None
        ] or [offer.text]
        for text in snippets:
            if (
                _named_quotes(offer, company)
                and inn in {m.group(1) for m in INN_RE.finditer(text)}
                and _match(r"сч[её]т на оплату|коммерческое предложение", text)
                and _price_from_total(text)
            ):
                matches.append((offer, text))
    if len(matches) != 1:
        res.add(
            "КП победителя",
            INSUFFICIENT,
            "Не выделено единственное КП победителя с надёжным ИНН и итоговой суммой.",
        )
        return
    offer, text = matches[0]
    res.add(
        "Поставщик", OK, f"Выбранный поставщик «{company}», ИНН {inn}.", _evidence(res, offer, inn)
    )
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
    offer_pay, contract_pay = payment_days(text), payment_days(contract.text)
    if offer_pay and contract_pay:
        _evidence(res, offer, offer_pay["quote"])
        _evidence(res, contract, contract_pay["quote"])
    res.add(
        "Согласованные условия",
        INSUFFICIENT,
        "Нужно сверить каждую позицию, характеристики и согласованные условия исполнения договора.",
    )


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
        res.add(
            "Соответствие номенклатуре",
            INSUFFICIENT,
            "Нужно однозначно сопоставить каждую позицию с карточкой справочника ОКПД2.",
        )
    elif code in {"2.2", "2.3", "2.4"}:
        _ens(res, code, note, conditions, contract)
    elif code.startswith("3."):
        label = f"9.3.4({code[-1]})"
        res.epoz = await ctx.cite([("main", label)])
        res.add(
            "История закупок",
            INSUFFICIENT,
            f"Нужна история закупок по ОКПД2 и данные для проверки подп. {label}."
            + (" Текст подпункта в редакции не найден." if not res.epoz else ""),
        )
    elif code == "4.2":
        classification = Res()
        goz = _goz(classification, note)
        kind = _contract_kind(contract)
        _reference(
            res,
            "Приказ №155к от 18.02.2025",
            "1",
            "Приказ изменяет типовую форму договорного письма (оферты) для закупок в рамках ГОЗ.",
        )
        if goz:
            res.quotes.extend(classification.quotes)
        if kind and contract:
            _evidence(res, contract, kind[1])
        if goz == "неГОЗ" or (kind and kind[0] == "Проект договора"):
            res.add(
                "Применимость приказа",
                NOT_REQUIRED,
                "По документам это не договорное письмо для закупки в рамках ГОЗ.",
            )
        elif goz == "ГОЗ" and kind:
            res.add(
                "Применимость приказа",
                INSUFFICIENT,
                "Приказ применяется к данному виду документа; нужны проверка версии шаблона и поэлементная сверка приложения к приказу.",
            )
        else:
            res.add(
                "Применимость приказа",
                CLARIFY,
                "Нужны документально подтверждённые вид договора и категория ГОЗ/неГОЗ.",
            )
    elif code == "4.6":
        _goz(res, note)
    elif code in {"5.1", "5.3", "5.4", "5.5", "7.1"}:
        if code in {"5.1", "5.5", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Оплата",))
        if code in {"5.3", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Срок поставки",))
            res.add(
                "Место и порядок поставки",
                INSUFFICIENT,
                "Нужно сопоставить согласованное место, сторону, несущую расходы, и порядок передачи.",
            )
        if code in {"5.4", "7.1"}:
            _compare_conditions(res, conditions, contract, ("Срок исполнения",))
        if code in {"5.1", "5.3", "5.5"}:
            res.add(
                "Условия победителя",
                INSUFFICIENT,
                "Нужна поэлементная сверка соответствующих условий с отдельным КП победителя.",
            )
        if code == "7.1":
            subject_matches = _compare_subject(res, conditions, contract)
            _compare_quantity(res, conditions, contract, subject_matches)
            res.add(
                "Характеристики",
                INSUFFICIENT,
                "Нужны связанные позиции с подтверждёнными техническими требованиями.",
            )
    elif code in {"5.7", "7.4"}:
        _winner_comparison(ctx, res, contract, note)
    elif code in {"1.4", "6.4", "6.5"}:
        _threshold(res, note, competition, code)
    elif code == "6.1":
        res.epoz = await ctx.cite([("app5", "6.5")])
        pattern = r"(?:прошу|просим)[^\n]{0,150}(?:направить|предоставить)[^\n]{0,50}(?:коммерческое|ценовое) предложение"
        request = ctx.first_ok("request") or _find(ctx, pattern)
        if request:
            match = _match(pattern, request.text)
            res.add(
                "Запрос КП",
                OK,
                f"В пакете найден материал запроса: {request.name}.",
                _evidence(res, request, match.group(0)) if match else None,
            )
        res.add(
            "Требования к запросу и связь с ответами",
            INSUFFICIENT if request else CLARIFY,
            "Требуется полный текст п. 6.5 Приложения №5, подтверждение применимости и документы, связывающие запрос с отдельными ответами.",
        )
    elif code == "7.5":
        subject = _field(conditions, CONDITION_FIELDS["Предмет"])
        quantity = _field(conditions, CONDITION_FIELDS["Объём"])
        if conditions and subject and quantity:
            for item in (subject, quantity):
                _evidence(res, conditions, item[0])
            res.add("Потребность и объём", OK, f"{subject[1]}. Объём: {quantity[1]}.")
        _competition_result(ctx, res, note, competition)
        _winner_comparison(ctx, res, contract, note)
        res.add(
            "Прослеживаемость",
            INSUFFICIENT,
            "Нужно подтвердить, какие КП учтены в расчёте, способ сравнения и основание выбора поставщика.",
        )
    elif code == "6.9":
        _arithmetic(res, competition)
    elif code == "7.2":
        _compare_offer_subject(ctx, res, conditions)
    elif code == "7.3":
        _competition_result(ctx, res, note, competition)
        if competition:
            _compare_ledger(ctx, res, competition)
    else:
        res.add("Данные для проверки", *UNAVAILABLE[code])
        if code == "4.7":
            res.epoz = await ctx.cite([("main", "19.2")])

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
    if not key or any(
        key not in row[0].casefold() or any(code not in row[0].casefold() for code in codes)
        for row in rows
    ):
        res.add(
            "Предмет и спецификация",
            INSUFFICIENT,
            "Требуется предметная сверка обобщённого названия и каждой позиции спецификации.",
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
