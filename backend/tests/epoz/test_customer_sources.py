from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from epoz.checks.customer_rules import (
    _arithmetic,
    _check_contract_form,
    _check_payment_appendix,
    _competition_result,
    _ens_card,
    _ledger_prices,
    _registry,
    _winner_comparison,
    _winner_positions,
)
from epoz.checks.pkg import ChunkRef, FileData, clean_text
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


@pytest.mark.parametrize(
    ("classifier", "canonical", "different"),
    [
        ("ОКВЭД2", "25.73", "25.74"),
        ("ОКПД2", "25.73.30.000", "25.73.40.000"),
    ],
)
@pytest.mark.parametrize("match", [True, False])
def test_classifiers_join_position_by_name_without_ens_number(
    classifier: str, canonical: str, different: str, match: bool
) -> None:
    contract = document(
        1,
        "| Наименование ЕНС | Ед. изм. |\n|---|---|\n| Ключ | шт |",
        "contract",
    )
    actual = canonical if match else different
    ledger = document(
        2,
        f"| Товар | {classifier} |\n|---|---|\n| Ключ | {actual} |\n| Другой ключ | 99.99 |",
        "competition",
    )
    card = document(
        3,
        f"Карточка ЕНС\nНаименование: Ключ\nБазовая единица измерения: шт\n{classifier}: {canonical}",
    )
    res = Res()
    _ens_card(
        SimpleNamespace(files=[contract, ledger, card], role=lambda _: [ledger]),
        res,
        contract,
        contract.tables[0][1],
        "Ключ",
    )
    assert next(item for item in res.items if classifier in item["label"])["status"] == (
        "ok" if match else "fail"
    )
    assert next(item for item in res.items if "2.4.3" in item["label"])["status"] == "ok"
    assert all(not item["label"].startswith("2.4.1") for item in res.items)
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


@pytest.mark.parametrize("price", ["11,00", "13,00"])
def test_award_trace_compares_awarded_amount_with_minimum_valid_offer(price: str) -> None:
    from epoz.checks.customer_rules import _award_trace

    note = document(
        1,
        'Заключение договора на поставку с ООО "Первый", ИНН 5401971560.\n'
        '2. Обоснование выбора поставщика: ООО "Первый" предложило минимальную цену.',
        "note",
    )
    conditions = document(
        2,
        "| Позиция | Условие |\n|---|---|\n| Предмет договора | Поставка ключей |\n"
        "| Объём закупаемой продукции | 5 штук |",
    )
    amount = {"11,00": 55, "13,00": 65}[price]
    contract = document(
        3,
        'Договор поставки. ООО "Первый", ИНН 5401971560.\n'
        "| № | Наименование продукции | Ед. изм. | Кол-во |\n|---|---|---|---|\n"
        f"| 1 | Ключ | шт | 5 |\n\n3. Общая стоимость продукции: {amount} руб. 00 коп.",
        "contract",
    )
    competition = document(
        4,
        "Конкурентный лист к заявке № 1\nПредмет договора: Поставка ключей\n\n"
        "| № | Кол-во | Цена с НДС | Цена с НДС | Общая стоимость |\n|---|---|---|---|---|\n"
        '| | | ООО "Первый" ТЗР включено | ООО "Второй" ТЗР включено | |\n'
        f"| 1 | 5 | {price} | 12,20 | {amount},00 |",
        "competition",
    )
    offers = [
        document(
            5,
            f'Счет на оплату №55\nПоставщик ООО "Первый", ИНН 5401971560\nВсего к оплате: {amount},00',
            "kp",
        ),
        document(
            6,
            'Счет на оплату №56\nПоставщик ООО "Второй", ИНН 7816111276\nИтого с НДС: 61,00',
            "kp",
        ),
    ]
    ctx = SimpleNamespace(
        files=[*offers, note, conditions, competition, contract], run=SimpleNamespace(params={})
    )
    res = Res()

    _award_trace(ctx, res, note, conditions, competition, contract)

    assert res.finish("").status == ("ok" if price == "11,00" else "fail")


