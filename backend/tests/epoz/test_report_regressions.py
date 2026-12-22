from types import SimpleNamespace

import pytest

from epoz.checks import positions, preparation, registry, service
from epoz.checks.rules import Ctx, Res
from tests.epoz.test_preparation import NOTE, file


def test_repeated_registry_headers_and_other_suppliers():
    text = "Выписка из ЕГРЮЛ\nИНН 123456789012 КПП 123456789 ОГРН 1234567890123"
    address = "630015, Новосибирск, ул. Мира, дом 1, офис 5"
    text += "\n--- стр. 2 ---\nВыписка из ЕГРЮЛ\nАдрес юридического лица: " + address
    assert preparation.cuts(text) == [0]
    note = file(
        NOTE
        + ", КПП 123456789 ОГРН 1234567890123 адрес места нахождения: "
        + address
        + ", как с единственным поставщиком"
    )
    note.role = "note"
    docs = [note]
    for i, body in enumerate(
        ["Выписка из ЕГРЮЛ", text, text.replace("123456789012", "456789012345")], 2
    ):
        doc = file(body, i)
        doc.role = "registry"
        docs.append(doc)
    ctx = Ctx(
        None, None, SimpleNamespace(params={"draft": {"selected": "123456789012"}}), docs, None
    )
    res = Res()
    registry.compare_registry(ctx, res, note)
    assert len(res.items) == 1 and res.items[0]["status"] == "ok"
    assert "Адрес" in res.items[0]["note"]


def test_empty_catalog_codes_not_duplicates():
    contract = file(
        "Договор поставки\n| № | Код ЕНС | Наименование ЕНС каждой единицы продукции | Наименование продукции |\n| 1 | отсутствует | отсутствует | Тонер C-123 |\n| 2 | отсутствует | отсутствует | Тонер C-124 |"
    )
    ledger = file(
        "Конкурентный лист\n| № | Наименование по номенклатурному справочнику | Наименование каждой единицы товара | Код ЕНС |\n| 1 | Тонер | Тонер C-124 | отсутствует |\n| 2 | Тонер | Тонер C-123 | отсутствует |",
        2,
    )
    m = preparation.prepare([contract, ledger], 1)["matrix"]
    assert len(m["comparisons"]) == 2 and all(not r["issue"] for r in m["comparisons"])
    assert m["comparisons"][0]["base"] == m["base"][1]


@pytest.mark.parametrize(
    ("unit", "total", "ok"),
    [
        ("wt", "1905.20", True),
        ("tut", "1905.20", True),
        ("wt", "1904.20", False),
        ("кг", "1905.20", False),
    ],
)
def test_scanned_units_and_article(unit, total, ok):
    a = file(
        "Договор поставки\n| Код ЕНС | Наименование | Кол-во | Ед. изм. | Цена |\n| 001 | Ключ 7811-0043 | 2 | шт | 952,60 |"
    )
    b = file(f"Счет №22\n1 Кпюч 781 1-0043 2 {unit} 952.60 {total}", 2)
    b.ocr_pages = 1
    draft = preparation.prepare([a, b], 1)
    (line,) = draft["matrix"]["comparisons"]
    assert line["base"] and ("unit" not in line["diff"]) == ok
    ctx = SimpleNamespace(run=SimpleNamespace(params={"draft": draft}))
    for code in ("6.6", "6.7"):
        res = Res()
        positions.contribute(ctx, res, code)
        assert res.status == "ok"
        assert "invoice" not in res.items[0]["label"] and ":0:" not in res.items[0]["label"]


def test_dimensions_override_matching_article():
    assert not positions.equivalent(
        dict(name="Ключ 24х27", article="A"), dict(name="Ключ 32х36", article="A")
    )


def test_method_requires_explicit_instruction():
    ledger = file("НМЦ за единицу = минимум", 1)
    ledger.role = "competition"
    matrix = {
        "items": {
            "r": {
                "role": "competition",
                "ocr": False,
                "values": {"price": "10"},
                "offer_prices": ["10", "12"],
                "source": {},
            }
        }
    }
    draft = {"docs": [{"kind": "kp"}] * 2}
    for text, expected in [
        (ledger.text, "ok"),
        ("НМЦ по формуле ЕПОЗ", "insufficient"),
        ("Метод расчёта: среднее арифметическое", "fail"),
    ]:
        ledger.text = text
        res = Res()
        positions.check_method(res, matrix, [ledger], draft)
        assert res.items[0]["status"] == expected


def test_old_labels_and_statuses():
    result = {
        "status": "clarify",
        "items": [{"label": "Позиция 146:0:1:2 · invoice", "status": "manual", "note": "Проверка"}],
        "summary": "Старый результат",
    }
    service.present_result(result, {"roles": preparation.LABELS, "matrix": {"items": {}}})
    assert result["status"] == result["items"][0]["status"] == "insufficient"
    assert result["items"][0]["label"] == "Счёт"
