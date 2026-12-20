"""Задача worker'а `check_run`: разбор файлов пакета, данные из документов, проверка критериев.

Прогресс пишется в `check_runs.progress` после каждого шага, результаты — по одному в
`check_results`: интерфейс показывает итоги по мере готовности. Если пользователь вышел или
нажал «Очистить», проверки в базе уже нет — задача замечает это между шагами и тихо
завершается (ничего не восстанавливает и не оставляет).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.worker import queue
from app.worker.queue import ClaimedJob
from epoz import loader
from epoz.checks import classification, external_documents, pkg, positions, preparation, service
from epoz.checks.customer_data import PREFIX, criterion_number
from epoz.checks.customer_rules import evaluate
from epoz.checks.extract import extract_file
from epoz.checks.roles import detect_role
from epoz.checks.rules import RULES, Ctx, Res
from epoz.models import CheckFile, CheckResult, CheckRun

log = logging.getLogger(__name__)

JOB_KIND = "check_run"
# Пользовательская проверка идёт раньше разбора документов из источника (10), но уступает ручной загрузке.
PRIORITY = 12


async def enqueue_run(session: AsyncSession, run_id: int) -> int | None:
    return await queue.enqueue(
        session,
        JOB_KIND,
        {"run_id": run_id},
        PRIORITY,
        dedupe_key=f"check:{run_id}",
        max_attempts=1,
    )


async def _progress(
    sm: async_sessionmaker[AsyncSession], run_id: int, job_id: int, **progress: Any
) -> bool:
    """Записывает прогресс. False — проверки уже нет (удалена) или отменена."""
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if run is None or run.status == "cancelled":
            return False
        run.progress = {**(run.progress or {}), **progress}
        # Задача долгая: подтверждаем, что worker жив, иначе «зависшие» задачи вернут её в очередь.
        await s.execute(text("UPDATE jobs SET locked_at = now() WHERE id = :i"), {"i": job_id})
    return True


async def handle_check_run(
    job: ClaimedJob, settings: Settings, sm: async_sessionmaker[AsyncSession]
) -> None:
    run_id = int(job.payload["run_id"])
    async with sm() as guard, guard.begin():
        initial = await guard.get(CheckRun, run_id)
        if not initial:
            return
        package = initial.package_id
        if package is not None or initial.params.get("workflow"):
            # Блокировка освобождается PostgreSQL и при аварийном завершении worker.
            await guard.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"),
                {"k": f"epoz:{run_id}"},
            )
            try:
                await guard.refresh(initial)
                if initial.status not in ("queued", "running"):
                    return
                if package is None:
                    await _process(job, settings, sm, run_id, False)
                else:
                    await _external(job, settings, sm, run_id, package)
            except Exception as exc:
                message = (
                    str(exc)
                    if isinstance(exc, external_documents.PackageError)
                    else "Ошибка фоновой обработки пакета"
                )
                async with sm() as s, s.begin():
                    run = await s.get(CheckRun, run_id)
                    if run and run.status != "done":
                        run.status = "error"
                        run.progress = {"stage": "failed"}
                        run.finished_at = run.last_activity_at = datetime.now(UTC)
                        run.error = message
                raise RuntimeError(message) from None
            return
    await _process(job, settings, sm, run_id, False)


async def _external(
    job: ClaimedJob,
    settings: Settings,
    sm: async_sessionmaker[AsyncSession],
    run_id: int,
    package: int,
) -> None:
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if not run or run.status not in ("queued", "running"):
            return
        if not settings.epoz_integration_enabled or not settings.epoz_integration_allow_quotes:
            raise external_documents.PackageError("Интеграция или доступ к ЕПОЗ отключены")
        loaded = await s.scalar(select(CheckFile.id).where(CheckFile.run_id == run_id).limit(1))
        run.status = "running"
        run.progress = {"stage": "documents_loaded" if loaded else "documents_loading"}
    if not loaded:
        folder = service.run_dir(settings, run_id)
        await asyncio.to_thread(shutil.rmtree, folder, True)
        rows = await asyncio.to_thread(external_documents.fetch, settings, package, folder)
        async with sm() as s, s.begin():
            s.add_all(CheckFile(run_id=run_id, **row) for row in rows)
        await _progress(sm, run_id, job.id, stage="documents_loaded")
    await _process(job, settings, sm, run_id, True)


async def _classify(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    job: ClaimedJob,
    run_id: int,
    files: list[pkg.FileData],
) -> None:
    await _progress(sm, run_id, job.id, stage="classifying", done=0)
    records = []
    for i, fd in enumerate(files):
        async with sm() as s, s.begin():
            cf = await s.get(CheckFile, fd.id)
            meta = dict(cf.external_meta or {})
            if fd.parse_status == "done" and not fd.ok:
                fd.parse_status = cf.parse_status = "error"
                fd.parse_error = cf.parse_error = "Нет текста после распознавания"
            if "classification" in meta:
                decision = classification.Decision.model_validate(meta["classification"])
            else:
                role = detect_role(fd.text) if fd.ok else None
                if role or not settings.epoz_use_llm:
                    decision = classification.Decision(
                        role=role,
                        confidence=0.85 if role else 0,
                        reason="Признаки формы и заголовка" if role else "Роль не определена",
                        evidence=[fd.text[:200]] if role else [],
                    )
                else:
                    decision = await classification.classify(settings, fd)
                    if decision.confidence < 0.75:
                        decision.role = None
                meta["classification"] = decision.model_dump()
                cf.external_meta = meta
            fd.role = cf.role = decision.role or "other"
            fd.role_detected = cf.role_detected = decision.role
            fd.role_unresolved = decision.role is None
            records.append((meta.get("external_id", fd.id), decision))
        await _progress(sm, run_id, job.id, done=i + 1)
    if not files:
        raise external_documents.PackageError("Не удалось прочитать ни одного документа")
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if not run:
            return
        if run.params.get("workflow"):
            old = run.params.get("draft", {})
            draft = preparation.prepare(
                files,
                run.params["version"],
                old.get("docs"),
                old.get("basis", preparation.BASIS),
                links=old.get("matrix", {}).get("links"),
                fixes=old.get("matrix", {}).get("fixes"),
            )
            run.params = {
                **run.params,
                "draft": draft,
                "winner_name": None,
                "procurement_type": None,
                "procurement_basis": None,
            }
            run.status = "preparing"
            run.progress = {"stage": "preparing"}
            run.last_activity_at = datetime.now(UTC)
            return
        run.params = classification.resolve(run.params, records)
        for fd, (external_id, decision) in zip(files, records, strict=True):
            fd.is_winner = decision.role == "kp" and external_id == run.params["winner"]
            fd.extracted = extract_file(fd)
            for key, value in (
                ("supplier", decision.supplier_name),
                ("date", decision.document_date),
                ("number", decision.document_number),
            ):
                if value and not fd.extracted.get(key):
                    fd.extracted[key] = value
            await s.execute(
                update(CheckFile)
                .where(CheckFile.id == fd.id)
                .values(is_winner=fd.is_winner, extracted=fd.extracted)
            )


async def _process(
    job: ClaimedJob,
    settings: Settings,
    sm: async_sessionmaker[AsyncSession],
    run_id: int,
    external: bool,
) -> None:
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if run is None or run.status not in ("queued", "running"):
            return
        run.status = "running"
        workflow = run.params.get("workflow")
        run.started_at = datetime.now(UTC)
        file_ids = list(
            await s.scalars(
                select(CheckFile.id).where(CheckFile.run_id == run_id).order_by(CheckFile.ord)
            )
        )
        criteria = [
            c
            for c in await service.ensure_criteria(s, (run.params or {}).get("profile"))
            if c.enabled
        ]
        group = (run.params or {}).get("customer_group")
        run.progress = {
            "stage": "extracting" if external else "parse",
            "done": 0,
            "total": len(file_ids),
            "criteria_total": len(criteria),
        }
    t_start = time.perf_counter()

    # 1. Разбор файлов (текст, таблицы, OCR сканов)
    for i, fid in enumerate(file_ids):
        async with sm() as s, s.begin():
            run = await s.get(CheckRun, run_id)
            cf = await s.get(CheckFile, fid)
            if run is None or cf is None:
                return
            if (not external and not workflow) or cf.parse_status == "queued":
                await pkg.ingest_file(s, settings, run, cf)
                if external and cf.parse_status == "error":
                    cf.parse_error = "Ошибка чтения документа или OCR"
        if not await _progress(
            sm,
            run_id,
            job.id,
            stage="extracting" if external else "parse",
            done=i + 1,
            current=None,
        ):
            return

    # 2. Данные из документов и роль по содержимому
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if run is None:
            return
        files = await pkg.load_files(s, run)
        existing = set(
            await s.scalars(select(CheckResult.criterion_id).where(CheckResult.run_id == run_id))
        )
        if not external and not workflow:
            for fd in files:
                fd.role_detected = detect_role(fd.text) if fd.ok else None
                fd.extracted = extract_file(fd)
                await s.execute(
                    update(CheckFile)
                    .where(CheckFile.id == fd.id)
                    .values(role_detected=fd.role_detected, extracted=fd.extracted)
                )
    if workflow and run.params.get("approved") == run.params["version"]:
        draft = run.params["draft"]
        files = preparation.logical(files, draft["docs"], draft["selected"])
    elif workflow:
        await _classify(sm, settings, job, run_id, files)
        return
    elif external:
        await _classify(sm, settings, job, run_id, files)
    stage = "processing" if external else "criteria"
    if not await _progress(sm, run_id, job.id, stage=stage, done=len(existing)):
        return

    # 3. Критерии: каждый в своей транзакции, результат виден сразу
    for i, crit in enumerate(criteria):
        if crit.id in existing:
            continue
        rule = RULES.get(crit.code)
        t0 = time.perf_counter()
        async with sm() as s, s.begin():
            run = await s.get(CheckRun, run_id)
            if run is None or run.status == "cancelled":
                return
            ctx = Ctx(session=s, settings=settings, run=run, files=files, customer_group=group)
            try:
                if crit.code.startswith(PREFIX):
                    res = await evaluate(ctx, criterion_number(crit.code))
                    if workflow:
                        positions.contribute(ctx, res, criterion_number(crit.code))
                elif rule:
                    res = await rule(ctx)
                else:
                    res = Res("manual", "Для этого критерия ещё нет правила проверки")
            except Exception as exc:  # noqa: BLE001 — один критерий не должен ломать всю проверку
                if not external:
                    log.exception("проверка %s, критерий %s", run_id, crit.code)
                res = Res(
                    "manual",
                    "Не удалось проверить автоматически. Проверьте вручную."
                    if external
                    else f"Не удалось проверить автоматически ({type(exc).__name__}). Проверьте вручную.",
                )
            s.add(
                CheckResult(
                    run_id=run_id,
                    criterion_id=crit.id,
                    status=res.status,
                    summary=res.summary,
                    details={
                        "items": res.items,
                        "quotes": res.quotes,
                        "epoz": res.epoz,
                        "values": res.values,
                    },
                    model=res.model,
                    ms=res.ms or int((time.perf_counter() - t0) * 1000),
                )
            )
        if not await _progress(sm, run_id, job.id, stage=stage, done=i + 1, current=crit.title):
            return

    # 4. Итог
    async with sm() as s, s.begin():
        run = await s.get(CheckRun, run_id)
        if run is None:
            return
        counts = {
            "ok": 0,
            "fail": 0,
            "warn": 0,
            "manual": 0,
            "clarify": 0,
            "insufficient": 0,
            "not_required": 0,
        }
        for r in await s.scalars(select(CheckResult).where(CheckResult.run_id == run_id)):
            counts[r.status] = counts.get(r.status, 0) + 1
        run.summary = {**counts, "seconds": round(time.perf_counter() - t_start)}
        run.status = "done"
        run.finished_at = datetime.now(UTC)
        run.progress = {
            **(run.progress or {}),
            "stage": "completed" if external else "done",
            "current": None,
        }
        if external:
            run.last_activity_at = run.finished_at
        ed = await loader.get_active(s)
        run.epoz_edition_id = run.epoz_edition_id or (ed.id if ed else None)