async def test_winner_name_conflict_requests_clarification() -> None:
    note = document(1, 'Заключение договора на поставку с ООО "Тест", ИНН 1234567890.', "note")
    contract = document(2, 'Договор поставки\nООО "Тест"', "contract")
    ctx = SimpleNamespace(run=SimpleNamespace(params={"winner_name": "ООО Другая компания"}))
    res = Res()

    await _winner_comparison(ctx, res, contract, note)

    assert res.finish("").status == "clarify"
    assert res.items[0]["label"] == "Победитель"
    assert res.quotes[0]["file_id"] == note.id


def test_registry_uses_org_fields_before_director_and_founders() -> None:
    note = document(
        1,
        'Заключение договора на поставку с ООО "Тест", ИНН 1234567890, КПП 123456789, ОГРН 1234567890123, адрес места нахождения: г. Тест.',
        "note",
    )
    source = document(
        2,
        "Выписка из ЕГРЮЛ\n| 1 | ИНН | 1234567890 |\n| 2 | КПП | 123456789 |\n"
        "| 3 | ОГРН | 1234567890123 |\n| 4 | Адрес юридического лица | г. Тест. |\n"
        "Сведения о лице, имеющем право действовать без доверенности\nИНН 999999999999",
        "registry",
    )
    source.name = "Выписка ЕГРЮЛ.pdf"
    res = Res()
    _registry(SimpleNamespace(files=[note, source]), res, note)

    assert {item["label"]: item["status"] for item in res.items} == {
        "ИНН": "ok",
        "КПП": "ok",
        "ОГРН": "ok",
        "Адрес": "ok",
    }


def test_goz_offer_is_compared_to_155_form_with_partial_conclusion() -> None:
    note = document(1, "3. Закупка осуществляется в целях: ГОЗ", "note")
    contract = document(
        2,
        "Договорное письмо\nНастоящее письмо считать договорным, в качестве оферты "
        "со стороны ООО «ЧТЗ-УРАЛТРАК». "
        "Совершение Поставщиком действий по отгрузке продукции считать акцептом оферты.",
        "contract",
    )
    res = Res()

    _check_contract_form(res, "4.2", note, contract)

    assert res.epoz[0]["part"].startswith("Приказ №155к")
    assert any(i["label"] == "Акцепт отгрузкой" and i["status"] == "ok" for i in res.items)
    assert res.finish("").status == "insufficient"


@pytest.mark.parametrize(("unit", "status"), [("календарных", "fail"), ("рабочих", "insufficient")])
async def test_payment_appendix_requires_comparable_days(unit: str, status: str) -> None:
    conditions = document(1, "| Код ОКПД2 | 25.73.30.000 |")
    contract = document(2, f"Оплата в течение 31 {unit} дня с даты приёмки продукции.", "contract")
    lookup = AsyncMock(
        return_value={"code": "25", "days": 30, "name": "Изделия", "term": "Не более 30 дней"}
    )
    res = Res()

    await _check_payment_appendix(SimpleNamespace(app14_limit=lookup), res, conditions, contract)

    lookup.assert_awaited_once_with("25.73.30.000")
    assert res.finish("").status == status
    assert res.epoz[0]["label"] == "25"


def test_705_uses_received_commercial_form() -> None:
    note = document(1, "3. Закупка осуществляется в целях: не ГОЗ", "note")
    contract = document(2, "форма-пр. 2а\nДоговор № 26-11\n1. Предмет договора", "contract")
    res = Res()

    _check_contract_form(res, "4.3", note, contract)

    assert res.epoz[0]["label"] == "Приложение №2"
    assert res.finish("").status == "ok"


