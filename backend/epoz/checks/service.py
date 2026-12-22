"""Проверка пакета: создание, сериализация, удаление и очистка по сессии и простою.

Данные проверки живут, пока жива сессия входа пользователя (и не дольше простоя
`CHECK_IDLE_MINUTES`). Очистка идёт тремя путями: при выходе (`delete_user_runs`), по тику worker'а
(`cleanup_expired`: сессия закрыта или истекла, простой) и кнопкой «Очистить». Удаление проверки
стирает всё: строки проверки и файлов, документы пакета с фрагментами (каскадом) и папку с
загруженными файлами на диске.
"""

from __future__ import annotations

import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.flags import get_flag
from app.models import AuthSession
from epoz import loader
from epoz.checks.criteria_data import CRITERIA
from epoz.checks.customer_data import (
    CUSTOMER_CRITERIA,
    PREFIX,
    PROFILE,
    REQUIREMENTS,
    criterion_number,
)
from epoz.checks.roles import ROLES
from epoz.models import CheckCriterion, CheckFile, CheckResult, CheckRun


def run_dir(settings: Settings, run_id: int) -> Path:
    return Path(settings.documents_dir) / "checks" / str(run_id)


async def ensure_criteria(session: AsyncSession, profile: str | None) -> list[CheckCriterion]:
    customer = profile == PROFILE
    catalog = CUSTOMER_CRITERIA if customer else CRITERIA
    select_criteria = select(CheckCriterion).order_by(CheckCriterion.ord)
    prefixed = CheckCriterion.code.startswith(PREFIX)
    select_criteria = select_criteria.where(prefixed if customer else ~prefixed)
    rows = list(await session.scalars(select_criteria))
    have = {r.code for r in rows}
    missing = [
        {"ord": i, **criterion}
        for i, criterion in enumerate(catalog)
        if criterion["code"] not in have
    ]
    if missing:
        await session.execute(
            insert(CheckCriterion).values(missing).on_conflict_do_nothing(index_elements=["code"])
        )
        rows = list(await session.scalars(select_criteria))
    return rows


async def customer_group(session: AsyncSession) -> str | None:
    value = await get_flag(session, loader.CUSTOMER_GROUP_FLAG, None)
    return value if value in ("I", "II") else None


async def delete_run(session: AsyncSession, settings: Settings, run_id: int) -> None:
    """Стирает проверку целиком: БД (каскадом документы пакета) и папку с файлами."""
    await session.execute(delete(CheckRun).where(CheckRun.id == run_id))
    shutil.rmtree(run_dir(settings, run_id), ignore_errors=True)
    # Задача в очереди, если она ещё не началась, больше не нужна.
    await session.execute(
        text(
            "UPDATE jobs SET status='failed', last_error='проверка удалена', finished_at=now() "
            "WHERE dedupe_key = :k AND status = 'queued'"
        ),
        {"k": f"check:{run_id}"},
    )


async def delete_user_runs(
    session: AsyncSession, settings: Settings, user_id: int, session_id: Any = None
) -> int:
    """При выходе: удаляет проверки пользователя (всей сессии или все его проверки)."""
    cond = [CheckRun.user_id == user_id]
    if session_id is not None:
        cond.append(CheckRun.session_id == session_id)
    ids = list(await session.scalars(select(CheckRun.id).where(*cond)))
    for rid in ids:
        await delete_run(session, settings, rid)
    return len(ids)


