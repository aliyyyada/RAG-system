"""Детерминированная проекция пакета. Границы — смещения Unicode в исходном тексте."""

import re
from dataclasses import replace
from decimal import Decimal

from epoz.checks import pkg, positions
from epoz.checks.extract import extract_file
from epoz.checks.roles import ROLES, detect_role
from epoz.checks.textutil import INN_RE, md_tables, norm_ws

BASIS = "6.6.2(39)"
PROFILES = {BASIS: dict(limit="500000", amount="note", vat="gross", suppliers=1)}
LABELS = {**ROLES, "invoice": "Счёт", "letter": "Договорное письмо", "draft": "Проект договора"}
ALIASES = {"invoice": "kp", "letter": "contract", "draft": "contract"}
PAGE = re.compile(r"(?m)^---\s*стр\.\s*(\d+)\s*---")
HEAD = re.compile(
    r"(?im)^[ \t#]*(коммерческое предложение|ценовое предложение|КП(?=\s*№)|сч[её]т(?: на оплату)?(?=\s*№)|пояснительная записка|основные условия закупки|техническое задание|конкурентный лист|расч[её]т НМЦ|проект договора|договорное письмо|выписка из ЕГРЮЛ|запрос КП)\b[^\n]*"
)
ORG = re.compile(
    r'(?:\b(?:ООО|АО|ПАО|ЗАО|ОАО|ИП|общество с ограниченной ответственностью|акционерное общество)\s*)(?:[«"“][^»"”\n]+[»"”]|[\w .-]{2,90})(?=[\s,;|(]|$)',
    re.I,
)
CHOICE = re.compile(
    r"выбран(?:ный)? поставщик|победител\w*|заключени[яеи] договора.{0,220}? с |заключить договор с |как с единственным поставщиком|^поставщик\s*:",
    re.I | re.M,
)
MONEY = {
    "note": r"НМЦ(?:Д|\s+договора)?",
    "nmc": r"(?:итого|результат расч[её]та|НМЦ)(?:\s+НМЦ)?",
    "contract": r"(?:общая\s+)?(?:цена|стоимость|сумма) договора",
    "kp": r"(?:всего к оплате|итого к оплате|всего|итого)",
}


def org_key(name):
    return re.sub(
        r"\W+",
        "",
        re.sub(
            r"^(?:общество с ограниченной ответственностью|акционерное общество|[ПЗО]?АО|ООО|ИП)\b",
            "",
            name,
            flags=re.I,
        )
        .casefold()
        .replace("ё", "е"),
    )


def source(f):
    return f.source_text or f.text


def page(raw, offset):
    return next((int(m[1]) for m in reversed(list(PAGE.finditer(raw, 0, offset + 1)))), 1)


INVOICE = re.compile(r"\bсч[её]т\s+(?:на оплату\s+)?№\s*[\w/-]+", re.I)


