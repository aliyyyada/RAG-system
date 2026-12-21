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


def test_invoice_after_preamble_and_reference():
    raw = (
        NOTE
        + "\nПриложения: Счет №12 от 01.01.2026\n--- стр. 2 ---\nБанк ИНН _ 1234567890\nОтправлено. Счет №12 от 01.01.2026\nВсего к оплате: 300,00\n--- стр. 3 ---\nЗавершение публикации"
    )
    p = prepare([file(raw)], 1)
    assert p["offers"] == p["vendors"] == 1
    assert [d["role"] for d in p["docs"]] == ["note", "invoice", "other"]
    assert p["docs"][1]["page"] == p["docs"][1]["last"] == 2


def test_faint_scan(monkeypatch):
    from PIL import Image

    from app.ingest import ocr

    monkeypatch.setattr(ocr.shutil, "which", lambda _: "tesseract")
    monkeypatch.setattr(ocr, "_enhance", lambda image, *_: image)
    good = "header\n5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t90\tДоговор"
    results = iter(["header", good])
    monkeypatch.setattr(ocr, "_recognize", lambda *_: next(results))
    assert ocr.ocr_image(Image.new("L", (10, 10)), "rus", 300, 30).text == "Договор"


@pytest.mark.parametrize("quote,accepted", [("Стальной", True), ("Вымышленный", False)])
async def test_suggestion(monkeypatch, quote, accepted):
    from types import SimpleNamespace

    from epoz.checks import llm, positions

    m = pair([" | Стальной ключ | 1 | шт | 10"], [" | Ключ из стали | 1 | шт | 10"])

    async def answer(*args):
        return {"id": m["base"][0], "left": "Ключ из стали", "right": quote}, 0, {}

    monkeypatch.setattr(llm, "ask_json", answer)
    await positions.suggest(SimpleNamespace(epoz_use_llm=True), m)
    line = m["comparisons"][0]
    assert ("suggestion" in line) == accepted
    assert line["base"] is None


def test_cannot_mask_contradiction():
    assert prepare([file(NOTE), file("Основание 6.6.2(41)", 2)], 1)["errors"]
    assert prepare(
        [file(NOTE.replace("Пояснительная записка", "Справка"))],
        1,
        [{"file": 1, "start": 0, "role": "note"}],
    )["errors"]
    assert prepare([file(NOTE.replace("Выбранный поставщик", "Не выбран поставщик"))], 1)["errors"]
    assert prepare([file(NOTE), file("НМЦ договора: 600 000 руб.", 2)], 1)["errors"]


def test_explicit_split():
    whole = A.replace("1 | штука", "2 | штука")
    m = pair([whole], [A, A])
    group = list(m["items"])
    result = pair([whole], [A, A], sets=[group])
    assert len(result["comparisons"]) == 1
    assert "Количество 2 = 2" in result["comparisons"][0]["issue"]
    with pytest.raises(ValueError):
        pair([whole], [A, A], sets=[group, group])


def test_unreviewed_attachment_cannot_prove_absence():
    from types import SimpleNamespace

    from epoz.checks.positions import contribute
    from epoz.checks.rules import Res

    attachment = file(KP, 2)
    attachment.ocr_pages = 1
    attachment.warnings = ["стр. 1: скан низкого качества"]
    draft = prepare([file(NOTE), attachment], 1)
    ctx = SimpleNamespace(run=SimpleNamespace(params={"draft": draft}))
    res = Res()
    res.add("Приложение", "fail", "Не найдено")
    contribute(ctx, res, "1.1")
    assert res.status == "insufficient"


def test_binding_does_not_prove_ambiguous_seller():
    from epoz.checks.preparation import logical

    offer = file(KP + "ИНН 1111111111", 2)
    files = [file(NOTE), offer]
    d = prepare(files, 1, [{"file": 2, "start": 0, "inn": "123456789012"}])
    assert not logical(files, d["docs"], d["selected"])[1].is_winner
    assert not d["amounts"]["kp"]


def test_readable_scan_needs_no_acknowledgement():
    note = file(NOTE)
    note.ocr_pages = 1
    assert not prepare([note], 1)["errors"]
    note.warnings = ["стр. 1: скан низкого качества"]
    assert any("чёткий" in e for e in prepare([note], 1)["errors"])


def test_scan_does_not_override_other_evidence():
    from types import SimpleNamespace

    from epoz.checks.positions import contribute
    from epoz.checks.rules import Res

    attachment = file(KP, 2)
    attachment.ocr_pages = 1
    attachment.warnings = ["стр. 1: скан низкого качества"]
    ctx = SimpleNamespace(
        run=SimpleNamespace(params={"draft": prepare([file(NOTE), attachment], 1)})
    )
    res = Res()
    res.add("Записка", "ok", quote={"file_id": 1, "page": 1})
    res.add("КП", "fail", quote={"file_id": 2, "page": 1})
    contribute(ctx, res, "1.1")
    assert [i["status"] for i in res.items] == ["ok", "insufficient"]


def test_retry_cannot_discard_amounts():
    from app.ingest.ocr import OcrResult, _prefer_retry

    first = OcrResult(["Итого 100,00 руб. ИНН 1234567890"], 52)
    assert not _prefer_retry(first, OcrResult(["Итого 100,00 руб. Наименование поставщика"], 92))
    assert _prefer_retry(first, OcrResult(["Итого 100.00 руб. ИНН 1234567890"], 92))


def test_invoice_row_after_address_and_header():
    from epoz.checks.positions import scan_rows

    f = file(
        "Дом 28\nТовары (услуги) Количество Цена Сумма 1[Ключ 7811-0043 206 шт 916.50 188 799.00"
    )
    (row,) = scan_rows(f)
    assert row["values"]["number"] == "1"
    assert row["values"]["name"].strip() == "Ключ 7811-0043"
