"""Импорт справочника видов деятельности из Excel."""

import re
from pathlib import Path

from openpyxl import load_workbook

FLAG = "epoz_okved2"
CODE = re.compile(r"\d{2}(?:\.\d{1,2})?(?:\.\d{1,2})?")


def read_xlsx(path: Path) -> dict[str, str]:
    with path.open("rb") as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True)
        try:
            result: dict[str, str] = {}
            rows = workbook.worksheets[0].iter_rows(max_col=2, values_only=True)
            for number, (raw_code, raw_name) in enumerate(rows, 1):
                if raw_code is None and raw_name is None:
                    continue
                code = str(raw_code).strip()
                name = str(raw_name or "").strip()
                if number == 1 and code.casefold() in {"код", "код оквэд2", "оквэд2"}:
                    continue
                if len(code) == 1 and code.isascii() and code.isdigit():
                    code = code.zfill(2)
                if not CODE.fullmatch(code) or not name or len(name) > 2000:
                    raise ValueError(f"Строка {number}: нужны код ОКВЭД2 и наименование.")
                if code in result and result[code] != name:
                    raise ValueError(f"Строка {number}: два наименования для кода {code}.")
                result[code] = name
                if len(result) > 20000:
                    raise ValueError("В справочнике больше 20 000 кодов.")
            if not result:
                raise ValueError("В первом листе нет кодов ОКВЭД2.")
            return result
        finally:
            workbook.close()
