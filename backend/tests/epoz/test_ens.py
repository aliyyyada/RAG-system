from types import SimpleNamespace
from unittest.mock import MagicMock

import pyodbc
import pytest
from docx import Document
from pydantic import SecretStr

from app.config import get_settings
from epoz.checks import api, ens
from epoz.checks.customer_data import PROFILE
from epoz.checks.rules import Res
from tests.epoz.test_checks import _by_code, _run
from tests.epoz.test_checks import check_env as check_env
from tests.epoz.test_customer_sources import document

ROW = (
    "0012",
    "Ключ",
    "ГОСТ 1",
    "Ключ гаечный",
    None,
    "Производство",
    "25.73",
    "25.73.30.000",
    "Ключи",
    "Штука",
)


@pytest.fixture
def db(monkeypatch):
    cfg = get_settings()
    monkeypatch.setattr(cfg, "epoz_mssql_connection_string", SecretStr("factory-test"))
    monkeypatch.setattr(cfg, "epoz_ens_mssql_connection_string", SecretStr("ens-test"))
    monkeypatch.setattr(cfg, "epoz_use_llm", False)
    connect = MagicMock()
    monkeypatch.setattr(pyodbc, "connect", connect)
    cursor = connect.return_value.cursor.return_value
    cursor.fetchmany.return_value = [ROW, ROW]
    return SimpleNamespace(settings=cfg, cache={}, cursor=cursor, connect=connect)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Ключ"),
        ("name", "Ключ гаечный"),
        ("code", "0012"),
        ("okpd", ROW[7]),
        ("okved", ROW[6]),
    ],
)
async def test_lookup(db, field, value):
    rows, error = await ens.lookup(db, field, value)
    assert not error and len(rows) == 1 and rows[0]["classifier"] == ""
    assert rows[0]["okpd_name"] == "Ключи"
    assert rows[0]["unit"] == "Штука"
    assert db.connect.call_args.args == ("ens-test",)
    assert db.connect.call_args.kwargs["readonly"] is True
    await ens.lookup(db, field, value)
    db.cursor.execute.assert_called_once()
    sql, *args = db.cursor.execute.call_args.args
    assert sql.startswith("SELECT DISTINCT TOP") and "[KODIFIKATORS].[dbo].[K_ЕНС]" in sql
    assert "[ЕдиницыИзмерения]" in sql
    assert args == [value] * sql.count("?")
    db.connect.return_value.close.assert_called_once()


async def test_injection(db):
    value = "' OR 1=1 --"
    assert await ens.lookup(db, "code", value) == ([], "")
    sql, param = db.cursor.execute.call_args.args
    assert value not in sql and param == value


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError(),
        TimeoutError(),
        pyodbc.Error("42000", "private"),
        pyodbc.Error("HYT00"),
    ],
)
async def test_unavailable(db, error):
    db.connect.side_effect = error
    res = Res()
    for code in ("0012", "1234"):
        await ens.compare(db, res, document(1, "Ключ"), ens.Position(code=code), ["Ключ"], 1)
    assert res.finish("ok").status == "insufficient" and "private" not in str(res)
    assert len(res.items) == 1 and len(res.values["ens"]) == 2
    db.connect.assert_called_once()


@pytest.mark.parametrize(
    ("rows", "status"),
    [([], "insufficient"), ([ROW, ("1234", *ROW[1:])], "insufficient"), ([ROW], "ok")],
)
async def test_name(db, rows, status):
    db.cursor.fetchmany.return_value = rows
    res = Res()
    await ens.compare(db, res, document(1, "Ключ"), ens.Position(name="Ключ"), ["Ключ"], 1)
    assert res.items[1]["status"] == status
    assert res.items[2]["status"] == "insufficient"


@pytest.mark.parametrize(
    ("pd", "ved", "expected"),
    [
        (ROW[7], ROW[6], ["ok", "ok"]),
        ("25.73.40.000", ROW[6], ["fail", "ok"]),
        (ROW[7], "25.74", ["ok", "fail"]),
    ],
)
async def test_rows(db, pd, ved, expected):
    file = document(
        1,
        f"| № | Код ЕНС | Наименование | ОКПД2 | ОКВЭД2 | НТД |\n|---|---|---|---|---|---|\n| 1 | 0012 | Ключ | {pd} | {ved} | ГОСТ 1 |\n| 2 | 9912 | Болт | — | — | — |",
    )
    res = Res()
    for i, (pos, row) in enumerate(await ens.extract(db, file), 1):
        await ens.compare(db, res, file, pos, row, i)
    first, second = res.values["ens"]
    assert first["observed"]["okpd"] == pd and first["reference"]["okpd"] == ROW[7]
    assert [c["status"] for c in first["checks"][2:4]] == expected
    assert first["checks"][-1]["status"] == "ok"
    assert second["position"] == "2" and not second["reference"]


