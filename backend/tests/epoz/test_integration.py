"""Настоящие очередь, сессии, OCR-пайплайн и отчёт. Подмена только ODBC и LLM."""

import asyncio
import secrets
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import get_sessionmaker
from epoz.checks import classification, service
from epoz.checks import external_documents as ext
from epoz.checks.integration import PREFIX
from fakes.fake_source import FILES_DIR
from tests.epoz.pack_factory import make_tz
from tests.epoz.test_checks import _execute
from tests.epoz.test_epoz_stage1 import _activated


class Cursor:
    def __init__(self, blobs, code=0, package=71261):
        self.sets = iter(
            [
                (None, []),
                (
                    [("id",), ("BinaryFile",), ("FileName",), ("id_dokum",)],
                    [(i + 1, b, r"C:\folder\42.bin", package) for i, b in enumerate(blobs)],
                ),
                ([("epoz_return_code",)], [(code,)]),
            ]
        )
        self.nextset()

    def nextset(self):
        pair = next(self.sets, None)
        if not pair:
            return False
        self.description, rows = pair
        self.rows = iter(rows)
        return True

    def fetchone(self):
        return next(self.rows, None)


def test_driver(monkeypatch, tmp_path):
    import pyodbc

    cfg = Settings()
    conn = MagicMock()
    cursor = Cursor([b"%PDF-test", None, b"broken"])
    cursor.execute = MagicMock()
    cursor.close = MagicMock()
    conn.cursor.return_value = cursor
    monkeypatch.setattr(pyodbc, "connect", lambda *a, **k: conn)
    files = ext.fetch(cfg, 71261, tmp_path / "good")
    cursor.execute.assert_called_once_with(ext.CALL, 71261)
    assert "@id_zakup = ?" in ext.CALL
    cursor.close.assert_called_once()
    conn.close.assert_called_once()
    assert files[0]["name"] == "42.bin" and (tmp_path / "good/0.pdf").read_bytes() == b"%PDF-test"
    assert all(f["parse_error"] for f in files[1:])
    conn.cursor.side_effect = Exception("sensitive")
    with pytest.raises(ext.PackageError) as err:
        ext.fetch(cfg, 71261, tmp_path / "bad")
    assert "sensitive" not in str(err.value) and not (tmp_path / "bad").exists()


@pytest.mark.parametrize(
    "cursor,limits",
    [
        (Cursor([]), {}),
        (Cursor([b"x"], 1), {}),
        (Cursor([b"x"], package=7), {}),
        (Cursor([b"x"] * 2), {"check_max_files": 1}),
        (Cursor([b"x" * 1048577]), {"check_max_file_mb": 1}),
        (Cursor([b"x" * 600000] * 2), {"epoz_integration_max_mb": 1}),
    ],
)
def test_bad_packages(cursor, limits, tmp_path):
    with pytest.raises(ext.PackageError):
        ext.read_sets(cursor, 71261, tmp_path, Settings(**limits))


async def test_classification(monkeypatch):
    from epoz.checks.pkg import FileData

    file = FileData(
        1,
        "123.bin",
        "other",
        None,
        False,
        None,
        "done",
        None,
        0,
        1,
        text="Техническое задание на поставку",
    )
    answer = dict(role="tz", confidence=0.99, reason="Заголовок", evidence=["Техническое задание"])
    replies = iter([{"role": "invalid"}, answer, dict(answer, evidence=["Придумано"]), None])

    async def ask(*args, **kwargs):
        assert file.text in args[2]
        return next(replies), 0, {}

    monkeypatch.setattr(classification.llm, "ask_json", ask)
    assert (await classification.classify(Settings(), file)).role == "tz"
    assert (await classification.classify(Settings(), file)).role is None
    kp = classification.Decision(**dict(answer, role="kp", supplier_name="ABC"))
    assert classification.resolve({}, [(1, kp)])["winner"] is None
    note = classification.Decision(**dict(answer, role="note", winner_name="ABC"))
    assert classification.resolve({}, [(1, kp), (2, note)])["winner"] == 1