def cuts(raw):
    # Колонтитул ЕГРЮЛ повторяется на каждой странице одной выписки.
    registry = re.compile(
        r"выписка\s+из\s+(?:егрюл|единого государственного реестра юридических лиц)", re.I
    )
    if (
        registry.search(pkg.clean_text(raw)[:250])
        and not any(not registry.match(h[1]) for h in HEAD.finditer(raw))
        and len(set(re.findall(r"ОГРН\s*[:№]?\s*(\d{13})", raw, re.I))) <= 1
    ):
        return [0]
    marks = [0]
    previous = None
    # Банковские реквизиты продавца часто стоят перед заголовком счёта.
    pages = list(PAGE.finditer(raw))
    hits = {m.start(): m[0] for m in HEAD.finditer(raw)}
    for m in INVOICE.finditer(raw):
        page_start = next((p.start() for p in reversed(pages) if p.start() <= m.start()), 0)
        prefix = raw[page_start : m.start()]
        if not re.search(r"банк|ИНН|платежного поручения", prefix, re.I) or re.search(
            r"приложения\s*:", prefix, re.I
        ):
            continue
        if not re.search(
            r"сч[её]т\s+(?:на оплату\s+)?№",
            raw[raw.rfind("\n", 0, m.start()) + 1 : m.start()],
            re.I,
        ) and re.search(r"от\s*\d", raw[m.end() : m.end() + 28], re.I):
            hits.setdefault(m.start(), m[0])
    for offset, title in sorted(hits.items()):
        header = norm_ws(title).casefold()
        prefix = pkg.clean_text(raw[marks[-1] : offset])
        if "продолжение" in header or not prefix and previous:
            continue
        if previous is not None or (prefix and (detect_role(prefix) or len(prefix) > 900)):
            if previous == header and not re.search(r"итого|всего к оплате|подпись", prefix, re.I):
                end = raw.find("\n---", offset + len(title))
                old = set(INN_RE.findall(prefix))
                new = set(INN_RE.findall(raw[offset + len(title) : end if end >= 0 else None]))
                if not old or not new or old == new:
                    continue
            start = next((m.start() for m in reversed(pages) if m.start() <= offset), 0)
            preamble = raw[start:offset]
            if start > marks[-1] and (
                not pkg.clean_text(preamble)
                or re.match("Приложение №", pkg.clean_text(preamble), re.I)
                or (
                    INVOICE.search(title)
                    and re.search(r"банк|ИНН|платежного поручения", preamble, re.I)
                    and not INVOICE.search(preamble)
                )
            ):
                offset = start
            if offset > marks[-1]:
                marks.append(offset)
        previous = header
    for m in pages[1:]:
        if re.match(r"\s*(?:Завершение публикации|Выписка из ЕГРЮЛ)", raw[m.end() :], re.I):
            marks.append(m.start())
    # Новый блок реквизитов продавца после завершённого счёта без повторения заголовка.
    for m in re.finditer(r"(?im)^(?:поставщик|продавец|исполнитель)\s*:.*", raw):
        before = raw[max(k for k in marks if k <= m.start()) : m.start()]
        if re.search(r"итого|всего к оплате", before, re.I) and set(INN_RE.findall(m[0])) - set(
            INN_RE.findall(before)
        ):
            marks.append(m.start())
    return sorted(set(marks))