@pytest.mark.db
async def test_saved_result(client, check_env, tmp_path, monkeypatch, db):
    monkeypatch.setattr(api, "PROFILE", PROFILE)
    files = {}
    for name, title, rows in [
        ("Пояснительная записка", "Пояснительная записка 6.6.2(39)", []),
        (
            "Основные условия закупки",
            "Основные условия закупки",
            [("Поле", "Значение"), ("Предмет договора", "Поставка ключей")],
        ),
        (
            "Договор",
            "Договор поставки №1",
            [
                ("№", "Код ЕНС", "Наименование ЕНС", "ОКПД2", "ОКВЭД2", "Ед. изм."),
                ("1", "0012", "Ключ", "25.73.40.000", "25.73", "шт."),
            ],
        ),
    ]:
        doc = Document()
        doc.add_paragraph(title)
        if rows:
            table = doc.add_table(rows=0, cols=len(rows[0]))
            for row in rows:
                for cell, value in zip(table.add_row().cells, row, strict=True):
                    cell.text = value
        path = tmp_path / (name + ".docx")
        doc.save(path)
        files[path.name] = path
    result = _by_code(await _run(client, check_env["member"], files, winner=None))["2.4"]
    assert result["status"] == "fail", result
    entry = result["values"]["ens"][0]
    assert entry["reference"]["code"] == "0012" and entry["observed"]["okpd"] == "25.73.40.000"
    assert entry["reference"]["unit"] == "Штука" and entry["observed"]["unit"] == "шт."
    assert next(c for c in entry["checks"] if c["field"] == "unit")["status"] == "ok"


async def test_linked_sources(db):
    contract = document(1, "| Код ЕНС | Наименование |\n|---|---|\n| 0012 | Ключ |", "contract")
    ledger = document(
        2,
        "| Товар | ОКПД2 | ОКВЭД2 |\n|---|---|---|\n| Ключ | 25.73.30.000 | 25.74 |",
        "competition",
    )
    res = Res()
    async for line in ens.grouped(db, [contract, ledger], contract):
        await ens.compare(db, res, *line)
    (entry,) = res.values["ens"]
    assert entry["observed"]["okpd"] == ""
    assert entry["related"][0]["observed"]["okpd"] == ROW[7]
    assert entry["checks"][-1]["file_id"] == 2
    assert entry["checks"][-1]["status"] == "fail"
    db.cursor.execute.assert_called_once()


async def test_only_literal_quotes(db, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(db.settings, "epoz_use_llm", True)
    source = "Код ЕНС: 0012; Наименование: Ключ; ОКПД2: 25.73.30.000"
    monkeypatch.setattr(
        ens, "ask_json", AsyncMock(return_value=({"rows": ["Код ЕНС: 7777", source]}, 1, {}))
    )
    ((pos, _),) = await ens.extract(db, document(1, source))
    assert pos.code == "0012" and pos.okpd == ROW[7]


@pytest.mark.parametrize(
    ("header", "actual", "expected", "status"),
    [
        ("Ед. изм.", "шт.", "Штука", "ok"),
        ("ЕдиницыИзмерения", "килограмм", "кг", "ok"),
        ("Базовая единица измерения", "м²", "кв. м", "ok"),
        ("Наименование единицы измерения", "уп.", "Штука", "insufficient"),
        ("Единица измерения", "г", "кг", "insufficient"),
        ("Ед. изм.", "—", "Штука", "insufficient"),
        ("Ед. изм.", "шт.", None, "insufficient"),
    ],
)
async def test_units(db, header, actual, expected, status):
    db.cursor.fetchmany.return_value = [(*ROW[:-1], expected)]
    file = document(
        1,
        f"| Код ЕНС | Наименование ЕНС | {header} |\n|---|---|---|\n| 0012 | Ключ | {actual} |",
        "contract",
    )
    res = Res()
    ((pos, row),) = await ens.extract(db, file)
    assert pos.name == "Ключ"
    await ens.compare(db, res, file, pos, row, 1)
    (entry,) = res.values["ens"]
    assert entry["reference"]["unit"] == (expected or "")
    unit = next(c for c in entry["checks"] if c["field"] == "unit")
    assert unit["status"] == status


async def test_ens_connection_required(db, monkeypatch):
    monkeypatch.setattr(db.settings, "epoz_ens_mssql_connection_string", SecretStr(""))
    rows, error = await ens.lookup(db, "code", "0012")
    assert rows == [] and "EPOZ_ENS_MSSQL_CONNECTION_STRING" in error
    db.connect.assert_not_called()


async def test_unit_literal_text(db):
    file = document(1, "Код ЕНС: 0012; Наименование: Ключ; Ед. изм.: шт.")
    ((pos, _),) = await ens.extract(db, file)
    assert pos.unit == "шт."


async def test_prepared_matrix_queries_every_code(db):
    from epoz.checks import positions, preparation
    from tests.epoz.test_preparation import file, table

    files = [
        file(
            "Договор поставки\n"
            + table(["0012 | Ключ | 1 | штука | 10", "0013 | Болт | 2 | шт | 20"])
        )
    ]
    draft = preparation.prepare(files, 1)
    db.run = SimpleNamespace(params={"draft": draft})
    db.files = preparation.logical(files, draft["docs"])
    db.cursor.fetchmany.side_effect = [[ROW], [("0013", "Болт", *ROW[2:])]]
    res = Res()
    await positions.check_ens(db, res)
    assert [r["reference"]["code"] for r in res.values["ens"]] == ["0012", "0013"]
    assert db.cursor.fetchmany.call_count == 2