@pytest.mark.db
async def test_flow(client, epoz_env, tmp_path, monkeypatch, caplog):
    cfg = get_settings()
    secret = secrets.token_urlsafe(32)
    headers = {"Authorization": "Bearer " + secret, "Idempotency-Key": secrets.token_hex()}
    url = PREFIX + "/launch"
    body = {"package_id": 71261}
    monkeypatch.setattr(cfg, "epoz_integration_enabled", False)
    assert (await client.post(url, json=body, headers=headers)).status_code == 403
    for k, v in dict(
        epoz_integration_enabled=True,
        epoz_integration_token=SecretStr(secret),
        epoz_integration_public_url="https://testserver",
        epoz_integration_allow_quotes=True,
        epoz_mssql_connection_string=SecretStr(secret),
    ).items():
        monkeypatch.setattr(cfg, k, v)
    for h in ({}, {"Authorization": "Bearer invalid"}):
        assert (await client.post(url, json=body, headers=h)).status_code == 401
    assert (await client.post(url, json={"package_id": 0}, headers=headers)).status_code == 422
    assert (await client.post(url, json=body, headers=headers)).status_code == 409
    await _activated(client, epoz_env, tmp_path)

    async def launch(h):
        r = await client.post(url, json=body, headers=h)
        assert r.status_code == 202 and secret not in r.text
        return r.json()["run_id"], urlsplit(r.json()["url"]).fragment.split("=")[1]

    (rid, ticket), (same, unused) = await asyncio.gather(launch(headers), launch(headers))
    assert rid == same
    assert (await client.post(url, json={"package_id": 71262}, headers=headers)).status_code == 409
    other, _ = await launch({"Authorization": headers["Authorization"]})
    assert other != rid
    path = f"{PREFIX}/runs/{rid}"
    assert (await client.get(path, headers=headers)).status_code == 404
    replies = await asyncio.gather(
        *(client.post(PREFIX + "/exchange", json={"ticket": ticket}) for _ in range(2))
    )
    assert sorted(r.status_code for r in replies) == [200, 401]
    assert (await client.get(f"{PREFIX}/runs/{other}")).status_code == 404
    sm = get_sessionmaker()
    async with sm() as s, s.begin():
        await s.execute(text("UPDATE check_access SET expires_at=now() WHERE ticket"))
        await service.cleanup_expired(s, cfg)
    assert (await client.post(PREFIX + "/exchange", json={"ticket": unused})).status_code == 401
    assert (await client.get(path)).json()["stage"] == "queued"
    data = make_tz(tmp_path / "test.docx").read_bytes()

    def fetch(cfg, package, folder):
        folder.mkdir(parents=True, exist_ok=True)
        return ext.read_sets(
            Cursor([data, b"broken", (FILES_DIR / "prikaz_112.pdf").read_bytes()]),
            package,
            folder,
            cfg,
        )

    monkeypatch.setattr(ext, "fetch", fetch)
    inspect_url = PREFIX + "/packages/71261/inspect"
    assert (await client.post(inspect_url, headers=headers)).status_code == 403
    monkeypatch.setattr(cfg, "epoz_integration_inspect", True)
    diagnostic = await client.post(inspect_url, headers=headers)
    assert diagnostic.json()["documents_count"] == 3
    assert set(diagnostic.json()["documents"][0]) == {"external_id", "filename", "size", "error"}

    async def ask(*args, **kwargs):
        return (
            dict(role="tz", confidence=0.9, reason="Заголовок", evidence=["Техническое задание"]),
            1,
            {},
        )

    monkeypatch.setattr(classification.llm, "ask_json", ask)
    await asyncio.gather(_execute(rid), _execute(other))
    async with sm() as s, s.begin():
        await s.execute(text("UPDATE check_runs SET status='running' WHERE id=:rid"), {"rid": rid})
        await s.execute(
            text(
                "UPDATE jobs SET status='running',locked_at=now()-interval '1 day' WHERE dedupe_key=:key"
            ),
            {"key": f"check:{rid}"},
        )
        await service.recover_external(s, cfg)
        assert (
            await s.scalar(
                text("SELECT status FROM jobs WHERE dedupe_key=:key"), {"key": f"check:{rid}"}
            )
            == "queued"
        )
        foreign_id = await s.scalar(
            text("SELECT min(id) FROM check_files WHERE run_id=:other"), {"other": other}
        )
        counts = await s.scalar(
            text("SELECT count(*) FROM check_results WHERE run_id=:rid"), {"rid": rid}
        )
    assert (await client.get(f"{path}/files/{foreign_id}")).status_code == 404
    assert (
        await client.post(f"{path}/files/{foreign_id}/page/1", json={"quote": ""})
    ).status_code == 404
    await _execute(rid)
    await _execute(rid)
    async with sm() as s:
        assert counts == 0 and counts == await s.scalar(
            text("SELECT count(*) FROM check_results WHERE run_id=:rid"), {"rid": rid}
        )
        assert (
            await s.scalar(
                text("SELECT count(*) FROM documents WHERE check_run_id=:rid"), {"rid": rid}
            )
            == 2
        )
    result = (await client.get(path)).json()
    assert result["stage"] == "preparing" and result["incomplete"] and len(result["files"]) == 3
    assert result["files"][0]["role"] == "tz"
    pdf = result["files"][2]
    assert pdf["format"] == "pdf" and pdf["role_detected"] is None
    page = await client.post(f"{path}/files/{pdf['id']}/page/1", json={"quote": ""})
    assert page.status_code == 200 and page.json()["image"]
    fid = result["files"][0]["id"]
    assert (await client.get(f"{path}/files/{fid}")).content == data
    assert "Техническое" in (await client.get(f"{path}/files/{fid}/text")).json()["text"]
    import json

    from docx import Document

    from tests.epoz.test_preparation import NOTE

    async def change(action, version=1, upload=None, **kw):
        return await client.post(
            path + "/prepare",
            data={"change": json.dumps(dict(action=action, version=version, **kw))},
            files={"upload": ("extra.docx", upload)} if upload else None,
        )

    assert (await change("delete", remove=fid)).status_code == 403
    assert (await change("upload", upload=data)).status_code == 409
    doc = Document()
    doc.add_paragraph(NOTE)
    doc.save(tmp_path / "extra.docx")
    extra = (tmp_path / "extra.docx").read_bytes()
    response = await change("upload", upload=extra)
    assert response.status_code == 200, response.text
    await _execute(rid)
    updated = (await client.get(path)).json()
    assert updated["status"] == "preparing"
    assert (await change("delete", 2, remove=updated["files"][-1]["id"])).status_code == 200
    assert (await change("upload", 3, upload=extra)).status_code == 200
    await _execute(rid)
    updated = (await client.get(path)).json()
    draft = updated["params"]["draft"]
    assert not draft["errors"], draft
    docs = [dict(file=d["file"], start=d["start"], role=d["role"]) for d in draft["docs"]]
    docs[0]["role"] = "conditions"
    assert (await change("save", 4, docs=docs)).status_code == 200
    assert (await client.get(path)).json()["params"]["draft"]["docs"][0][
        "confirmed"
    ] == "conditions"
    starts = await asyncio.gather(
        *(change("start", 5, selected=draft["selected"], docs=docs) for _ in range(2))
    )
    assert sorted(r.status_code for r in starts) == [200, 409]
    await _execute(rid)
    await _execute(rid)
    finished = (await client.get(path)).json()
    assert finished["status"] == "done" and len(finished["results"]) == 41
    assert not any(
        "Не удалось проверить автоматически" in r["summary"] for r in finished["results"]
    )
    assert all(
        "недоступна" in r["summary"] for r in finished["results"] if r["code"].startswith("3.")
    )
    async with sm() as s:
        assert (
            await s.scalar(text("select count(*) from check_results where run_id=:id"), {"id": rid})
            == 41
        )
    assert (await client.get(f"{path}/report.xlsx")).content.startswith(b"PK")
    assert (await client.get(f"{PREFIX}/runs/{other}/files/{fid}")).status_code == 404
    assert (await client.get(f"/api/checks/{rid}", headers=epoz_env["member"])).status_code in (
        403,
        404,
    )
    monkeypatch.setattr(cfg, "epoz_integration_allow_quotes", False)
    assert (await client.get(path)).status_code == 403
    monkeypatch.setattr(cfg, "epoz_integration_allow_quotes", True)
    async with sm() as s, s.begin():
        await s.execute(
            text("UPDATE check_access SET expires_at=now() WHERE run_id=:rid"), {"rid": rid}
        )
    assert (await client.get(path)).status_code == 404
    async with sm() as s, s.begin():
        await s.execute(
            text("UPDATE check_runs SET last_activity_at=now()-interval '2 days' WHERE id=:rid"),
            {"rid": rid},
        )
        await service.cleanup_expired(s, cfg)
        assert not await s.scalar(text("SELECT 1 FROM check_runs WHERE id=:rid"), {"rid": rid})
        assert await s.scalar(text("SELECT 1 FROM check_runs WHERE id=:other"), {"other": other})
    failed, link = await launch({"Authorization": headers["Authorization"]})

    def unavailable(*args):
        raise RuntimeError(secret)

    monkeypatch.setattr(ext, "fetch", unavailable)
    with pytest.raises(RuntimeError, match="Ошибка фоновой обработки"):
        await _execute(failed)
    assert (await client.post(PREFIX + "/exchange", json={"ticket": link})).status_code == 200
    failure = await client.get(f"{PREFIX}/runs/{failed}")
    assert failure.json()["stage"] == "failed" and secret not in failure.text
    assert secret not in caplog.text and ticket not in caplog.text