@pytest.mark.parametrize(("category", "status"), [("не ГОЗ", "not_required"), ("", "clarify")])
async def test_goz_section_requires_confirmed_goz(category: str, status: str) -> None:
    from epoz.checks.customer_rules import _check_goz_section

    note = document(1, f"3. Закупка осуществляется в целях: {category}", "note")
    res = Res()

    await _check_goz_section(SimpleNamespace(), res, note, None)

    assert res.finish("").status == status
    assert not res.epoz


def test_grouped_invoices_keep_supplier_identity_per_page() -> None:
    from epoz.checks.customer_rules import _offer_records

    first = "Счет на оплату №446 от 20 августа 2026\nПоставщик ИНН 5401971560\nПокупатель ИНН 7452027843"
    second = "Поставщик ИНН 7816111276\nСчет №1877/А от 19.08.2026 Покупатель: ИНН 7452027843"
    third = "Счет на оплату № УИ-4056\nПоставщик ИНН 5834061225\nПокулатель ИНН 7452027843"
    file = document(1, "\n".join((first, second, third)), "kp")
    file.chunks = [ChunkRef(i, i, text, i) for i, text in enumerate((first, second, third), 1)]

    assert [inn for _, inn, _, _ in _offer_records(SimpleNamespace(files=[file]))] == [
        "5401971560",
        "7816111276",
        "5834061225",
    ]


@pytest.mark.parametrize(
    ("scan_row", "quantity"),
    [
        ("1 Деталь 432 1-9876 ГОСТ 2345-67 4 | wt 11.00 44,00", "ok"),
        ("1 Деталь 4321-9876 ГОСТ 2345-67 шт 4 11,00 44,00", "ok"),
        ("1[Дeталь 4321-9876 ГОСТ 2345-67 8 | wt 11.00 44,00", "insufficient"),
    ],
)
def test_offer_article_is_linked_independently_of_ocr_quantity(
    scan_row: str, quantity: str
) -> None:
    from epoz.checks.customer_rules import _compare_offer_items

    spec = document(
        1,
        "| № | Наименование | Ед. изм. | Кол-во | Цена за ед. |\n"
        "|---|---|---|---|---|\n"
        "| 1 | Деталь 4321-9876 ГОСТ 2345-67 | шт | 4 | 11,00 |",
        "contract",
    )
    offer = document(
        2,
        "Счет на оплату №26 от 05.10.2026\nПоставщик ИНН 5401971560\n"
        f"Товары (работы, услуги) Количество Цена Сумма {scan_row} Итого: 44,00",
        "kp",
    )
    offer.ocr_pages = 1
    ctx = SimpleNamespace(files=[offer])
    article, volume = Res(), Res()

    _compare_offer_items(ctx, article, spec, "6.6")
    _compare_offer_items(ctx, volume, spec, "6.8")

    assert article.finish("").status == "ok"
    assert volume.finish("").status == quantity
    assert {q["file_id"] for q in article.quotes} == {1, 2}


def test_grouped_invoices_reconcile_with_tax_inclusive_supplier_columns() -> None:
    from epoz.checks.customer_rules import _compare_ledger

    ledger = document(
        1,
        "| № | Наименование | Кол-во | Посредник (Цена с НДС 22%) | Посредник (Цена с НДС 22%) |\n"
        "|---|---|---|---|---|\n"
        '| | | | ООО ПКФ "Точная Оснастка" | ООО "Первый" |\n'
        "| 1 | Ключ | 5 | 12,20 | 11,00 |",
        "competition",
    )
    a = 'Счет на оплату №12\nПоставщик: ООО ПКФ "Точная OCHACTKA", ИНН 5401971560\nПокупатель: ООО "Первый", ИНН 7452027843\nИтого с НДС: 61,00'
    b = 'Счет на оплату №13\nПоставщик: ООО "Первый", ИНН 7816111276\nПокупатель: ООО "Точная Оснастка", ИНН 7452027843\nВсего к оплате: 55,00'
    offer = document(2, f"{a}\n{b}", "kp")
    offer.chunks = [ChunkRef(i, i, text, i) for i, text in enumerate((a, b), 1)]
    res = Res()

    _compare_ledger(SimpleNamespace(files=[ledger, offer]), res, ledger)

    for label in ("Поставщик в конкурентном листе", "Итог по поставщику"):
        assert [item["status"] for item in res.items if item["label"] == label] == ["ok", "ok"]
    assert {q["page"] for q in res.quotes if q["file_id"] == offer.id} == {1, 2}


