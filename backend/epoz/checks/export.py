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
    "warn": "Недостаточно данных",
    "manual": "Недостаточно данных",
    "clarify": "Недостаточно данных",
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
        requirement = "\n".join(f"{ref['part_title']}, п. {ref['label']}" for ref in result["epoz"])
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
    draft = run.get("params", {}).get("draft")
    if draft:
        matrix = draft["matrix"]
        docs = {d["id"]: d for d in draft["docs"]}
        files = {f["id"]: f["name"] for f in run["files"]}

        def document(doc_id):
            d = docs[doc_id]
            return f"{files[d['file']]} · стр. {d['page']}"

        def row_name(key):
            if not key:
                return ""
            row = matrix["items"][key]
            values = row["values"]
            return f"{document(row['doc'])} · строка {values.get('number', row['row'])} · {values.get('name', '')}"

        sheet = book.create_sheet("Позиции")
        sheet.freeze_panes = "B2"
        append(
            sheet,
            (
                "Позиция",
                "Документ",
                "Страница",
                "Таблица",
                "Строка",
                "Значения",
                "Исходные значения до ручной правки",
                "Цитата",
            ),
            header=True,
        )
        for rid, row in matrix["items"].items():
            src = row["source"]

            def describe(values, labels=matrix["labels"]):
                return "\n".join(f"{labels.get(k, k)} — {v}" for k, v in values.items())

            append(
                sheet,
                (
                    row_name(rid),
                    src["file"],
                    src["page"],
                    row["table"],
                    row["row"],
                    describe(row["values"]),
                    describe(row["original"]),
                    src["text"],
                ),
            )
        links = book.create_sheet("Сопоставление")
        append(links, ("Позиция", "Документ", "Строка", "Связь", "Расхождения"), header=True)
        for line in matrix["comparisons"]:
            append(
                links,
                (
                    row_name(line["base"]),
                    document(line["doc"]),
                    ", ".join(map(row_name, line["group"]))
                    if line.get("group")
                    else row_name(line["item"]),
                    "Вручную" if line["manual"] else "Автоматически",
                    line["issue"] or describe(line["diff"]),
                ),
            )
        review = book.create_sheet("Подготовка")
        append(
            review,
            ("№", "Файл", "Страницы", "Роль", "Подтверждена", "ИНН", "OCR сверен", "Суммы и НДС"),
            header=True,
        )
        for ordinal, d in enumerate(draft["docs"], 1):
            name = next(f["name"] for f in run["files"] if f["id"] == d["file"])
            append(
                review,
                (
                    ordinal,
                    name,
                    f"{d['page']}–{d['last']}",
                    draft["roles"][d["role"]],
                    bool(d["confirmed"]),
                    d["inn"],
                    d["reviewed"],
                    "\n".join(a["quote"] for a in d["amounts"]),
                ),
            )
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
