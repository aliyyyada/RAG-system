"""Экспорт отчёта закупочного пакета в Excel."""

from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

STATUSES = {
    "ok": "Соответствует",
    "fail": "Не соответствует",
    "warn": "Требует внимания",
    "manual": "Ручная проверка",
    "clarify": "Запросить уточнение",
    "insufficient": "Недостаточно данных",
    "not_required": "Не требуется",
}


def build_report(run: dict[str, Any]) -> bytes:
    book = Workbook(write_only=True)
    report = book.create_sheet("Проверка")
    sources = book.create_sheet("Доказательства")

    wrap = Alignment(vertical="top", wrap_text=True)
    heading = Font(color="FFFFFF", bold=True)
    fill = PatternFill("solid", fgColor="334155")

    def append(sheet: Any, values: tuple[Any, ...], *, header: bool = False) -> None:
        cells = []
        for value in values:
            cell = WriteOnlyCell(
                sheet, ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value
            )
            cell.alignment = wrap
            if header:
                cell.font = heading
                cell.fill = fill
            if isinstance(value, str):
                # Документы могут содержать строки, похожие на формулы Excel.
                cell.data_type = "s"
            cells.append(cell)
        sheet.append(cells)

    for sheet in (report, sources):
        sheet.freeze_panes = "C2"
        for col, width in {"A": 12, "B": 36, "C": 24, "D": 50, "E": 65, "F": 65, "G": 65}.items():
            sheet.column_dimensions[col].width = width

    append(
        report,
        ("Пункт", "Критерий", "Статус", "Проверка", "Вывод", "Требование", "Источники требований"),
        header=True,
    )
    append(sources, ("Пункт", "Документ", "Страница", "Раздел и пункт", "Цитата"), header=True)
    count = 1
    if run.get("incomplete"):
        for file in run["files"]:
            if file["parse_error"] or not file["role_detected"]:
                append(
                    report,
                    (
                        "",
                        file["name"],
                        "Неполный пакет",
                        "",
                        file["parse_error"] or "Не определена роль",
                    ),
                )
                count += 1
    source_count = 1
    for result in run["results"]:
        code, title = result["code"], result["title"]
        requirement = "\n".join(
            f"{ref['part_title']}, {ref['label']}: {ref['text']}" for ref in result["epoz"]
        )
        append(
            report,
            (
                code,
                title,
                STATUSES.get(result["status"], "Ожидает проверки"),
                "",
                result["summary"],
                result["description"],
                requirement,
            ),
        )
        count += 1
        quotes = [*result["quotes"]]
        for item in result["items"]:
            append(
                report,
                (
                    code,
                    title,
                    STATUSES.get(item["status"], ""),
                    item["label"],
                    item.get("note", ""),
                    result["description"],
                    requirement,
                ),
            )
            count += 1
            if item.get("quote") and item["quote"] not in quotes:
                quotes.append(item["quote"])
        for quote in quotes:
            location = ", ".join(filter(None, (quote.get("section"), quote.get("point"))))
            append(sources, (code, quote["file"], quote.get("page"), location, quote["text"]))
            source_count += 1
        for file in result["values"].get("available_files", []) or []:
            append(
                sources,
                (
                    code,
                    file["file"],
                    None,
                    "Файл, доступный при проверке",
                    "Прочитан" if file["parse_status"] == "done" else "Не прочитан",
                ),
            )
            source_count += 1
    report.auto_filter.ref = f"A1:G{count}"
    sources.auto_filter.ref = f"A1:E{source_count}"
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
