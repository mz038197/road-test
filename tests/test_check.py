"""標註檢查頁 /check：登入後選標註資料的資料夾，檢查在瀏覽器裡跑。"""
from urllib.parse import urlsplit

from conftest import STUDENT, TEACHER_KEY, signed_in


def test_a_signed_out_visitor_opening_the_check_page_goes_home(client) -> None:
    response = client.get("/check", follow_redirects=False)

    assert response.status_code in (302, 303, 307)
    assert urlsplit(response.headers["location"]).path == "/"


def test_a_signed_in_student_can_open_the_check_page(client) -> None:
    response = client.get("/check", headers=signed_in(STUDENT))

    assert response.status_code == 200, f"登入的學生要能打開標註檢查頁：{response.text}"
    assert "標註檢查" in response.text
    assert "標記" not in response.text, "檢查頁用「標註」，不用「標記」"


def test_a_signed_in_teacher_can_open_the_check_page(client) -> None:
    response = client.get("/check", headers=signed_in(TEACHER_KEY))

    assert response.status_code == 200, f"登入的老師要能打開標註檢查頁：{response.text}"
    assert "標註檢查" in response.text


def test_the_check_page_lets_the_user_pick_a_label_data_folder(client) -> None:
    page = client.get("/check", headers=signed_in(STUDENT)).text

    assert 'type="file"' in page, "檢查頁要有選檔欄"
    assert "webkitdirectory" in page, "檢查頁要能選標註資料的資料夾"
    assert "標註資料" in page, "選檔欄要寫出選的是標註資料"
    assert "val" in page and "valid" in page, "檢查頁要寫驗證分堆可以是 val 或 valid"


def test_the_check_page_does_not_accept_zip(client) -> None:
    page = client.get("/check", headers=signed_in(STUDENT)).text

    assert ".zip" not in page.lower(), "檢查頁不收 zip"
    assert "zip" not in page.lower(), "檢查頁不收 zip"


def test_the_site_has_no_label_data_upload_route(client) -> None:
    page = client.get("/check", headers=signed_in(STUDENT)).text
    student = signed_in(STUDENT)

    assert 'method="post"' not in page.lower(), "檢查頁不要把標註資料送到主機"
    assert "enctype" not in page.lower(), "檢查頁不要用上傳表單"
    for path in ("/check", "/api/check", "/api/label-check", "/uploads/label-data"):
        posted = client.post(path, headers=student, files={"folder": ("data.yaml", b"names: []", "text/yaml")})
        assert posted.status_code in (404, 405), f"{path} 不該收下標註資料，卻回 {posted.status_code}"


def test_a_signed_in_student_can_load_the_check_script(client) -> None:
    page = client.get("/check", headers=signed_in(STUDENT)).text
    script = client.get("/check.js", headers=signed_in(STUDENT))

    assert 'src="check.js"' in page, "檢查頁要載入瀏覽器裡的檢查程式"
    assert script.status_code == 200, f"登入後要拿得到 check.js：{script.status_code}"
    assert "checkLabelFolder" in script.text