@pytest.mark.parametrize("embedded", [True, False])
async def test_declared_request_requires_its_own_text(embedded: bool) -> None:
    from epoz.checks.customer_rules import _find_request, evaluate

    text = (
        "Пояснительная записка\nПриложения:\nЗапрос КП 26/02/175 от 19.08.2026\n"
        "--- стр. 2 ---\nОсновные условия закупки\nОплата: 99 рабочих дней.\n"
    )
    if embedded:
        text += "--- стр. 3 ---\n## Запрос КП №26/02/175 от 19.08.2026\nОплата: 7 рабочих дней."
    note = document(1, clean_text(text), "note")
    note.source_text = text
    ctx = SimpleNamespace(files=[note], role=lambda _: [], run=SimpleNamespace(params={}))
    found = _find_request(ctx, note)
    if embedded:
        assert found and "7 рабочих" in found[0].text and "99 рабочих" not in found[0].text
    else:
        assert found is None

    result = await evaluate(ctx, "6.1")
    attachment_result = await evaluate(ctx, "1.1")

    assert result.status == ("ok" if embedded else "fail")
    assert (
        next(item for item in attachment_result.items if item["label"].startswith("Запрос КП"))[
            "status"
        ]
        == result.status
    )
    if not embedded:
        assert (await evaluate(ctx, "6.2")).status == "not_required"


@pytest.mark.parametrize(
    ("launch", "offer_date", "status"),
    [
        ("Дата запуска на согласование: 19.09.2026", "20 августа 2026", "ok"),
        ("Закупка направлена на согласование 20.09.2026", "20.08.2026", "fail"),
        ("Поставка, дата расчёта НМЦ 19.09.2026", "20.08.2026", "insufficient"),
    ],
)
def test_offer_freshness_uses_dates_for_the_supplier_in_the_ledger(launch, offer_date, status):
    from epoz.checks.customer_rules import _check_offer_freshness

    note = document(1, launch, "note")
    ledger = document(2, '| Позиция | ООО "Тест" |\n|---|---|\n| Ключ | 10 |', "competition")
    offer = document(
        3, f'Счет на оплату №446 от {offer_date}\nПоставщик ООО "Тест", ИНН 5401971560', "kp"
    )
    other = document(
        4, 'Счет на оплату №447 от 11.01.2026\nПоставщик ООО "Другой", ИНН 7816111276', "kp"
    )
    res = Res()

    _check_offer_freshness(SimpleNamespace(files=[note, ledger, offer, other]), res, ledger)

    assert res.finish("").status == status
    if status != "insufficient":
        assert {q["file_id"] for q in res.quotes} == {1, 3}


@pytest.mark.parametrize("agreed_payment", [True, False])
def test_full_advance_quote_can_leave_the_payment_deadline_to_agreed_conditions(agreed_payment):
    from epoz.checks.customer_rules import _compare_winner_terms

    offer = document(1, "Условия оплаты: 100% предоплата.\nСрок поставки: 10 рабочих дней.", "kp")
    contract = document(
        2,
        "Условия оплаты: 100% предварительная оплата в течение 10 рабочих дней со дня подписания договора.",
        "contract",
    )
    res = Res()

    _compare_winner_terms(res, offer, offer.text, contract, "5.1", agreed_payment=agreed_payment)

    assert [item["status"] for item in res.items] == [
        "ok",
        "not_required" if agreed_payment else "insufficient",
    ]


