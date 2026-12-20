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
