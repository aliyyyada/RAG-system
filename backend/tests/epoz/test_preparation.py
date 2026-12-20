import pytest

from epoz.checks.pkg import FileData
from epoz.checks.preparation import org_key, prepare


def file(text, i=1):
    return FileData(i, "abc.pdf", "other", None, False, None, "done", None, 0, 1, text=text)


NOTE = "Пояснительная записка\nЗакупка у единственного поставщика по основанию 6.6.2(39)\nНМЦ договора: 499 999,99 руб. с учетом НДС\nВыбранный поставщик ООО «Альфа», ИНН 123456789012"
KP = "Коммерческое предложение №1\nООО «Альфа», ИНН 123456789012\nИтого 100 руб.\n"


def test_scope():
    p = prepare([file(NOTE)], 1)
    assert not p["errors"] and p["selected"] == "123456789012"
    assert org_key("ООО «Альфа»") == org_key('АО "АЛЬФА"')


@pytest.mark.parametrize(
    "old,new",
    [
        ("39", "40"),
        ("499 999,99", "500000"),
        ("499 999,99", "510000"),
        ("499 999,99", ""),
        ("с учетом НДС", "без НДС"),
        ("единственного поставщика", "аукцион"),
    ],
)
def test_reject(old, new):
    assert prepare([file(NOTE.replace(old, new))], 1)["errors"]


@pytest.mark.parametrize("sep", ["", "\n--- стр. 2 ---\n"])
def test_split(sep):
    offers = [KP.replace("123456789012", str(1000000000 + i)) for i in range(3)]
    p = prepare([file(sep.join(offers))], 1)
    assert p["offers"] == p["vendors"] == 3
    assert prepare([file(o, i) for i, o in enumerate(offers)], 1)["offers"] == 3
    assert prepare([file(KP + "--- стр. 2 ---\nПродолжение\n")], 1)["offers"] == 1
    assert not p["selected"]


def test_manual():
    f = file(KP + KP)
    p = prepare([f], 2, [dict(file=1, start=0, role="letter")])
    assert len(p["docs"]) == 1 and p["docs"][0]["auto"] == "kp" and not p["offers"]
    with pytest.raises(ValueError):
        prepare([f], 2, [dict(file=1, start=1)])


def table(rows):
    return "| Код ЕНС | Наименование | Кол-во | Ед. изм. | Цена |\n" + "\n".join(
        "| " + r + " |" for r in rows
    )


def pair(a, b, **kw):
    contract = file("Договор поставки\n" + table(a))
    offer = file(KP + table(b), 2)
    return prepare([contract, offer], 1, **kw)["matrix"]


A = "001 | Ключ | 1 | штука | 10"
B = "002 | Винт | 2 | шт | 5,00"


def test_matrix():
    m = pair([A, B], [B, A.replace("штука", "шт.")])
    assert len(m["comparisons"]) == 2 and all(
        not x["issue"] and not x["diff"] for x in m["comparisons"]
    )
    assert m["comparisons"][0]["base"] == m["base"][1]
    m = pair([A, B], ["001 | Ключ | 3 | кг | 11", "003 | Вал | 1 | шт | 5"])
    assert set(m["comparisons"][0]["diff"]) == {"qty", "unit", "price"}
    assert sum(bool(x["issue"]) for x in m["comparisons"]) == 2


def test_duplicate():
    m = pair([A], [A, A])
    assert all(x["issue"] for x in m["comparisons"])
    left, right = [r["item"] for r in m["comparisons"] if r["item"]]
    with pytest.raises(ValueError):
        pair([A], [A, A], links={left: m["base"][0], right: m["base"][0]})
    assert pair([A], [A, A], links={left: m["base"][0]})["comparisons"][0]["manual"]


def test_ocr():
    f = file("Договор поставки\n" + table([A]))
    f.ocr_pages = 1
    assert prepare([f], 1)["errors"]
    row = prepare([f], 1)["matrix"]["base"][0]
    fixed = prepare([f], 1, fixes={row: {"qty": "3"}})["matrix"]["items"][row]
    assert fixed["original"] == {"qty": "1"} and fixed["values"]["qty"] == "3"
    with pytest.raises(ValueError):
        prepare([f], 1, fixes={row: {"price": "1"}})


def test_registry():
    from types import SimpleNamespace

    from epoz.checks.registry import compare_registry
    from epoz.checks.rules import Ctx, Res

    note = file(NOTE + ", КПП 123456789")
    note.role = "note"
    ctx = Ctx(
        None, None, SimpleNamespace(params={"draft": {"selected": "123456789012"}}), [note], None
    )
    res = Res()
    compare_registry(ctx, res, note)
    assert res.items[0]["status"] == "not_required"
    reg = file("Выписка из ЕГРЮЛ\nООО «Альфа», ИНН 123456789012 КПП 123456788", 2)
    reg.role = "registry"
    ctx.files.append(reg)
    compare_registry(ctx, res, note)
    assert any("КПП" in i["label"] and i["status"] == "fail" for i in res.items)