def describe(f, start, end, edit):
    raw = source(f)
    body = pkg.clean_text(raw[start:end])
    h = HEAD.search(body)
    title = h[0].strip("# ") if h else ""
    role = detect_role(body)
    if h:
        role = next(
            (
                v
                for k, v in [
                    (r"сч[её]т", "invoice"),
                    ("КП", "kp"),
                    ("проект", "draft"),
                    ("договорное", "letter"),
                    ("запрос", "request"),
                ]
                if re.match(k, title, re.I)
            ),
            detect_role(title) or role,
        )
    if (
        not h
        and not role
        and INVOICE.search(body[:1600])
        and not re.search(r"приложения\s*:", body[:1600], re.I)
    ):
        role = "invoice"
        title = INVOICE.search(body[:1600])[0]
    if re.match("Завершение публикации", body, re.I):
        role = "other"
    auto = role or (f.role_detected if not start else None)
    label = edit.get("role") or auto or "other"
    kind = ALIASES.get(label, label)
    seller = (
        re.split(r"\b(?:покупатель|заказчик|грузополучатель)\s*:", body, flags=re.I)[0]
        if kind == "kp"
        else body
    )
    seller = re.sub(
        r"(?i)\bИНН\s*[_:№]?\s*((?:\d[ \t]*){10}(?:\d[ \t]*\d)?)(?!\d)",
        lambda m: "ИНН " + "".join(m[1].split()) + " ",
        seller,
    )
    ids = list(dict.fromkeys(INN_RE.findall(seller)))
    entities = []
    for match in INN_RE.finditer(seller):
        prefix = seller[max(0, match.start() - 240) : match.start()]
        names = list(ORG.finditer(prefix))
        name = names[-1][0].strip() if names else ""
        context = seller[max(0, match.start() - 320) : match.end() + 260]
        selected = (
            kind in ("note", "competition", "contract")
            and bool(CHOICE.search(context))
            and not re.search(r"не выбран|не определ|отменен", context, re.I)
            and len(set(INN_RE.findall(context))) == 1
        )
        entities.append(dict(inn=match[1], name=name, selected=selected, quote=context))
    inn = edit.get("inn") or (ids[0] if len(ids) == 1 else "")
    if inn and inn not in ids:
        raise ValueError("ИНН отсутствует в данном фрагменте")

    def field(pattern):
        m = re.search(pattern, body[:1200], re.I)
        return m[1] if m else ""

    amounts = []
    if kind in MONEY:
        for m in re.finditer(
            r"\b"
            + MONEY[kind]
            + r"(?:\s+составляет)?[\s:|=–-]+(\d(?:[\d \u00a0]*\d)?(?:[,.]\d{1,2})?)\s*(?:руб|₽|р\.)",
            body,
            re.I,
        ):
            quote = body[m.start() : m.end() + 65].split("\n")[0]
            vat = re.search(
                r"с уч[её]том НДС|включая НДС|в т\.?\s*ч\.? НДС|с НДС|НДС не облагается|без НДС",
                quote,
                re.I,
            )
            amounts.append(
                dict(
                    kind=kind,
                    value=str(Decimal(re.sub(r"\s", "", m[1]).replace(",", "."))),
                    vat=vat[0] if vat else "",
                    quote=quote,
                )
            )
    if kind == "competition" and re.search(r"НМЦ\s*\(опред", body, re.I):
        for m in re.finditer(r"(?im)^итого\s*:\s*((?:\d[\d ]*[,.]\d{2}\s*)+)", body):
            values = re.findall(r"\d[\d ]*[,.]\d{2}", m[1])
            if len(values) >= 2 and re.search(r"\|\s*Общая стоимость[^|]*\|\s*% изм", body, re.I):
                amounts.append(
                    dict(
                        kind="nmc",
                        value=str(Decimal(values[-1].replace(" ", "").replace(",", "."))),
                        vat="с НДС"
                        if re.search(r"Общая стоимость[^|]*[сc] НДС", body, re.I)
                        else "",
                        quote=m[0],
                    )
                )
    if kind == "contract":
        for m in re.finditer(
            r"(?:общая )?сумма договора составляет\s+([\d ]+)\s*\([^)]{1,250}\)\s*руб\w*\s+(\d{1,2}) коп\w*[^.\n]*",
            body,
            re.I,
        ):
            amounts.append(
                dict(
                    kind=kind,
                    value=str(Decimal(m[1].replace(" ", "")) + Decimal(m[2]) / 100),
                    vat="с учетом НДС" if re.search("с учетом НДС", m[0], re.I) else "",
                    quote=m[0],
                )
            )
    if kind == "kp":
        for m in re.finditer(
            r"(?:итого с НДС|всего к оплате|стоимость заказа|на сумму)\s*:?\s*(\d[\d ]*[,.]\d{2})",
            body,
            re.I,
        ):
            if any(
                Decimal(a["value"]) == Decimal(m[1].replace(" ", "").replace(",", "."))
                for a in amounts
            ):
                continue
            amounts.append(
                dict(
                    kind=kind,
                    value=str(Decimal(m[1].replace(" ", "").replace(",", "."))),
                    vat="с НДС" if "ндс" in m[0].lower() else "",
                    quote=m[0],
                )
            )
    first = page(raw, start + max(0, raw[start:end].find(body[:20])))
    last = page(raw, max(start, end - 1))
    weak = any(
        not (match := re.match(r"стр[.] (\d+):", warning)) or first <= int(match[1]) <= last
        for warning in f.warnings
    )
    return dict(
        id=f"{f.id}:{start}",
        file=f.id,
        start=start,
        end=end,
        page=first,
        last=last,
        auto=auto,
        role=label,
        confirmed=edit.get("role"),
        kind=kind,
        inn=inn,
        inns=ids,
        entities=entities,
        amounts=amounts,
        number=INVOICE.search(title)[0].split("№")[-1].strip()
        if INVOICE.search(title)
        else field(r"№\s*([\w/-]+)"),
        date=field(r"\b(\d\d\.\d\d\.\d{4})"),
        evidence=title or body[:180],
        status=f.parse_status,
        ocr=f.scanned,
        weak_ocr=f.scanned and weak,
        reviewed=bool(edit.get("reviewed")),
    )


