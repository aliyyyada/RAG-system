"""Два независимых способа доступа: сервер АРМ и браузер одной проверки."""

import asyncio
import hashlib
import secrets
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from app.auth.deps import SessionDep, SettingsDep
from epoz import loader
from epoz.checks import external_documents, runner, service
from epoz.checks.customer_data import PROFILE
from epoz.models import CheckRun, EpozPart

PREFIX = "/api/checks/integration"
router = APIRouter(prefix=PREFIX)
COOKIE = "epoz_access"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def error(status: int, message: str) -> HTTPException:
    return HTTPException(status, {"code": "integration", "message": message})


def enabled(cfg: SettingsDep) -> None:
    if not cfg.epoz_integration_enabled:
        raise error(403, "Интеграция отключена")


def allow_quotes(cfg: SettingsDep) -> None:
    enabled(cfg)
    if not cfg.epoz_integration_allow_quotes:
        raise error(403, "Доступ к цитатам ЕПОЗ не разрешён")


async def throttle(session: SessionDep, bucket: str, limit: int) -> None:
    hits = await session.scalar(
        text("""INSERT INTO check_rate VALUES
        (:bucket, floor(extract(epoch from now())/60), 1)
        ON CONFLICT (bucket) DO UPDATE SET minute=excluded.minute,
        hits=CASE WHEN check_rate.minute=excluded.minute THEN check_rate.hits+1 ELSE 1 END
        RETURNING hits"""),
        {"bucket": bucket},
    )
    await session.commit()
    if hits > limit:
        raise error(429, "Слишком много запросов, повторите через минуту")


async def authorize(request: Request, cfg: SettingsDep, session: SessionDep) -> None:
    enabled(cfg)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    expected = cfg.epoz_integration_token.get_secret_value()
    if (
        not expected
        or scheme.lower() != "bearer"
        or not secrets.compare_digest(token.encode(), expected.encode())
    ):
        await throttle(session, "invalid", 120)
        raise error(401, "Неверный токен интеграции")
    await throttle(session, "server", 60)
    if not cfg.epoz_mssql_connection_string.get_secret_value():
        raise error(503, "Подключение к MS SQL не настроено")


class Launch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    package_id: int = Field(strict=True, gt=0, le=2147483647)
    external_user_id: str | None = Field(None, max_length=200)
    procurement_type: Literal["sole_supplier", "competitive"] | None = None
    procurement_basis: str | None = Field(None, max_length=1000)
    winner_name: str | None = Field(None, max_length=300)
    supplier_inn: str | None = Field(None, pattern=r"^(?:[0-9]{10}|[0-9]{12})$")
    amount_hint: str | None = Field(None, pattern=r"^[0-9]{1,14}([.,][0-9]{1,2})?$")
    winner: int | None = Field(None, strict=True, gt=0)


@router.post("/launch", status_code=202, dependencies=[Depends(authorize)])
async def launch(
    body: Launch,
    session: SessionDep,
    cfg: SettingsDep,
    response: Response,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=200)] = None,
) -> dict:
    allow_quotes(cfg)
    origin = cfg.epoz_integration_public_url.rstrip("/")
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.path
        or url.query
        or url.fragment
    ):
        raise error(503, "Не настроен публичный HTTPS-адрес ЕПОЗ")
    ed = await loader.get_active(session)
    if not ed or not await session.scalar(
        select(EpozPart.document_id).where(EpozPart.edition_id == ed.id).limit(1)
    ):
        raise error(409, "Нет действующей редакции ЕПОЗ")
    run = None
    key = digest(idempotency_key) if idempotency_key else None
    signature = digest(
        body.model_dump_json(
            exclude={k for k in ("supplier_inn", "amount_hint") if getattr(body, k) is None}
        )
    )
    if key:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"), {"k": key}
        )
        run = await session.scalar(select(CheckRun).where(CheckRun.request_key == key))
        if run and run.params["signature"] != signature:
            raise error(409, "Ключ повтора уже использован для другого запроса")
    if run is None:
        run = CheckRun(
            package_id=body.package_id,
            request_key=key,
            status="queued",
            epoz_edition_id=ed.id,
            progress={"stage": "queued"},
            params={
                **body.model_dump(exclude={"package_id"}),
                "profile": PROFILE,
                "workflow": 1,
                "version": 1,
                "customer_group": await service.customer_group(session),
                "signature": signature,
            },
        )
        session.add(run)
        await session.flush()
        await runner.enqueue_run(session, run.id)
    ticket = secrets.token_urlsafe(32)
    await session.execute(
        text("""INSERT INTO check_access VALUES
        (:hash,:id,true,now()+make_interval(secs=>:ttl))"""),
        {"hash": digest(ticket), "id": run.id, "ttl": cfg.epoz_integration_ticket_ttl_seconds},
    )
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return {
        "package_id": body.package_id,
        "run_id": run.id,
        "status": run.status,
        "url": f"{origin}/epoz/integration/open#ticket={ticket}",
    }


class Ticket(BaseModel):
    ticket: str = Field(max_length=128)


@router.post("/exchange")
async def exchange(body: Ticket, session: SessionDep, cfg: SettingsDep, response: Response) -> dict:
    allow_quotes(cfg)
    await throttle(session, "exchange", 240)
    run_id = await session.scalar(
        text("""DELETE FROM check_access WHERE digest=:hash AND ticket
        AND expires_at>now() RETURNING run_id"""),
        {"hash": digest(body.ticket)},
    )
    if not run_id:
        raise error(401, "Ссылка истекла или уже использована. Запросите новую в АРМ.")
    secret = secrets.token_urlsafe(32)
    ttl = cfg.epoz_integration_session_ttl_seconds
    await session.execute(
        text("""INSERT INTO check_access VALUES
        (:hash,:id,false,now()+make_interval(secs=>:ttl))"""),
        {"hash": digest(secret), "id": run_id, "ttl": ttl},
    )
    await session.commit()
    response.set_cookie(
        COOKIE,
        secret,
        secure=True,
        httponly=True,
        samesite="strict",
        path=f"{PREFIX}/runs/{run_id}",
        max_age=ttl,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"run_id": run_id}


async def authorized_run(
    run_id: int, request: Request, session: SessionDep, cfg: SettingsDep
) -> CheckRun:
    allow_quotes(cfg)
    valid = await session.scalar(
        text("""SELECT 1 FROM check_access WHERE run_id=:id
        AND digest=:hash AND NOT ticket AND expires_at>now()"""),
        {"id": run_id, "hash": digest(request.cookies.get(COOKIE, ""))},
    )
    run = await session.get(CheckRun, run_id) if valid else None
    if not run or run.package_id is None:
        raise error(404, "Нет доступа к проверке или сессия истекла")
    return run


RunDep = Annotated[CheckRun, Depends(authorized_run)]


@router.get("/runs/{run_id}")
async def status(run: RunDep, session: SessionDep, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    data = await service.serialize_run(session, run)
    await session.commit()
    return data


@router.post("/packages/{package_id}/inspect", dependencies=[Depends(authorize)])
async def inspect(
    response: Response,
    package_id: Annotated[int, Path(gt=0, le=2147483647)],
    cfg: SettingsDep,
    session: SessionDep,
) -> dict:
    if not cfg.epoz_integration_inspect:
        raise error(403, "Диагностика отключена")
    await throttle(session, "inspect", 5)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.to_thread(external_documents.inspect_package, cfg, package_id)
    except external_documents.PackageError as exc:
        raise error(502, str(exc)) from None
