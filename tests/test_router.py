"""router 介面：正式環境接真的 router，本機開發和測試接假的 router，假的 router 在正式環境拒絕啟動。"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from road_test.web import main
from road_test.web.app import RoadTest, create_app
from road_test.web.router import DEV_SID, DEV_STUDENT, DEV_TEACHER, FakeRouter, router_from_env, student_session_key
from road_test.web.router_client import Refusal

from conftest import SAME_SITE, SITE
from conftest import (ENDED_STUDENT, FRAME_COUNT, STUDENT, TEACHER_COOKIE_SECRET, FakeDetector, accepted, as_student,
                      contract)

ON_FLY = {"FLY_APP_NAME": "road-test"}


def site(data_dir, router) -> TestClient:
    app = create_app(data_dir, load_detector=FakeDetector, workers=0, router=router,
                     cookie_secret=TEACHER_COOKIE_SECRET,
                     road_tests={"mock": RoadTest("mock", "Mini", FRAME_COUNT),
                                 "final": RoadTest("final", "Mini", FRAME_COUNT)})
    return TestClient(app, base_url=SITE, headers=SAME_SITE)


def test_a_student_gets_in_through_the_router_passed_to_create_app(data_dir) -> None:
    with site(data_dir, FakeRouter({student_session_key(STUDENT): accepted(STUDENT)})) as client:
        response = client.get("/api/student", headers=as_student(STUDENT))

    assert response.status_code == 200, response.text
    assert (response.json()["class_id"], response.json()["student_id"]) == (56, 1234)


def test_a_student_the_router_does_not_know_is_refused(data_dir) -> None:
    with site(data_dir, FakeRouter({})) as client:
        response = client.get("/api/student", headers=as_student(STUDENT))

    assert (response.status_code, response.json()["detail"]) == (401, "這堂課已經結束，或登入已失效，請重新登入")


def test_when_the_router_is_down_the_site_says_the_check_is_unavailable(data_dir) -> None:
    with site(data_dir, FakeRouter({}, down={student_session_key(STUDENT)})) as client:
        response = client.get("/api/student", headers=as_student(STUDENT))

    assert (response.status_code, response.json()["detail"]) == (503, "驗證服務暫時無法使用，請稍後再試")


def test_the_real_router_is_the_default_and_answers_through_student_check() -> None:
    asked = []

    def http(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=contract("accepted"))

    router = router_from_env({"VCR_URL": "https://staging.test", "VCR_SERVICE_CREDENTIAL": "secret"},
                             transport=httpx.MockTransport(http))
    who = router.check_student(1234, 789, 9001)

    assert (who.student_id, who.display_name) == (1234, "07王小明")
    assert str(asked[0].url) == "https://staging.test/internal/student-check"
    assert asked[0].headers["Authorization"] == "Bearer secret"
    assert json.loads(asked[0].content) == {"student_id": 1234, "class_session_id": 789, "sid": 9001}
    router.check_student(1234, 789, 9001)
    assert len(asked) == 1, "通過的結果留 60 秒"


def test_the_real_router_never_calls_key_check() -> None:
    asked = []

    def http(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json=contract("accepted"))

    router = router_from_env({}, transport=httpx.MockTransport(http))
    router.check_student(1234, 789, 9001)

    assert "/internal/key-check" not in asked and not hasattr(router, "check_key")


def test_local_development_can_use_the_fake_router_with_a_student_and_a_teacher(data_dir) -> None:
    router = router_from_env({"ROAD_TEST_ROUTER": "fake"})

    student = router.check_student(*student_session_key(DEV_STUDENT), DEV_SID)
    classes = router.teacher_classes(DEV_TEACHER.user_id, DEV_SID)

    assert (student.student_id, student.class_id, student.display_name) == (1234, 56, "本機學生")
    assert [c.id for c in classes.classes] == [56]
    assert isinstance(router.check_student(*student_session_key(ENDED_STUDENT), DEV_SID), Refusal), "假的 router 不認得的學生一樣被拒"


def test_local_development_signs_a_student_in_with_openid_student(data_dir) -> None:
    """本機的假 router 也走學生登入：拿到學生 cookie，Student Check 通過，頁面上是 router 給的名字。"""
    with site(data_dir, router_from_env({"ROAD_TEST_ROUTER": "fake"})) as client:
        assert client.get("/auth/student/login").url.path == "/brief"
        me = client.get("/api/me").json()

    assert "road_test_student" in client.cookies
    assert me == {"role": "student", "display_name": "本機學生", "group_name": None}


@pytest.mark.parametrize("value", ["fake", " FAKE "])
def test_the_fake_router_refuses_to_start_in_production(value: str) -> None:
    with pytest.raises(SystemExit) as e:
        router_from_env({"ROAD_TEST_ROUTER": value, **ON_FLY})

    assert "ROAD_TEST_ROUTER" in str(e.value), f"錯誤訊息要說是哪個環境變數：{e.value}"


def test_the_site_does_not_start_in_production_with_the_fake_router(monkeypatch) -> None:
    monkeypatch.setenv("ROAD_TEST_ROUTER", "fake")
    monkeypatch.setenv("FLY_APP_NAME", "road-test")

    with pytest.raises(SystemExit) as e:
        main.build_app(main.settings.from_env({}, 2))

    assert "ROAD_TEST_ROUTER" in str(e.value), "在讀路考影片之前就先擋下來"


def test_production_uses_the_real_router() -> None:
    def http(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=contract("refused"))

    router = router_from_env({**ON_FLY, "ROAD_TEST_ROUTER": "real"}, transport=httpx.MockTransport(http))

    assert router.check_student(1234, 789, 9001) == Refusal("expired", "API 金鑰已過期，請至 Portal 重新取得邀請碼")


def test_an_unknown_router_setting_stops_with_a_message() -> None:
    with pytest.raises(SystemExit) as e:
        router_from_env({"ROAD_TEST_ROUTER": "fkae"})

    assert "ROAD_TEST_ROUTER" in str(e.value)
