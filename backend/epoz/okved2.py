"""Импорт справочника видов деятельности из Excel."""

import re
from pathlib import Path

from openpyxl import load_workbook

FLAG = "epoz_okved2"
CODE = re.compile(r"(?:[A-Z]|\d{2}(?:\.\d{1,2})?(?:\.\d{1,2})?)", re.ASCII)


def read_xlsx(path: Path) -> dict[str, str]:
    with path.open("rb") as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True)
        try:
            result: dict[str, str] = {}
            for sheet in workbook.worksheets:
                columns = None
                for row in sheet.iter_rows(max_col=40, values_only=True):
                    cells = [str(value).strip() if value is not None else "" for value in row]
                    if columns is None:
                        headings = [re.sub(r"\s+", "", value.casefold()) for value in cells]
                        code_col = next(
                            (
                                i
                                for i, value in enumerate(headings)
                                if value in {"код", "оквэд", "оквэд2", "кодоквэд", "кодоквэд2"}
                            ),
                            None,
                        )
                        name_col = next(
                            (
                                i
                                for i, value in enumerate(headings)
                                if value.startswith(("название", "наименование"))
                            ),
                            None,
                        )
                        if code_col is not None and name_col is not None:
                            columns = code_col, name_col
                            continue
                        if CODE.fullmatch(cells[0].upper()) and cells[1]:
                            columns = 0, 1
                        else:
                            continue
                    code, name = cells[columns[0]].upper(), cells[columns[1]]
                    if len(code) == 1 and code.isascii() and code.isdigit():
                        code = code.zfill(2)
                    if not CODE.fullmatch(code) or not name or len(name) > 2000:
                        continue
                    if code in result and result[code] != name:
                        raise ValueError(f"В файле два разных наименования для кода {code}.")
                    result[code] = name
                    if len(result) > 20000:
                        raise ValueError("В справочнике больше 20 000 кодов.")
            if not result:
                raise ValueError("Не найдены коды и наименования ОКВЭД2.")
            return result
        finally:
            workbook.close()
