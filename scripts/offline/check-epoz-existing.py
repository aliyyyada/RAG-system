"""Read-only preflight inside the packaged backend image."""

import asyncio
import json
from urllib.request import ProxyHandler, build_opener

from app.config import get_settings
from app.db import dispose_engine, get_engine
from sqlalchemy import text


async def check():
    cfg = get_settings()
    try:
        async with get_engine().connect() as conn:
            version = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            print("PostgreSQL schema", version)
            if version not in ("0014", "0015"):
                raise SystemExit("Expected schema 0014 or 0015")
            if not await conn.scalar(
                text("SELECT 1 FROM pg_extension WHERE extname='vector'")
            ):
                raise SystemExit("pgvector extension missing")
    finally:
        await dispose_engine()
    opener = build_opener(ProxyHandler({}))
    with opener.open(cfg.ollama_url.rstrip("/") + "/api/tags", timeout=10) as response:
        names = {m["name"] for m in json.load(response)["models"]}
    print("Ollama", sorted(names))
    required = {cfg.llm_model, cfg.embedding_model}
    if cfg.epoz_use_llm and cfg.epoz_customer_use_llm:
        required.add(cfg.epoz_customer_llm_model)
    missing = {
        name for name in required if name not in names and name + ":latest" not in names
    }
    if missing:
        raise SystemExit("Models missing: " + ", ".join(sorted(missing)))


if __name__ == "__main__":
    try:
        asyncio.run(check())
    except Exception as exc:  # noqa: BLE001 - never echo a connection string
        raise SystemExit(
            "PostgreSQL/Ollama preflight failed: " + type(exc).__name__
        ) from None
