"""API проверки ЕПоЗ для пользователя: `/api/checks`.

Правила:
- нужно право `skill.epoz_check.use` и доступ к самому ЕПоЗ: результат цитирует его пункты, поэтому
  человеку без доступа к комплекту проверку запускать нельзя (иначе он прочитал бы закрытые пункты);
- проверку видит только её автор: чужая отдаёт 404, даже администратору;
- у пользователя одна текущая проверка: новая заменяет прежнюю (старые данные удаляются).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import shutil
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal
from uuid import uuid4

import pdfplumber
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, Json
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.filters import visible
from app.access.service import resolve_access
from app.auth import permissions as perms
from app.auth.deps import SessionDep, SettingsDep, client_ip, require_permission
from app.auth.rbac import Principal
from app.auth.service import write_audit
from app.ingest.files import EXTENSIONS, detect_type
from app.models import Document, DocumentFile
from epoz import loader
from epoz.checks import integration, pkg, preparation, runner, service
from epoz.checks.customer_data import PROFILE, criterion_number
from epoz.checks.export import build_report
from epoz.checks.roles import ROLES, guess_role
from epoz.models import CheckFile, CheckRun, EpozPart

router = APIRouter(prefix="/api/checks", tags=["проверка ЕПоЗ"])

CheckUser = Annotated[Principal, Depends(require_permission(perms.skill_permission("epoz_check")))]


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": key, "message": message})


async def _epoz_state(
    session: AsyncSession, principal: Principal, settings: Any
) -> tuple[bool, str | None]:
    """Можно ли запускать проверку: есть действующий ЕПоЗ и человеку открыт весь комплект."""
    ed = await loader.get_active(session)
    if ed is None:
        return False, "ЕПоЗ ещё не загружен: обратитесь к администратору"
    access = await resolve_access(session, principal, settings)
    doc_ids = list(
        await session.scalars(select(EpozPart.document_id).where(EpozPart.edition_id == ed.id))
    )
    seen = set(
        await session.scalars(select(Document.id).where(Document.id.in_(doc_ids), visible(access)))
    )
    if not seen or len(seen) < len(doc_ids):
        return (
            False,
            "У вас нет доступа к ЕПоЗ: обратитесь к администратору (доступ выдаётся группе)",
        )
    return True, None


async def _own_run(session: AsyncSession, principal: Principal, run_id: int) -> CheckRun:
    run = await session.get(CheckRun, run_id)
    if run is None or principal.user is None or run.user_id != principal.user.id:
        raise _err(
            404, "not_found", "Проверка не найдена"
        )  # чужая проверка неотличима от несуществующей
    return run


@router.get("/config")
async def config(
    principal: CheckUser, session: SessionDep, settings: SettingsDep
) -> dict[str, Any]:
    ready, reason = await _epoz_state(session, principal, settings)
    criteria = await service.ensure_criteria(session, PROFILE)
    await session.commit()
    return {
        "ready": ready,
        "reason": reason,
        "roles": [{"key": k, "label": v} for k, v in ROLES.items()],
        "criteria": [
            {
                "code": criterion_number(c.code),
                "block": c.block,
                "block_title": c.block_title,
                "title": c.title,
            }
            for c in criteria
            if c.enabled
        ],
        "customer_group": await service.customer_group(session),
        "limits": {
            "max_files": settings.check_max_files,
            "max_file_mb": settings.check_max_file_mb,
        },
        "guess": {},
    }


@router.post("/guess-roles")
async def guess_roles(_: CheckUser, names: Annotated[str, Form()]) -> dict[str, str]:
    """Роли по именам файлов (для формы: подсказка, пользователь может поменять)."""
    try:
        items = json.loads(names)
    except ValueError:
        raise _err(422, "bad_names", "Ожидается список имён файлов") from None
    return {str(n): guess_role(str(n)) for n in items[:100]}


@router.post("", status_code=status.HTTP_201_CREATED)
async def start_check(
    principal: CheckUser,
    session: SessionDep,
    settings: SettingsDep,
    request: Request,
    files: Annotated[list[UploadFile], File(description="Файлы пакета")],
    roles: Annotated[list[str] | None, Form(description="Роли для прежних клиентов")] = None,
    winner: Annotated[int, Form(description="Номер файла-победителя КП (с нуля) или -1")] = -1,
    procurement_type: Annotated[Literal["sole_supplier", "competitive"] | None, Form()] = None,
    winner_name: Annotated[str, Form(max_length=250)] = "",
    procurement_basis: Annotated[str, Form(max_length=250)] = "",
) -> dict[str, Any]:
    user = principal.user
    assert user is not None
    ready, reason = await _epoz_state(session, principal, settings)
    if not ready:
        raise _err(
            409 if "не загружен" in (reason or "") else 403,
            "epoz_unavailable",
            reason or "ЕПоЗ недоступен",
        )
    if not files or len(files) > settings.check_max_files:
        raise _err(422, "bad_files", f"Загрузите от 1 до {settings.check_max_files} файлов")
    if roles is None:
        roles = ["other"] * len(files) if PROFILE else []
    if len(roles) != len(files) or any(r not in ROLES for r in roles):
        raise _err(422, "bad_roles", "У каждого файла должна быть роль из списка")
    if winner != -1 and (not 0 <= winner < len(files) or roles[winner] != "kp"):
        raise _err(
            422,
            "bad_winner",
            "Победителем можно отметить только файл с ролью «Коммерческое предложение»",
        )

    from sqlalchemy import text

    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"), {"k": f"manual:{user.id}"}
    )
    key = request.headers.get("Idempotency-Key")
    request_id = integration.digest(key) if key else None
    if request_id:
        previous = await session.scalar(
            select(CheckRun).where(
                CheckRun.user_id == user.id,
                CheckRun.session_id == principal.session_id,
                CheckRun.params["request_id"].astext == request_id,
            )
        )
        if previous:
            return await service.serialize_run(session, previous)
    # Одна текущая проверка: прежние данные пользователя удаляются.
    prior = list(await session.scalars(select(CheckRun.id).where(CheckRun.user_id == user.id)))
    run = CheckRun(
        user_id=user.id,
        session_id=principal.session_id,
        status="queued",
        params={
            "customer_group": await service.customer_group(session),
            "profile": PROFILE,
            "request_id": request_id,
            "workflow": 1 if PROFILE else None,
            "version": 1,
            "procurement_type": procurement_type,
            "procurement_basis": procurement_basis.strip() or None,
            "winner_name": winner_name.strip() or None,
        },
        epoz_edition_id=(await loader.get_active(session)).id,  # type: ignore[union-attr]
    )
    session.add(run)
    await session.flush()
    folder = service.run_dir(settings, run.id)
    folder.mkdir(parents=True, exist_ok=True)
    limit = settings.check_max_file_mb * 1024 * 1024
    seen = set()
    try:
        for i, (f, role) in enumerate(zip(files, roles, strict=True)):
            name = (f.filename or f"file{i}").replace("/", "_").replace("\\", "_")[:500]
            tmp = folder / f"{i}.part"
            hasher = hashlib.sha256()
            size = 0
            with tmp.open("wb") as out:
                while chunk := await f.read(1 << 16):
                    size += len(chunk)
                    if size > limit:
                        raise _err(
                            413,
                            "too_large",
                            f"Файл «{name}» больше {settings.check_max_file_mb} МБ",
                        )
                    hasher.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise _err(422, "empty", f"Файл «{name}» пустой")
            digest = hasher.digest()
            if digest in seen:
                raise _err(409, "duplicate", "Повтор файла в пакете")
            seen.add(digest)
            kind = detect_type(tmp)
            if kind is None:
                raise _err(
                    422,
                    "bad_type",
                    f"Файл «{name}»: поддерживаются PDF, DOCX, DOC и сканы TIFF, PNG, JPEG",
                )
            path = folder / f"{i}.{EXTENSIONS[kind]}"
            tmp.rename(path)
            session.add(
                CheckFile(
                    run_id=run.id,
                    ord=i,
                    name=name,
                    path=str(path),
                    size=size,
                    role="other" if PROFILE else role,
                    external_meta={"manual": True} if PROFILE else None,
                    is_winner=(i == winner and not PROFILE),
                )
            )
    except BaseException:
        await session.rollback()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    for previous_id in prior:
        await service.delete_run(session, settings, previous_id)
    await write_audit(
        session,
        "epoz.check_start",
        actor=user,
        target_type="check_run",
        target_id=run.id,
        details={
            "files": len(files),
            "roles": roles,
        },  # только метаданные: ни имён файлов, ни содержимого
        ip=client_ip(request),
    )
    await runner.enqueue_run(session, run.id)
    await session.commit()
    return await service.serialize_run(session, run)


@router.get("/current")
async def current(principal: CheckUser, session: SessionDep) -> dict[str, Any]:
    """Последняя проверка пользователя (или null). Обращение продлевает её жизнь."""
    user = principal.user
    assert user is not None
    run = await session.scalar(
        select(CheckRun)
        .where(CheckRun.user_id == user.id)
        .order_by(CheckRun.created_at.desc())
        .limit(1)
    )
    if run is None:
        return {"run": None}
    await service.touch(session, run.id)
    data = await service.serialize_run(session, run)
    await session.commit()
    return {"run": data}


@router.get("/{run_id}")
async def get_run(run_id: int, principal: CheckUser, session: SessionDep) -> dict[str, Any]:
    run = await _own_run(session, principal, run_id)
    await service.touch(session, run.id)
    data = await service.serialize_run(session, run)
    await session.commit()
    return data


@router.get("/{run_id}/report.xlsx")
async def download_report(run_id: int, principal: CheckUser, session: SessionDep) -> Response:
    run = await _own_run(session, principal, run_id)
    if run.session_id != principal.session_id:
        raise _err(404, "not_found", "Отчёт не найден")
    return await _report(run, session)


@integration.router.get("/runs/{run_id}/report.xlsx")
async def external_download_report(run: integration.RunDep, session: SessionDep) -> Response:
    return await _report(run, session)


async def _report(run: CheckRun, session: SessionDep) -> Response:
    if run.params.get("workflow") and run.status != "done":
        raise _err(409, "report", "Отчёт ещё не готов")
    data = await service.serialize_run(session, run)
    await service.touch(session, run.id)
    await session.commit()
    return Response(
        await asyncio.to_thread(build_report, data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="epoz-{run.id}.xlsx"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{run_id}/files/{file_id}/text")
async def preview_file(
    run_id: int, file_id: int, principal: CheckUser, session: SessionDep, response: Response
) -> dict[str, str]:
    run = await _own_run(session, principal, run_id)
    if run.session_id != principal.session_id:
        raise _err(404, "not_found", "Файл проверки не найден")
    return await _text(run, file_id, session, response)


@integration.router.get("/runs/{run_id}/files/{file_id}/text")
async def external_preview_file(
    run: integration.RunDep, file_id: int, session: SessionDep, response: Response
) -> dict[str, str]:
    return await _text(run, file_id, session, response)


async def _text(
    run: CheckRun, file_id: int, session: SessionDep, response: Response
) -> dict[str, str]:
    file = await session.get(CheckFile, file_id)
    if file is None or file.run_id != run.id:
        raise _err(404, "not_found", "Файл проверки не найден")
    text = await session.scalar(
        select(DocumentFile.text)
        .join(Document, DocumentFile.document_id == Document.id)
        .where(Document.id == file.document_id, Document.check_run_id == run.id)
    )
    await service.touch(session, run.id)
    await session.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {"text": text or ""}


@router.get("/{run_id}/files/{file_id}")
async def download_file(
    run_id: int, file_id: int, principal: CheckUser, session: SessionDep, settings: SettingsDep
) -> FileResponse:
    run = await _own_run(session, principal, run_id)
    if run.session_id != principal.session_id:
        raise _err(404, "not_found", "Файл проверки не найден")
    return await _file(run, file_id, session, settings)


@integration.router.get("/runs/{run_id}/files/{file_id}")
async def external_download_file(
    run: integration.RunDep, file_id: int, session: SessionDep, settings: SettingsDep
) -> FileResponse:
    return await _file(run, file_id, session, settings)


async def _file(
    run: CheckRun, file_id: int, session: SessionDep, settings: SettingsDep
) -> FileResponse:
    file = await session.get(CheckFile, file_id)
    if file is None or file.run_id != run.id:
        raise _err(404, "not_found", "Файл проверки не найден")
    path = Path(file.path)
    if path.parent != service.run_dir(settings, run.id) or not await asyncio.to_thread(
        path.is_file
    ):
        raise _err(404, "not_found", "Файл проверки не найден")
    return FileResponse(path, filename=file.name, headers={"Cache-Control": "private, no-store"})


_pdf_render_lock = Lock()


@lru_cache(maxsize=32)
def _preview_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(Path(__file__).parent.parent / "assets" / "DejaVuSans.ttf"), size)


def _fill_missing_cyrillic(page: Any, image: Any) -> None:
    canvas = image.annotated
    x_offset, y_offset = image.bbox[:2]
    grayscale = canvas.convert("L")
    for char in page.chars:
        value = char["text"]
        if not re.fullmatch(r"[а-яёА-ЯЁ]", value):
            continue
        x0, x1 = (round((char[key] - x_offset) * image.scale) for key in ("x0", "x1"))
        y0, y1 = (round((char[key] - y_offset) * image.scale) for key in ("top", "bottom"))
        if (
            x0 < 0
            or y0 < 0
            or x1 > canvas.width
            or y1 > canvas.height
            or x1 - x0 < 3
            or y1 - y0 < 4
        ):
            continue
        # The PDF can carry Unicode text even when the viewer cannot paint the font.
        # Test inside the glyph box to exclude cell borders and underlines.
        if grayscale.crop((x0 + 1, y0 + 1, x1 - 1, y1 - 1)).getextrema()[0] < 225:
            continue
        font = _preview_font(max(5, min(160, y1 - y0)))
        left, top, right, bottom = font.getbbox(value)
        mask = Image.new("L", (right - left, bottom - top))
        ImageDraw.Draw(mask).text((-left, -top), value, font=font, fill=255)
        width, height = min(right - left, x1 - x0), min(bottom - top, y1 - y0)
        if width and height:
            mask = mask.resize((width, height), Image.Resampling.LANCZOS)
            canvas.paste((25, 25, 25), (x0, y1 - height - min(1, y1 - y0 - height)), mask)


def _render_pdf_page(path: Path, number: int, quote: str) -> dict[str, Any]:
    with _pdf_render_lock, pdfplumber.open(path) as pdf:
        if number > len(pdf.pages):
            raise _err(404, "not_found", "Страница PDF не найдена")
        page = pdf.pages[number - 1]
        if not page.width or not page.height:
            raise _err(422, "pdf_preview_failed", "Некорректный размер страницы PDF")
        image = page.to_image(width=max(1, min(1100, round(1650 * page.width / page.height))))
        # OCR text can be invisible on purpose when a scanned sheet is the visual source.
        if not any(
            img["width"] * img["height"] >= page.width * page.height * 0.8 for img in page.images
        ):
            _fill_missing_cyrillic(page, image)
        words = page.extract_words()
        needle = re.sub(r"\s*\|\s*", " ", quote.casefold()).split()
        tokens = [word["text"].casefold() for word in words]
        matches = [
            i
            for i in range(len(words) - len(needle) + 1)
            if needle and tokens[i : i + len(needle)] == needle
        ]
        if len(matches) == 1:
            for word in words[matches[0] : matches[0] + len(needle)]:
                image.draw_line(
                    [(word["x0"], word["bottom"]), (word["x1"], word["bottom"])],
                    stroke="#a87522",
                    stroke_width=2,
                )
        result = io.BytesIO()
        image.save(result, format="PNG")
        return {
            "image": base64.b64encode(result.getvalue()).decode("ascii"),
            "highlighted": len(matches) == 1,
        }


@router.post("/{run_id}/files/{file_id}/page/{number}")
async def preview_pdf_page(
    run_id: int,
    file_id: int,
    number: int,
    principal: CheckUser,
    session: SessionDep,
    settings: SettingsDep,
    response: Response,
    quote: Annotated[str, Body(embed=True, max_length=4000)] = "",
) -> dict[str, Any]:
    run = await _own_run(session, principal, run_id)
    if run.session_id != principal.session_id:
        raise _err(404, "not_found", "Файл проверки не найден")
    return await _page(run, file_id, number, session, settings, response, quote)


@integration.router.post("/runs/{run_id}/files/{file_id}/page/{number}")
async def external_preview_pdf_page(
    run: integration.RunDep,
    file_id: int,
    number: int,
    session: SessionDep,
    settings: SettingsDep,
    response: Response,
    quote: Annotated[str, Body(embed=True, max_length=4000)] = "",
) -> dict[str, Any]:
    return await _page(run, file_id, number, session, settings, response, quote)


async def _page(
    run: CheckRun,
    file_id: int,
    number: int,
    session: SessionDep,
    settings: SettingsDep,
    response: Response,
    quote: Annotated[str, Body(embed=True, max_length=4000)] = "",
) -> dict[str, Any]:
    original = await _file(run, file_id, session, settings)
    path = Path(original.path)
    if path.suffix.casefold() != ".pdf" or number < 1:
        raise _err(404, "not_found", "Страница PDF не найдена")
    try:
        data = await asyncio.to_thread(_render_pdf_page, path, number, quote)
    except HTTPException:
        raise
    except Exception as exc:
        raise _err(422, "pdf_preview_failed", "Не удалось показать страницу PDF") from exc
    response.headers["Cache-Control"] = "private, no-store"
    return data


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_run(
    run_id: int, principal: CheckUser, session: SessionDep, settings: SettingsDep
) -> None:
    """Кнопка «Очистить»: стирает проверку, документы пакета и загруженные файлы."""
    run = await _own_run(session, principal, run_id)
    await service.delete_run(session, settings, run.id)
    await session.commit()


class Segment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: int
    start: int = Field(ge=0)
    role: str | None = None
    inn: str = ""
    reviewed: bool = False


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["save", "start", "delete", "upload"]
    version: int
    docs: list[Segment] | None = None
    basis: Literal["6.6.2(39)", "other"] = "6.6.2(39)"
    selected: str = Field("", max_length=12)
    remove: int | None = None
    sets: list[list[str]] = Field(default_factory=list)
    links: dict[str, str] = Field(default_factory=dict)
    fixes: dict[str, dict[str, str]] = Field(default_factory=dict)


@router.post("/{run_id}/prepare")
async def manual_prepare(
    run_id: int,
    principal: CheckUser,
    session: SessionDep,
    settings: SettingsDep,
    change: Annotated[Json[Change], Form()],
    upload: UploadFile | None = None,
):
    run = await _own_run(session, principal, run_id)
    if (
        run.session_id != principal.session_id
        or not (await _epoz_state(session, principal, settings))[0]
    ):
        raise _err(403, "access", "Нет доступа к проверке")
    return await _change(run, session, settings, change, upload)


@integration.router.post("/runs/{run_id}/prepare")
async def external_prepare(
    run: integration.RunDep,
    session: SessionDep,
    settings: SettingsDep,
    change: Annotated[Json[Change], Form()],
    upload: UploadFile | None = None,
):
    return await _change(run, session, settings, change, upload)


async def _change(run, session, settings, change, upload):
    locked = await session.scalar(
        select(CheckRun)
        .where(CheckRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not locked:
        raise _err(404, "not_found", "Проверка удалена")
    params = run.params
    if run.status != "preparing" or params.get("version") != change.version:
        raise _err(409, "stale", "Версия пакета изменилась. Обновите страницу.")
    draft = params["draft"]
    version = change.version + 1
    rows = list(await session.scalars(select(CheckFile).where(CheckFile.run_id == run.id)))
    pending = None
    if change.action == "upload":
        if not upload or len(rows) >= settings.check_max_files:
            raise _err(422, "limit", "Проверьте количество файлов")
        limit = settings.check_max_file_mb * 1024**2
        data = await upload.read(limit + 1)
        if (
            not data
            or len(data) > limit
            or sum(f.size for f in rows) + len(data) > settings.epoz_integration_max_mb * 1024**2
        ):
            raise _err(413, "limit", "Проверьте размер файла или пакета")
        for f in rows:
            if (
                f.size == len(data)
                and await asyncio.to_thread(Path(f.path).is_file)
                and await asyncio.to_thread(Path(f.path).read_bytes) == data
            ):
                raise _err(409, "duplicate", "Файл уже есть в пакете")
        folder = service.run_dir(settings, run.id)
        path = folder / (uuid4().hex + ".part")
        try:
            path.write_bytes(data)
            kind = detect_type(path)
            if not kind:
                raise _err(422, "type", "Формат файла не поддерживается")
            path = path.rename(path.with_suffix("." + EXTENSIONS[kind]))
            session.add(
                CheckFile(
                    run_id=run.id,
                    ord=max((f.ord for f in rows), default=-1) + 1,
                    name=re.split(r"[/\\]", upload.filename or "file")[-1][:470],
                    path=str(path),
                    size=len(data),
                    role="other",
                    external_meta={"format": kind, "manual": True},
                )
            )
            run.params = {**params, "version": version}
            run.status = "queued"
            run.progress = {"stage": "queued"}
            await runner.enqueue_run(session, run.id)
            await session.commit()
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {"version": version}
    if change.action == "delete":
        row = next((f for f in rows if f.id == change.remove), None)
        if not row or not (row.external_meta or {}).get("manual"):
            raise _err(403, "immutable", "Удалять можно только собственные дополнительные файлы")
        pending = Path(row.path)
        if row.document_id:
            await session.execute(
                delete(Document).where(
                    Document.id == row.document_id, Document.check_run_id == run.id
                )
            )
        await session.delete(row)
        await session.flush()
        edits = [d for d in draft["docs"] if d["file"] != row.id]
        change.selected = ""
        change.basis = draft["basis"]
        change.sets = []
        change.links = {}
        change.fixes = {
            k: v for k, v in draft["matrix"]["fixes"].items() if not k.startswith(str(row.id) + ":")
        }
    else:
        if (
            not change.docs
            or {d.file for d in change.docs} != {r.id for r in rows}
            or any(d.role and d.role not in preparation.LABELS for d in change.docs)
        ):
            raise _err(422, "segments", "Укажите фрагменты всех файлов и роли из справочника")
        edits = [d.model_dump() for d in change.docs]
    files = await pkg.load_files(session, run)
    try:
        draft = await asyncio.to_thread(
            preparation.prepare,
            files,
            version,
            edits,
            change.basis,
            change.selected,
            change.links,
            change.fixes,
            change.sets,
        )
    except ValueError as exc:
        raise _err(422, "segments", str(exc)) from None
    run.params = {**params, "version": version, "draft": draft}
    if change.action == "start":
        if draft["errors"] or not draft["selected"]:
            raise _err(422, "scope", " ".join(draft["errors"]) or "Подтвердите поставщика")
        run.params = {
            **run.params,
            "approved": version,
            "winner_name": draft["suppliers"][draft["selected"]] or draft["selected"],
            "procurement_type": "sole_supplier",
            "procurement_basis": draft["basis"],
        }
        run.status = "queued"
        run.progress = {"stage": "queued"}
        await runner.enqueue_run(session, run.id)
    await service.touch(session, run.id)
    await session.commit()
    if pending:
        pending.unlink(missing_ok=True)
    return {"version": version}
