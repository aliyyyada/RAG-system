"""Пункт 1.1, шаг 2 — реквизиты поставщика в записке и приложенной выписке."""

import re

from epoz.checks.textutil import norm_ws

FIELDS = {"ИНН": r"\d{10}(?:\d{2})?", "КПП": r"\d{9}", "ОГРН": r"\d{13}"}


def details(f, inn):
    text = re.sub(r"[ \t]+", " ", f.text.replace("|", " "))
    full = text
    if f.role == "note" and inn and inn in text:
        text = text[max(0, text.index(inn) - 12) :]
    text = re.split(
        r"как с единственным поставщиком|обоснование закупки"
        if f.role == "note"
        else r"сведения (?:о лице,? имеющем право|об учредителях|об участниках|о держателе реестра)",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    values = {}
    for key, pattern in FIELDS.items():
        explicit = re.findall(
            rf"\b{key} юридического лица\s*[:№]?\s*({pattern})\b",
            full if f.role == "registry" else text,
            re.I,
        )
        found = set(explicit or re.findall(rf"\b{key}\s*[:№]?\s*({pattern})\b", text, re.I))
        if len(found) == 1:
            values[key] = found.pop()
    address = re.search(
        r"(?:адрес юридического лица|юридический адрес|адрес места нахождения)"
        r"\s*:?\s*(\d{6}\b[^;\n]*?(?:\n[ \t]*(?!\d+ |---)[А-ЯЁа-яё][^;\n]*)*?)"
        r"(?=[;\n]|$|,?\s+(?:ИНН|КПП|ОГРН|ГРН)\b)",
        text,
        re.I,
    )
    if address:
        values["Адрес"] = norm_ws(address[1]).rstrip(",. ")
    return values


def compare_registry(ctx, res, note):
    from epoz.checks.customer_rules import REGISTRY, _registry_address_key

    sources = ctx.role("registry")
    if not sources:
        res.add("Реквизиты поставщика", "not_required", "Выписка ЕГРЮЛ не приложена.")
        return
    inn = ctx.run.params["draft"]["selected"]
    actual = details(note, inn)
    matches = []
    for source in sources:
        if not source.ok or not re.search(REGISTRY, norm_ws(source.text), re.I):
            continue
        ref = details(source, inn)
        same_ogrn = actual.get("ОГРН") and actual["ОГРН"] == ref.get("ОГРН")
        if ref.get("ИНН") == inn or same_ogrn:
            matches.append((source, ref))
    if not matches:
        res.add(
            "Выписка ЕГРЮЛ",
            "insufficient",
            "Не найдена читаемая выписка выбранного поставщика с ИНН " + inn + ".",
        )
        return
    missing, equal = [], []
    for field in [*FIELDS, "Адрес"]:
        a = actual.get(field)
        refs = {r[field]: f for f, r in matches if r.get(field)}
        if not a or not refs:
            where = (
                "в записке и выписке"
                if not a and not refs
                else "в записке"
                if not a
                else "в выписке"
            )
            missing.append(f"{field} ({where})")
            continue
        normalize = _registry_address_key if field == "Адрес" else str
        if len({normalize(b) for b in refs}) != 1:
            res.add(
                "ЕГРЮЛ · " + field,
                "insufficient",
                "В выписках разные значения — " + ", ".join(refs),
            )
            continue
        b, source = next(iter(refs.items()))
        res.quotes.extend([source.quote(b), note.quote(a)])
        if normalize(a) and normalize(a) == normalize(b):
            equal.append(field)
            continue
        uncertain = field == "Адрес" or note.scanned or source.scanned
        res.add(
            "ЕГРЮЛ · " + field,
            "insufficient" if uncertain else "fail",
            f"В записке — {a}. В выписке «{source.name}» — {b}.",
            source.quote(b),
        )
    if equal:
        res.add("ЕГРЮЛ", "ok", "С запиской совпадают " + ", ".join(equal) + ".")
    if missing:
        res.add("ЕГРЮЛ", "insufficient", "Не удалось извлечь " + ", ".join(missing) + ".")
