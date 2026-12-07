from types import SimpleNamespace

import pytest

from epoz.checks.customer_rules import (
    _arithmetic,
    _competition_result,
    _ens_card,
    _ledger_prices,
    _registry,
    _winner_comparison,
    _winner_positions,
)
from epoz.checks.pkg import FileData
from epoz.checks.rules import Res
from epoz.checks.textutil import md_tables


def document(id: int, text: str, role: str = "other") -> FileData:
    return FileData(
        id=id,
        name=f"{id}.docx",
        role=role,
        role_detected=None,
        is_winner=False,
        document_id=None,
        parse_status="done",
        parse_error=None,
        ocr_pages=0,
        pages=1,
        text=text,
        tables=md_tables(text),
    )


@pytest.mark.parametrize("with_source", [True, False])
def test_supplier_registry_uses_only_supplied_document(with_source: bool) -> None:
    note = document(
        1,
        'Заключение договора на поставку с ООО "Тест", ИНН 1234567890, КПП 123456789, ОГРН 1234567890123, адрес места нахождения: г. Тест.',
    )
    source = document(
        2,
        'Выписка из ЕГРЮЛ\nООО "Тест"\nИНН: 1234567890\nКПП: 987654321\nОГРН: 1234567890123\nАдрес места нахождения: г. Тест.',
    )
    res = Res()
    _registry(SimpleNamespace(files=[note, source] if with_source else [note]), res, note)
    assert res.finish("").status == ("fail" if with_source else "not_required")
    if with_source:
        assert {q["file_id"] for q in res.quotes} == {1, 2}
        assert next(item for item in res.items if item["label"] == "КПП")["status"] == "fail"


@pytest.mark.parametrize(("code", "expected"), [("25.73", "ok"), ("25.74", "fail")])
def test_okved_matches_ens_code_and_not_another_purchase_row(code: str, expected: str) -> None:
    contract = document(
        1,
        "| Код ЕНС | Наименование ЕНС | Ед. изм. |\n|---|---|---|\n| 1234 | Ключ | шт |",
        "contract",
    )
    ledger = document(
        2,
        f"| Код ЕНС | Товар |\n|---|---|\n| 1234 | Ключ ОКВЭД2 {code} |\n| 5678 | Другой ОКВЭД2 99.99 |",
        "competition",
    )
    card = document(
        3,
        "Карточка ЕНС\nКод ЕНС: 1234\nНаименование: Ключ\nБазовая единица измерения: штука\nОКВЭД2: 25.73",
    )
    res = Res()
    _ens_card(
        SimpleNamespace(files=[contract, ledger, card], role=lambda _: [ledger]),
        res,
        contract,
        contract.tables[0][1],
        "1234",
        "Ключ",
    )
    assert next(item for item in res.items if "ОКВЭД2" in item["label"])["status"] == expected
    assert next(item for item in res.items if "2.4.3" in item["label"])["status"] == "ok"
    assert {q["file_id"] for q in res.quotes} == {1, 2, 3}


def test_ledger_arithmetic_checks_explicit_total() -> None:
    file = document(
        1,
        "| № | Кол-во | НМЦ (руб.) | Общая стоимость |\n|---|---|---|---|\n| 1 | 2 | 5 | 10 |\n| 2 | 1 | 3 | 3 |\n| Итого | | | 13 |",
    )
    res = Res()
    _arithmetic(res, file)
    assert (
        next(item for item in res.items if item["label"] == "Сумма строк конкурентного листа")[
            "status"
        ]
        == "ok"
    )


def test_winner_items_compare_quantities_without_equating_unit_prices_across_scales() -> None:
    header = "| Наименование | Ед. изм. | Количество | Цена за ед. |\n|---|---|---|---|\n"
    offer = document(1, header + "| Пудра | г | 1500 | 1 |", "kp")
    contract = document(2, header + "| Пудра | кг | 1,5 | 1000 |", "contract")
    res = Res()
    _winner_positions(res, offer, offer.text, contract)
    assert [(i["label"], i["status"]) for i in res.items] == [
        ("Количество связанной позиции", "ok")
    ]


def test_competition_price_compares_only_the_selected_supplier_column() -> None:
    ledger = document(
        1,
        "| Наименование | Ед. изм. | Кол-во | ООО «Первый» | ООО «Второй» |\n"
        "|---|---|---|---|---|\n| Ключ | шт | 10 | 123 | 95 |",
        "competition",
    )
    offer = document(
        2,
        "| Наименование | Ед. изм. | Количество | Цена за ед. |\n"
        "|---|---|---|---|\n| Ключ | шт | 10 | 95 |",
        "kp",
    )
    res = Res()
    _ledger_prices(res, ledger, "Второй", offer)
    assert [(item["label"], item["status"]) for item in res.items] == [
        ("Цена поставщика за единицу", "ok"),
        ("Объём позиции КП и листа", "ok"),
    ]
    assert {q["file_id"] for q in res.quotes} == {1, 2}


def test_sole_supplier_still_requires_declared_competition_document() -> None:
    note = document(1, "Пояснительная записка\nПриложения: конкурентный лист.", "note")
    ctx = SimpleNamespace(
        files=[note], run=SimpleNamespace(params={"procurement_type": "sole_supplier"})
    )
    res = Res()

    _competition_result(ctx, res, note, None)

    assert res.finish("").status == "fail"
    assert res.values["available_files"][0]["file_id"] == note.id


def test_winner_name_conflict_requests_clarification() -> None:
    note = document(1, 'Заключение договора на поставку с ООО "Тест", ИНН 1234567890.', "note")
    contract = document(2, 'Договор поставки\nООО "Тест"', "contract")
    ctx = SimpleNamespace(run=SimpleNamespace(params={"winner_name": "ООО Другая компания"}))
    res = Res()

    _winner_comparison(ctx, res, contract, note)

    assert res.finish("").status == "clarify"
    assert res.items[0]["label"] == "Победитель"
    assert res.quotes[0]["file_id"] == note.id