@pytest.mark.parametrize(
    ("content", "parsed", "expected"),
    [
        ("Справка: регистрационный номер 508.08 (26017) – 26.", True, "ok"),
        ("В справке указан номер 508.08(26017)-260.", True, "fail"),
        ("", False, "insufficient"),
    ],
)
async def test_declared_soz_searches_package_by_exact_number(content, parsed, expected) -> None:
    from epoz.checks.customer_rules import evaluate

    note = document(1, "Пояснительная записка\nПриложения:\nСоЗ №508.08(26017)-26")
    other = document(2, content)
    if not parsed:
        other.parse_status = "error"
    ctx = SimpleNamespace(files=[note, other], role=lambda _: [], run=SimpleNamespace(params={}))

    result = await evaluate(ctx, "1.1")

    item = next(i for i in result.items if i["label"] == "СоЗ №508.08(26017)-26")
    assert item["status"] == expected
    assert item["quote"]["file_id"] == (2 if expected == "ok" else 1)


@pytest.mark.parametrize("same_payer", [True, False])
async def test_order_of_delivery_uses_confirmed_terms(same_payer: bool) -> None:
    from epoz.checks.customer_rules import _check_delivery_conditions, _compare_winner_terms

    address = "454007, г. Челябинск, пр. Ленина, д. 3"
    conditions = document(
        1,
        "| Позиция | Условие |\n|---|---|\n"
        "| Место поставки | Доставка продукции осуществляется: автотранспортом за счет Поставщика, "
        f"до склада Покупателя (Заказчика) по адресу {address}. |",
    )
    payer = "Поставщика" if same_payer else "Покупателя"
    contract = document(
        2,
        f"Порядок отгрузки: Доставка за счет {payer}, до склада Покупателя по адресу {address}.",
    )
    result = Res()

    agreed = await _check_delivery_conditions(SimpleNamespace(), result, conditions, contract)
    assert agreed is same_payer
    assert result.finish("").status == ("ok" if same_payer else "fail")
    if agreed:
        offer = document(3, "Доставка за счет Поставщика.")
        _compare_winner_terms(result, offer, offer.text, contract, "5.3", agreed_delivery=agreed)
        assert (
            next(i for i in result.items if i["label"] == "Адрес поставки")["status"]
            == "not_required"
        )


def test_delivery_charge_can_be_separate_even_with_prepaid_transport() -> None:
    from epoz.checks.customer_rules import _delivery_price

    assert _delivery_price("Доставка за счет Поставщика.") is None
    assert _delivery_price("Цена продукции не включает доставку.")[0] == "отдельно"
    assert _delivery_price("Цена продукции включает доставку.")[0] == "включена"


@pytest.mark.parametrize(
    ("memo_present", "scanned", "expected"),
    [(False, False, "fail"), (True, False, "ok"), (False, True, "insufficient")],
)
def test_legal_memo_uses_confirmed_difference_in_form(
    memo_present: bool,
    scanned: bool,
    expected: str,
) -> None:
    from epoz.checks.customer_rules import _check_legal_memo

    note = document(1, "3. Закупка осуществляется в целях: не ГОЗ", "note")
    contract = document(
        2, "Договор поставки\n6.1. Цена на продукцию не является фиксированной.", "contract"
    )
    files = [note, contract]
    if memo_present:
        files.append(document(3, "Служебная записка\nВ юридическое управление"))
    if scanned:
        scan = document(4, "Извлечённый текст приложения", "other")
        scan.ocr_pages = 1
        files.append(scan)
    res = Res()

    _check_legal_memo(SimpleNamespace(files=files), res, note, contract)

    assert res.finish("").status == expected
    if expected == "fail":
        assert "изменяемая цена" in res.items[0]["note"]


