"""Сверка реквизитов в пределах выбранного пакета."""

import re

from epoz.checks.preparation import ORG, org_key
from epoz.checks.textutil import norm_ws

FIELDS = {
    "ИНН": r"ИНН(?: юридического лица)?\s*[:№]?\s*(\d{10}(?:\d{2})?)\b",
    "КПП": r"КПП(?: юридического лица)?\s*[:№]?\s*(\d{9})\b",
    "ОГРН": r"ОГРН\s*[:№]?\s*(\d{13})\b",
    "Адрес": r"(?:адрес юридического лица|юридический адрес|адрес места нахождения)\s*:?\s*([^;\n]+)",
}


def details(f, inn):
    text = re.sub(r"[ \t]+", " ", f.text.replace("|", " "))
    if f.role == "contract":
        sections = re.split(r"(?im)^(?=(?:поставщик|покупатель|заказчик)\s*:)", text)
        candidates = [s for s in sections if inn in s or re.match("поставщик", s, re.I)]
        if len(candidates) == 1:
            text = candidates[0]
    values = {
        k: {norm_ws(x) for x in re.findall(pattern, text, re.I)} for k, pattern in FIELDS.items()
    }
    names = list(ORG.finditer(text))
    if inn in text and f.role != "registry":
        names = [m for m in names if m.end() <= text.index(inn)][-1:]
    values["Наименование"] = {m[0] for m in names}
    return {k: next(iter(v)) for k, v in values.items() if len(v) == 1}


def compare_registry(ctx, res, note):
    from epoz.checks.customer_rules import REGISTRY, _registry_address_key

    sources = ctx.role("registry")
    if not sources:
        res.add("Реквизиты поставщика", "not_required", "Выписка ЕГРЮЛ не приложена.")
        return
    inn = ctx.run.params["draft"]["selected"]
    for source in sources:
        ref = details(source, inn)
        if not source.ok or not re.search(REGISTRY, source.text, re.I) or not ref.get("ИНН"):
            res.add(
                "Выписка ЕГРЮЛ", "insufficient", "Не удалось прочитать выписку или подтвердить ИНН."
            )
            continue
        if ref["ИНН"] != inn and (
            not ref.get("Наименование")
            or org_key(ref["Наименование"]) != org_key(ctx.run.params["winner_name"])
        ):
            res.add(
                "Выписка ЕГРЮЛ",
                "insufficient",
                "Не подтверждена принадлежность выбранному поставщику.",
            )
            continue
        if not ctx.role("contract"):
            res.add("Договор", "insufficient", "Нет реквизитов договора.")
        for f in [note, *ctx.role("contract")]:
            actual = details(f, inn)
            for field in [*FIELDS, "Наименование"]:
                a, b = actual.get(field), ref.get(field)
                status = "insufficient"
                if a and b:
                    normalize = {"Наименование": org_key, "Адрес": _registry_address_key}.get(
                        field, str
                    )
                    if normalize(a) and normalize(a) == normalize(b):
                        status = "ok"
                    elif not f.scanned and not source.scanned:
                        status = "clarify" if field == "Адрес" else "fail"
                    res.quotes.extend([source.quote(b), f.quote(a)])
                res.add(
                    "ЕГРЮЛ · " + field,
                    status,
                    f"{f.name} ({f.role}) — {a or 'нет данных'}. {source.name} — {b or 'нет данных'}.",
                    source.quote(b) if b else None,
                )