async def cleanup_expired(session: AsyncSession, settings: Settings) -> int:
    """Тик worker'а: удаляет проверки закрытых и истёкших сессий и простаивающие проверки."""
    now = datetime.now(UTC)
    idle_before = now - timedelta(minutes=settings.check_idle_minutes)
    dead_sessions = select(AuthSession.id).where(
        (AuthSession.revoked_at.is_not(None)) | (AuthSession.expires_at <= now)
    )
    await session.execute(text("DELETE FROM check_access WHERE expires_at <= now()"))
    expired_external = (
        CheckRun.package_id.is_not(None)
        & (CheckRun.status.not_in(("queued", "running")))
        & (
            CheckRun.last_activity_at
            < now - timedelta(seconds=settings.epoz_integration_session_ttl_seconds)
        )
        & text("NOT EXISTS (SELECT 1 FROM check_access WHERE run_id=check_runs.id)")
    )
    ids = list(
        await session.scalars(
            select(CheckRun.id).where(
                expired_external
                | (
                    CheckRun.user_id.is_not(None)
                    & (
                        (CheckRun.session_id.in_(dead_sessions))
                        | (CheckRun.session_id.is_(None))
                        | (CheckRun.last_activity_at < idle_before)
                    )
                )
            )
        )
    )
    for rid in ids:
        await delete_run(session, settings, rid)
    # Папки без проверки (на случай сбоя посреди удаления).
    base = Path(settings.documents_dir) / "checks"
    if base.exists():
        alive = set(map(str, await session.scalars(select(CheckRun.id))))
        for p in base.iterdir():
            if p.is_dir() and p.name not in alive:
                shutil.rmtree(p, ignore_errors=True)
    return len(ids)


async def touch(session: AsyncSession, run_id: int) -> None:
    await session.execute(
        update(CheckRun).where(CheckRun.id == run_id).values(last_activity_at=func.now())
    )


def _file_summary(cf: CheckFile) -> dict[str, Any]:
    ex = cf.extracted or {}
    out = {
        k: ex[k]
        for k in ("supplier", "inn", "date", "number", "total", "price", "okpd2", "subject")
        if ex.get(k)
    }
    if ex.get("items"):
        out["items"] = len(ex["items"])
    return out


def report_status(status):
    return "insufficient" if status in ("warn", "manual", "clarify") else status


def present_result(result, draft):
    """Показываем сохранённые результаты в новом формате без изменения истории."""
    from epoz.checks.positions import item_label

    def human_label(match):
        row = draft["matrix"]["items"].get(match[1])
        role = match[2]
        if not row:
            return draft["roles"].get(role, "Строка документа")
        return item_label(row, {"role": role}, draft)

    pattern = r"Позиция (\d+:\d+:\d+:\d+) · (\w+)"
    result["status"] = report_status(result["status"])
    result["items"] = [
        {
            **i,
            "status": report_status(i["status"]),
            "label": re.sub(pattern, human_label, i["label"]),
        }
        for i in result["items"]
    ]
    summary = re.sub(pattern, human_label, result["summary"])
    issues = [i for i in result["items"] if i["status"] == result["status"]]
    if result["status"] in ("insufficient", "fail") and issues:
        reasons = list(dict.fromkeys(i.get("note") or i["label"] for i in issues))
        summary = " ".join(reasons[:2])
        if len(issues) > 2:
            summary = f"Замечаний — {len(issues)}. " + summary
    coverage = result.get("values", {}).get("coverage", [])
    if result["status"] == "insufficient" and any(
        v["matched"] < v["total"] or v["extra"] for v in coverage
    ):
        summary = "Не все строки удалось связать со спецификацией. " + " ".join(
            f"{v['title']} — {v['matched']} из {v['total']}." for v in coverage[:3]
        )
    result["summary"] = summary if len(summary) <= 300 else summary[:297].rstrip() + "…"


