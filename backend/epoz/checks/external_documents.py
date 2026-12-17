"""Синхронный адаптер АРМ. Вызывается из отдельного потока."""

import re
import shutil
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from app.config import Settings
from app.ingest.files import EXTENSIONS, detect_type

CALL = """SET NOCOUNT ON;
DECLARE @rc int;
EXEC @rc = [dbo].[pr_ИИ - Документы - Арм Договор - Заявка на закупку ТМЦ] @id_zakup = ?;
SELECT @rc AS epoz_return_code;"""


class PackageError(Exception):
    """Только сообщения, безопасные для пользователя."""


def read_sets(cursor: Any, package: int, folder: Path, cfg: Settings) -> list[dict[str, Any]]:
    files = []
    total = 0
    code = None
    seen_ids: set[int] = set()
    while True:
        columns = [c[0].lower() for c in cursor.description or ()]
        if columns == ["epoz_return_code"]:
            code = cursor.fetchone()[0]
        elif {"id", "binaryfile"} <= set(columns):
            while (row := cursor.fetchone()) is not None:
                if len(files) >= cfg.check_max_files:
                    raise PackageError("Слишком много документов в пакете")
                data = dict(zip(columns, row, strict=True))
                if "id_dokum" in data and str(data["id_dokum"]) != str(package):
                    raise PackageError("Получен документ другого пакета")
                external_id = int(data["id"])
                if external_id in seen_ids:
                    raise PackageError("Повторяющийся идентификатор документа")
                seen_ids.add(external_id)
                blob = data["binaryfile"]
                if not isinstance(blob, (bytes, bytearray, memoryview)):
                    blob = b""
                size = len(blob)
                total += size
                if size > cfg.check_max_file_mb * 1024**2:
                    raise PackageError("Превышен размер файла")
                if total > cfg.epoz_integration_max_mb * 1024**2:
                    raise PackageError("Превышен размер пакета")
                i = len(files)
                name = re.split(r"[/\\]", str(data.get("filename") or ""))[-1]
                name = re.sub(r"[\x00-\x1f:]", "_", name).strip(". ")[:470] or f"file-{i}"
                temp = folder / f"{i}.part"
                temp.write_bytes(blob)
                kind = detect_type(temp)
                error = None
                if kind:
                    path = temp.with_suffix("." + EXTENSIONS[kind])
                    temp.replace(path)
                else:
                    temp.unlink()
                    path = temp.with_suffix(".invalid")
                    error = "Формат не поддерживается или файл повреждён" if size else "Пустой файл"
                files.append(
                    dict(
                        name=name,
                        size=size,
                        path=str(path),
                        parse_error=error,
                        parse_status="error" if error else "queued",
                        ord=i,
                        role="other",
                        external_meta={
                            "external_id": external_id,
                            "format": kind,
                            **{
                                k: str(data[k])
                                for k in ("id_arhivefile", "id_tipfile", "id_dokum")
                                if data.get(k) is not None
                            },
                        },
                    )
                )
                del data, row, blob
        if not cursor.nextset():
            break
    if code != 0:
        raise PackageError("Процедура не подтвердила успешную выдачу пакета")
    if not files:
        raise PackageError("Пакет не найден или не содержит документов")
    return files


def fetch(cfg: Settings, package: int, folder: Path) -> list[dict[str, Any]]:
    folder.mkdir(parents=True, exist_ok=True)
    try:
        import pyodbc

        with closing(
            pyodbc.connect(
                cfg.epoz_mssql_connection_string.get_secret_value(),
                timeout=cfg.epoz_mssql_connect_timeout,
                autocommit=True,
            )
        ) as conn:
            conn.timeout = cfg.epoz_mssql_query_timeout
            with closing(conn.cursor()) as cursor:
                cursor.execute(CALL, package)
                return read_sets(cursor, package, folder, cfg)
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, PackageError):
            raise
        if isinstance(exc, ImportError) or (
            exc.args and exc.args[0] in ("IM002", "IM003", "01000")
        ):
            raise PackageError("Проверьте установку Microsoft ODBC Driver 18") from None
        if exc.args and exc.args[0] in ("HYT00", "HYT01", "S1T00"):
            raise PackageError("Истекло время ожидания MS SQL") from None
        raise PackageError("Не удалось получить документы из MS SQL") from None


def inspect_package(cfg: Settings, package: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        files = fetch(cfg, package, Path(folder))
        return {
            "package_id": package,
            "documents_count": len(files),
            "documents": [
                {
                    "external_id": f["external_meta"]["external_id"],
                    "filename": f["name"],
                    "size": f["size"],
                    "error": f["parse_error"],
                }
                for f in files
            ],
        }
