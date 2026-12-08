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