def test_winner_terms_normalize_shipping_but_keep_missing_address() -> None:
    from epoz.checks.customer_rules import _compare_winner_terms

    offer = document(
        1,
        "Срок поставки: 10 рабочих дней с момента перечисления 100% предоплаты\n"
        "Доставка за счёт Поставщика",
        "kp",
    )
    contract = document(
        2,
        "5. Срок поставки продукции: 10 (десять) рабочих дней с момента перечисления 100% предварительной оплаты.\n"
        "6. Порядок отгрузки: доставка за счет поставщика по адресу г. Челябинск, ул. Ленина, д. 3.",
        "contract",
    )
    res = Res()

    _compare_winner_terms(res, offer, offer.text, contract, "5.3")

    assert {item["label"]: item["status"] for item in res.items} == {
        "Срок и событие для поставки": "ok",
        "Сторона, несущая расходы на доставку": "ok",
        "Адрес поставки": "insufficient",
    }
    assert {quote["file_id"] for quote in res.quotes} == {1, 2}


def test_winner_terms_distinguish_dispatch_trigger() -> None:
    from epoz.checks.customer_rules import _compare_winner_terms

    offer = document(1, "Срок поставки: 10 рабочих дней с момента получения предоплаты", "kp")
    contract = document(2, "Срок поставки: 10 рабочих дней со дня подписания договора", "contract")
    res = Res()

    _compare_winner_terms(res, offer, offer.text, contract, "5.3")

    assert res.items[0]["status"] == "fail"
    assert "получения предоплаты" in res.items[0]["note"]
    assert "подписания договора" in res.items[0]["note"]


def test_winner_positions_accepts_ocr_unit_only_with_matching_arithmetic() -> None:
    from epoz.checks.customer_rules import _winner_positions

    contract = document(
        2,
        "| Наименование продукции | Ед. изм. | Кол-во | Цена за ед. |\n"
        "|---|---|---|---|\n| Ключ 7811-0043 ГОСТ 2839-80 | шт | 206 | 952,60 |",
        "contract",
    )
    text = (
        "Товары (работы, услуги) Кол-во Ед. Цена Сумма\n"
        "1 Ключ 7811-0043 ГОСТ 2839-80 206 | wt 952.60 196 235,60"
    )
    offer = document(1, text, "kp")
    offer.ocr_pages = 1
    res = Res()

    _winner_positions(res, offer, text, contract)

    assert {item["label"]: item["status"] for item in res.items} == {
        "Количество связанной позиции": "ok",
        "Цена за единицу связанной позиции": "ok",
        "ГОСТ связанной позиции": "ok",
    }
    res = Res()
    _winner_positions(res, offer, text.replace("196 235,60", "196 236,60"), contract)
    assert res.items[0]["label"] == "Связанные позиции"


def test_competition_totals_recovered_from_pdf_text_footer() -> None:
    from epoz.checks.customer_rules import _arithmetic

    sheet = document(
        1,
        "| № | Кол-во | Цена предложения | НМЦ (руб.) | Общая стоимость |\n"
        "|---|---|---|---|---|\n| | | Посредник (Цена с НДС) | | |\n"
        "| 1 | 206 | 952,60 | 952,60 | 196 235,60 |\n\n"
        "Итого: 196 235,60 196 235,60 Условия оплаты:",
        "competition",
    )
    res = Res()

    _arithmetic(res, sheet)

    assert (
        next(item for item in res.items if item["label"] == "Сумма строк конкурентного листа")[
            "status"
        ]
        == "ok"
    )


def test_winner_positions_marks_conflicting_readable_standards_as_failure() -> None:
    from epoz.checks.customer_rules import _winner_positions

    header = "| Наименование продукции | Ед. изм. | Кол-во | Цена за ед. |\n|---|---|---|---|\n"
    offer = document(1, header + "| Ключ 7811-0043 ГОСТ 2839-80 | шт | 206 | 952,60 |", "kp")
    contract = document(
        2, header + "| Ключ 7811-0043 ГОСТ 2839-89 | шт | 206 | 952,60 |", "contract"
    )
    res = Res()

    _winner_positions(res, offer, offer.text, contract)

    assert res.finish("").status == "fail"
    assert (
        next(item for item in res.items if item["label"] == "ГОСТ связанной позиции")["status"]
        == "fail"
    )