def logical(files, docs, winner=""):
    by_id = {f.id: f for f in files}
    out = []
    for d in docs:
        f = by_id[d["file"]]
        raw = source(f)[d["start"] : d["end"]]
        body = pkg.clean_text(raw)
        chunks = []
        current = d["page"]
        for i, part in enumerate(PAGE.split(raw)):
            if i % 2:
                current = int(part)
            elif part.strip():
                chunks.append(pkg.ChunkRef(f.id, i, pkg.clean_text(part), current))
        fd = replace(
            f,
            text=body,
            source_text=raw,
            chunks=chunks,
            tables=md_tables(body),
            role=d["kind"],
            role_detected=d["auto"],
            role_unresolved=not (d["auto"] or d["confirmed"]),
            is_winner=bool(winner and d["inns"] == [winner] and d["kind"] == "kp"),
            logical_id=d["id"],
            supplier_inn=d["inn"] if len(d["inns"]) == 1 else "",
        )
        fd.extracted = extract_file(fd)
        out.append(fd)
    return out


def prepare(files, version, edits=None, basis=BASIS, winner="", links=None, fixes=None, sets=None):
    docs = []
    for f in files:
        raw = source(f)
        custom = [e for e in edits or [] if e["file"] == f.id]
        starts = [e["start"] for e in custom] or cuts(raw)
        ends = starts[1:] + [len(raw)]
        if starts[0] != 0 or sorted(set(starts)) != starts or starts[-1] >= max(len(raw), 1):
            raise ValueError("Некорректные границы документа")
        for i, start in enumerate(starts):
            docs.append(describe(f, start, ends[i], custom[i] if custom else {}))
    suppliers = {}
    chosen = set()
    for d in docs:
        for entity in d["entities"]:
            key = entity["inn"]
            if (entity["name"] and key not in chosen) or key not in suppliers:
                suppliers[key] = entity["name"]
            if entity["selected"]:
                chosen.add(key)
    # Явное наименование без ИНН связываем лишь с одним документированным ИНН.
    by_name = {}
    for d in docs:
        for entity in d["entities"]:
            if key := org_key(entity["name"]):
                by_name.setdefault(key, set()).add(entity["inn"])
    for d in docs:
        if d["kind"] not in ("note", "competition", "contract"):
            continue
        physical = next(f for f in files if f.id == d["file"])
        body = pkg.clean_text(source(physical)[d["start"] : d["end"]])
        for match in re.finditer(
            r"(?im)(?<!не )\b(?:выбранный поставщик|победитель|заключить договор с)\s*[:–-]?\s*",
            body,
        ):
            name = ORG.match(body, match.end())
            if not name or re.search(
                r"предлагается|отменен|не выбран",
                body[max(0, match.start() - 35) : match.start()],
                re.I,
            ):
                continue
            ids = by_name.get(org_key(name[0]), set())
            if len(ids) == 1:
                chosen.update(ids)
                d["selection_quote"] = body[match.start() : name.end()]
    if winner and winner not in suppliers:
        raise ValueError("Выберите поставщика из документов")
    selected = winner or (next(iter(chosen)) if len(chosen) == 1 else "")
    logical_files = logical(files, docs, selected)
    note_files = [
        f
        for f in logical_files
        if f.role == "note"
        and re.search(r"(?:пояснительная|сопроводительная)\s+записка", f.text, re.I)
    ]
    notes = "\n".join(f.text for f in note_files)
    evidence = "\n".join(f.text for f in files)
    grounds = {re.sub(r"\s", "", s) for s in re.findall(r"6\.6\.\d+\s*\(\s*\d+\s*\)", evidence)}
    sole = bool(re.search(r"единственн\w+\s+поставщик", notes, re.I))
    errors = []
    profile = PROFILES.get(basis)
    if (
        not profile
        or grounds - {basis}
        or re.search(
            r"(?:способ закупки|закупка проводится)\s*[:–-]?\s*(?:конкурс|аукцион|конкурентн|запрос)",
            evidence,
            re.I,
        )
    ):
        errors.append("Для этого основания или способа профиль проверки пока не реализован.")
    if re.search(r"не\s+(?:является\s+)?(?:у\s+)?единственн\w+\s+поставщик", notes, re.I):
        sole = False
    if basis not in re.sub(r"\s", "", notes) or not sole:
        errors.append("Догрузите записку с основанием и способом закупки.")
    if profile:
        note_ids = {f.logical_id for f in note_files}
        prices = [
            a
            for d in docs
            if d["id"] in note_ids
            for a in d["amounts"]
            if a["kind"] == profile["amount"]
        ]
        if len(note_files) != 1:
            errors.append(
                "Для проверки нужна одна пояснительная записка. Проверьте её наличие и роль."
            )
        if any(
            Decimal(m[1].replace(" ", "").replace(",", ".")) >= Decimal(profile["limit"])
            for m in re.finditer(
                r"НМЦ(?:Д|\s+договора)?\s*[:=]?\s*(\d[\d ]*(?:[,.]\d{1,2})?)\s*(?:руб|₽)",
                norm_ws(evidence),
                re.I,
            )
        ):
            errors.append("В документах обнаружена НМЦ за пределами профиля.")
        if len({Decimal(a["value"]) for a in prices}) != 1 or any(
            profile["vat"] == "gross" and (not a["vat"] or a["vat"].lower() == "без ндс")
            for a in prices
        ):
            errors.append("Нужна однозначная НМЦ договора с указанием учёта НДС в записке.")
        elif not 0 < Decimal(prices[0]["value"]) < Decimal(profile["limit"]):
            errors.append("Профиль действует только для положительной суммы менее 500 000 руб.")
    if selected not in chosen or len(chosen) != (profile or PROFILES[BASIS])["suppliers"]:
        errors.append("Нужны непротиворечивые сведения о выборе одного поставщика с ИНН.")
    if any(
        d["weak_ocr"]
        and not d["reviewed"]
        and (
            d["kind"] == "note"
            or d.get("selection_quote")
            or any(e["selected"] for e in d["entities"])
        )
        for d in docs
    ):
        errors.append(
            "Не удалось надёжно прочитать основание, сумму или поставщика. Нужен более чёткий документ."
        )
    offers = [d for d in docs if d["kind"] == "kp"]
    amounts = {key: [] for key in ("note", "contract", "nmc", "kp")}
    for d in docs:
        for a in d["amounts"]:
            if a["kind"] != "kp" or (selected and [selected] == d["inns"]):
                amounts[a["kind"]].append({**a, "document": d["id"]})
    return dict(
        amounts=amounts,
        matrix=positions.matrix(logical_files, links, fixes, sets),
        version=version,
        docs=docs,
        basis=basis,
        grounds=sorted(grounds),
        sole=sole,
        selected=selected,
        suppliers=suppliers,
        errors=errors,
        roles=LABELS,
        offers=len(offers),
        vendors=len({d["inn"] for d in offers if d["inn"]}),
    )


def refresh(files, version, old):
    # После дозагрузки договора базовым может стать другой документ.
    previous = old.get("matrix", {})
    edits = [{**d, "role": d["confirmed"]} for d in old.get("docs", [])]
    args = (files, version, edits, old.get("basis", BASIS))
    try:
        return prepare(
            *args,
            links=previous.get("links"),
            sets=previous.get("sets"),
            fixes=previous.get("fixes"),
        )
    except ValueError:
        if not (previous.get("links") or previous.get("sets")):
            raise
        draft = prepare(*args, fixes=previous.get("fixes"))
        draft["errors"].append(
            "Базовый документ изменился. Проверьте связи заново и сохраните пакет."
        )
        return draft
