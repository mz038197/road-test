"""路考網站跟著 Router Sign-in 登出（VC-236，router ADR 0114，road-test ADR 0003、0004）。

老師和學生都測：cookie 記 sid，Teacher Classes 和 Student Check 帶 sid 問 router；router 說 signed_out 或其他拒絕時
清 cookie，router 連不上時留著；cookie 沒有 Max-Age；登出清掉所有 cookie，再 303 到 router 的 end-session endpoint。
只看 HTTP：狀態碼、導向、Set-Cookie 和回應內容。router 的回應用 tests/contracts/ 裡複製的範例。
"""
import hashlib
import hmac
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from road_test.web.app import RoadTest, create_app
from road_test.web.login import _seal
from road_test.web.oauth import TeacherGrant
from road_test.web.router import FakeRouter, student_session_key

from conftest import (DOWN_STUDENT, FRAME_COUNT, SAME_SITE, SITE, STUDENT, FakeDetector, fake_router, router_answers,
                      teacher_contract)

CONTRACTS = Path(__file__).parent / "contracts"
SECRET = "cookie-secret-for-the-sign-out-tests"
TEACHER = TeacherGrant(42, "陳老師", sid=9101)
OUTSIDER = TeacherGrant(99, "不是老師的人", sid=9103)
STUDENT_SID = 9201
STUDENT_COOKIE, MARKER_COOKIE, TEACHER_COOKIE = "road_test_student", "road_test_signed_in", "road_test_teacher"
EXPIRED = "這堂課已經結束，或登入已失效，請重新登入"