async def serialize_run(session: AsyncSession, run: CheckRun) -> dict[str, Any]:
    criteria = await ensure_criteria(session, (run.params or {}).get("profile"))
    files = list(
        await session.scalars(
            select(CheckFile).where(CheckFile.run_id == run.id).order_by(CheckFile.ord)
        )
    )
    results = {
        r.criterion_id: r
        for r in await session.scalars(select(CheckResult).where(CheckResult.run_id == run.id))
    }
    out_results: list[dict[str, Any]] = []
    counts = {
        "ok": 0,
        "fail": 0,
        "warn": 0,
        "manual": 0,
        "clarify": 0,
        "insufficient": 0,
        "not_required": 0,
        "pending": 0,
    }
    for c in criteria:
        if not c.enabled:
            continue
        r = results.get(c.id)
        d = (r.details or {}) if r else {}
        out_results.append(
            {
                "code": criterion_number(c.code),
                "block": c.block,
                "block_title": c.block_title,
                "title": c.title,
                "description": REQUIREMENTS[criterion_number(c.code)][1]
                if c.code.startswith(PREFIX) and criterion_number(c.code) in REQUIREMENTS
                else c.description,
                "status": r.status if r else None,
                "summary": r.summary if r else "",
                "items": d.get("items", []),
                "quotes": d.get("quotes", []),
                "epoz": d.get("epoz", []),
                "values": d.get("values", {}),
                "model": r.model if r else None,
                "ms": r.ms if r else None,
            }
        )
        result = out_results[-1]
        if run.params.get("draft"):
            present_result(result, run.params["draft"])
        counts[result["status"] or "pending"] += 1
    edition = await loader.get_active(session)
    external = {}
    draft = run.params.get("draft")
    if run.package_id is not None:
        stage = (run.progress or {}).get("stage", "queued")
        external = {
            "run_id": run.id,
            "package_id": run.package_id,
            "stage": stage,
            "documents_count": len(files),
            "processed_documents": sum(
                "classification" in (f.external_meta or {})
                if stage == "classifying"
                else f.parse_status != "queued"
                for f in files
            ),
            "incomplete": any(
                f.parse_status == "error"
                or (stage in ("processing", "completed") and not draft and not f.role_detected)
                or (
                    draft
                    and any(
                        d["file"] == f.id and not (d["confirmed"] or d["auto"])
                        for d in draft["docs"]
                    )
                )
                for f in files
            ),
        }
    return {
        **external,
        "id": run.id,
        "status": run.status,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error": run.error,
        "progress": run.progress or {},
        "params": {
            k: v
            for k, v in (run.params or {}).items()
            if k not in ("signature", "external_user_id", "request_id")
        },
        "epoz": {
            "edition_id": run.epoz_edition_id,
            "title": edition.title if edition and edition.id == run.epoz_edition_id else None,
        },
        "files": [
            {
                "id": f.id,
                "name": f.name,
                "removable": bool((f.external_meta or {}).get("manual")),
                "origin": "arm"
                if (f.external_meta or {}).get("external_id") is not None
                else "manual",
                "role": f.role,
                "role_label": "Роль не определена"
                if run.package_id and not f.role_detected
                else ROLES.get(f.role, f.role),
                **(
                    {
                        "format": (f.external_meta or {}).get("format"),
                        "classification": (f.external_meta or {}).get("classification"),
                        "external_id": (f.external_meta or {}).get("external_id"),
                    }
                    if run.package_id or run.params.get("workflow")
                    else {}
                ),
                "role_detected": f.role_detected,
                "role_detected_label": ROLES.get(f.role_detected or "", None),
                "is_winner": f.is_winner,
                "warnings": (f.external_meta or {}).get("warnings", []),
                "parse_status": f.parse_status,
                "parse_error": f.parse_error,
                "pages": f.pages,
                "ocr_pages": f.ocr_pages,
                "data": _file_summary(f),
            }
            for f in files
        ],
        "results": out_results,
        "counts": counts,
    }


async def recover_external(session: AsyncSession, settings: Settings) -> None:
    """При быстром перезапуске блокировка задания ещё не просрочена на старте."""
    await session.execute(
        text("""
        UPDATE jobs j SET status='queued',locked_at=NULL,locked_by=NULL
        FROM check_runs r WHERE j.dedupe_key='check:' || r.id AND (r.package_id IS NOT NULL OR r.params ? 'workflow')
        AND j.status='running' AND j.locked_at < now()-make_interval(secs=>:ttl)
        AND pg_try_advisory_xact_lock(hashtextextended('epoz:' || r.id,0))
    """),
        {"ttl": settings.worker_stale_after_seconds},
    )
