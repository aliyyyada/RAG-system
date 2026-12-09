from io import BytesIO

import pytest
from openpyxl import Workbook


def upload(code: str) -> dict:
    book = Workbook()
    book.active.append(["Код", "Наименование"])
    book.active.append([code, "Выращивание зерновых культур"])
    data = BytesIO()
    book.save(data)
    return {"file": ("okved2.xlsx", data.getvalue())}


@pytest.mark.db
async def test_okved2_import_is_separate_and_invalid_upload_preserves_catalog(client, epoz_env):
    url = "/api/admin/epoz/okved2"
    assert (
        await client.post(f"{url}/import", headers=epoz_env["member"], files=upload("01.11"))
    ).status_code == 403
    headers = epoz_env["admin"]
    response = await client.post(f"{url}/import", headers=headers, files=upload("01.11"))
    assert response.status_code == 200 and response.json()["records"] == 1
    assert (
        await client.post(f"{url}/import", headers=headers, files=upload("01.11.11.111"))
    ).status_code == 422
    assert (await client.get(url, headers=headers)).json() == response.json()


def test_layout_with_preamble_and_lettered_sections(tmp_path) -> None:
    from epoz.okved2 import read_xlsx

    path = tmp_path / "catalog.xlsx"
    book = Workbook()
    book.active.append(["Общероссийский классификатор"])
    book.active.append(["Редакция"])
    book.active.append(["№", "Код ОКВЭД", "Название"])
    book.active.append([1, "A", "Сельское хозяйство"])
    book.active.append([2, "01.11", "Выращивание зерновых"])
    book.save(path)

    assert read_xlsx(path) == {"A": "Сельское хозяйство", "01.11": "Выращивание зерновых"}