def sample(folder: str, name: str) -> dict:
    return json.loads((CONTRACTS / folder / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def fake(data_dir) -> FakeRouter:
    (data_dir / "videos").mkdir()
    (data_dir / "videos" / "0016E5.mp4").write_bytes(b"training video")
    router = FakeRouter(router_answers(), down={student_session_key(DOWN_STUDENT)}, login_as=STUDENT,
                        teacher_login_as=TEACHER, teachers={42: teacher_contract("accepted")})
    router.sid = STUDENT_SID
    return router


def open_site(data_dir, router) -> TestClient:
    app = create_app(data_dir, load_detector=FakeDetector, workers=0, router=router, cookie_secret=SECRET,
                     road_tests={"mock": RoadTest("mock", "Mini", FRAME_COUNT),
                                 "final": RoadTest("final", "Mini", FRAME_COUNT)})
    return TestClient(app, base_url=SITE, headers=SAME_SITE, follow_redirects=False)


@pytest.fixture
def site(data_dir, fake):
    with open_site(data_dir, fake) as client:
        yield client


def set_cookie(response, name: str) -> str:
    return next((h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}=")), "")


def cleared(response, name: str) -> bool:
    return "max-age=0" in set_cookie(response, name).lower()


def sign_in_teacher(client):
    to_login = client.get("/admin")
    to_router = client.get(to_login.headers["location"])
    return client.get(to_router.headers["location"])


def sign_in_student(client):
    to_router = client.get("/auth/student/login")
    return client.get(to_router.headers["location"])


def sealed(purpose: bytes, payload: dict) -> str:
    """網站自己簽章的 cookie（簽章對得上），用來做出 VC-236 以前那種沒有 sid 的 cookie。"""
    return _seal(hmac.new(SECRET.encode(), purpose, hashlib.sha256).digest(), payload)


# cookie 記 sid，沒有 sid 的舊 cookie 當作登出


def test_a_teacher_is_signed_out_when_the_router_sign_in_of_the_cookie_ends(site, fake) -> None:
    sign_in_teacher(site)
    fake.signed_out.add(TEACHER.sid + 1)
    assert site.get("/api/teacher/classes").status_code == 200, "別的 Router Sign-in 結束不影響這張 cookie"

    fake.signed_out.add(TEACHER.sid)
    response = site.get("/api/teacher/classes")

    assert (response.status_code, response.headers["X-Login-Notice"]) == (401, "login_required")
    assert cleared(response, TEACHER_COOKIE)


def test_a_student_is_signed_out_when_the_router_sign_in_of_the_cookie_ends(site, fake) -> None:
    sign_in_student(site)
    fake.signed_out.add(STUDENT_SID + 1)
    assert site.get("/api/student").status_code == 200, "別的 Router Sign-in 結束不影響這張 cookie"

    fake.signed_out.add(STUDENT_SID)
    response = site.get("/api/student")

    assert (response.status_code, response.json()["detail"]) == (401, EXPIRED)
    assert cleared(response, STUDENT_COOKIE)


def test_a_teacher_cookie_without_a_sid_is_signed_out(site) -> None:
    old = sealed(b"road-test-teacher-cookie", {"user_id": 42, "display_name": "陳老師", "expires": 9_999_999_999})
    cookie = {"Cookie": f"{TEACHER_COOKIE}={old}"}

    assert site.get("/api/me", headers=cookie).json() == {"role": None}
    assert site.get("/api/teacher/classes", headers=cookie).status_code == 401
    assert site.get("/admin", headers=cookie).headers["location"].startswith("/auth/teacher/login")


def test_a_student_cookie_without_a_sid_is_signed_out(site) -> None:
    old = sealed(b"road-test-student-cookie",
                 {"student_id": 1234, "class_id": 56, "class_session_id": 789, "expires": 9_999_999_999})
    cookie = {"Cookie": f"{STUDENT_COOKIE}={old}"}

    assert site.get("/api/me", headers=cookie).json() == {"role": None}
    assert site.get("/api/student", headers=cookie).status_code == 401
    assert site.get("/brief", headers=cookie).headers["location"] == "/?notice=login_required"


# 不是中斷的拒絕就清 cookie，中斷時留著


@pytest.mark.parametrize("path, status", [("/api/teacher/classes", 401), ("/downloads/0016E5.mp4", 401),
                                          ("/brief", 303), ("/admin", 303), ("/api/me", 200), ("/", 200)])
def test_a_signed_out_teacher_is_cleared_everywhere(site, fake, path: str, status: int) -> None:
    sign_in_teacher(site)
    fake.signed_out.add(TEACHER.sid)

    response = site.get(path)

    assert response.status_code == status
    assert cleared(response, TEACHER_COOKIE)


def test_a_signed_out_teacher_no_longer_sees_the_back_office(site, fake) -> None:
    sign_in_teacher(site)
    fake.signed_out.add(TEACHER.sid)

    home = site.get("/")

    assert "進入後台" not in home.text and 'href="/auth/student/login"' in home.text
    assert site.get("/api/me").json() == {"role": None}


def test_someone_the_router_no_longer_calls_a_teacher_is_cleared(site, fake) -> None:
    fake.teacher_login_as = OUTSIDER
    sign_in_teacher(site)

    response = site.get("/api/teacher/classes")

    assert (response.status_code, response.headers["X-Login-Notice"]) == (401, "login_required")
    assert cleared(response, TEACHER_COOKIE)


@pytest.mark.parametrize("path", ["/api/student", "/brief", "/", "/api/me"])
def test_a_signed_out_student_is_cleared_everywhere(site, fake, path: str) -> None:
    sign_in_student(site)
    fake.signed_out.add(STUDENT_SID)

    assert cleared(site.get(path), STUDENT_COOKIE)


def test_a_teacher_keeps_the_cookie_while_the_router_is_down(site, fake) -> None:
    sign_in_teacher(site)
    fake.classes_down = True

    api, home = site.get("/api/teacher/classes"), site.get("/")

    assert (api.status_code, api.json()["detail"]) == (503, "驗證服務暫時無法使用，請稍後再試")
    assert not set_cookie(api, TEACHER_COOKIE) and not set_cookie(home, TEACHER_COOKIE)
    assert "進入後台" in home.text


def test_a_student_keeps_the_cookie_while_the_router_is_down(site, fake) -> None:
    fake.login_as = DOWN_STUDENT
    sign_in_student(site)

    response = site.get("/api/student")

    assert response.status_code == 503
    assert not set_cookie(response, STUDENT_COOKIE)


# cookie 沒有 Max-Age，標記不留在登入結束之後


def test_the_teacher_cookie_closes_with_the_browser(site) -> None:
    cookie = set_cookie(sign_in_teacher(site), TEACHER_COOKIE).lower()

    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert "max-age" not in cookie and "expires" not in cookie


def test_the_student_cookie_and_the_marker_close_with_the_browser(site) -> None:
    response = sign_in_student(site)

    for name in (STUDENT_COOKIE, MARKER_COOKIE):
        cookie = set_cookie(response, name).lower()
        assert cookie, name
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
        assert "max-age" not in cookie and "expires" not in cookie, name


def test_after_a_student_is_signed_out_the_home_page_says_so_once_and_drops_the_marker(site, fake) -> None:
    sign_in_student(site)
    fake.signed_out.add(STUDENT_SID)
    assert site.get("/api/student").status_code == 401

    home = site.get("/")

    assert EXPIRED in home.text
    assert cleared(home, MARKER_COOKIE)
    assert EXPIRED not in site.get("/").text, "標記清掉以後，下一次是一般的沒登入"


# 登出清掉所有 cookie，再到 router 的 end-session endpoint


def test_signing_out_clears_every_cookie_and_goes_to_the_routers_end_session_endpoint(data_dir) -> None:
    with open_site(data_dir, fake_router()) as client:
        response = client.post("/auth/logout")

    target = urlsplit(response.headers["location"])
    end_session = urlsplit(sample("discovery", "openid-configuration")["end_session_endpoint"])
    assert response.status_code == 303
    assert (target.scheme, target.netloc, target.path) == (end_session.scheme, end_session.netloc, end_session.path)
    assert {k: v[0] for k, v in parse_qs(target.query).items()} == {
        "client_id": "road-test", "post_logout_redirect_uri": "https://site.test/"}
    for name in (STUDENT_COOKIE, MARKER_COOKIE, TEACHER_COOKIE):
        assert cleared(response, name), name


@pytest.mark.parametrize("sign_in", [sign_in_teacher, sign_in_student])
def test_after_signing_out_the_site_has_no_sign_in_left(site, sign_in) -> None:
    sign_in(site)

    response = site.post("/auth/logout")

    assert response.status_code == 303
    for name in (STUDENT_COOKIE, MARKER_COOKIE, TEACHER_COOKIE):
        assert cleared(response, name), name
    assert site.get("/api/me").json() == {"role": None}


def test_signing_out_needs_the_sites_own_page(site) -> None:
    sign_in_teacher(site)

    response = site.post("/auth/logout", headers={"Origin": "https://evil.test"})

    assert response.status_code == 403
    assert not set_cookie(response, TEACHER_COOKIE)


# Teacher Classes 和 Student Check 的請求帶 sid（真的 router 用戶端，只換掉 HTTP 那一層）


def test_the_site_asks_both_checks_with_the_sid_of_each_cookie(data_dir, fake) -> None:
    asked: list[dict] = []
    with open_site(data_dir, fake) as login, open_site(data_dir, fake_router(asked=asked)) as site:
        teacher = set_cookie(sign_in_teacher(login), TEACHER_COOKIE).split(";")[0]
        login.cookies.clear()
        student = set_cookie(sign_in_student(login), STUDENT_COOKIE).split(";")[0]
        site.get("/api/teacher/classes", headers={"Cookie": teacher})
        site.get("/api/student", headers={"Cookie": student})

    assert {"path": "/internal/teacher-classes", "user_id": 42, "sid": TEACHER.sid} in asked
    assert {"path": "/internal/student-check", "student_id": 1234, "class_session_id": 789, "sid": STUDENT_SID} in asked


@pytest.mark.parametrize("path", ["/api/teacher/classes", "/api/submissions/1"])
def test_one_request_asks_teacher_classes_once(site, fake, monkeypatch, path: str) -> None:
    sign_in_teacher(site)
    asked: list[int] = []
    ask = fake.teacher_classes
    monkeypatch.setattr(fake, "teacher_classes", lambda user_id, sid: asked.append(sid) or ask(user_id, sid))

    site.get(path)

    assert asked == [TEACHER.sid]
