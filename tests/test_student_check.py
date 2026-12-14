"""road-test 自己的 Student Check 用戶端（road-test ADR 0004、router ADR 0109）：HTTP 用 httpx.MockTransport
回放 router 的合約範例檔。

範例檔在 tests/contracts/student-check/，從 vans_coding_router 的 docs/contracts/student-check/ 複製。
router 改了範例就重新複製一份。
"""
import json
import logging
import threading
import time
from pathlib import Path

import httpx
import pytest

from road_test.web.router_client import Refusal
from road_test.web.student_check import Identity, StudentCheck

CONTRACTS = Path(__file__).parent / "contracts" / "student-check"
CREDENTIAL = "road-test-credential"
SID = 9001  # Student ID Token 的 sid：做出這張 token 的 Router Sign-in（router ADR 0114）
UNAVAILABLE = Refusal("unavailable", "驗證服務暫時無法使用，請稍後再試")


def contract(name: str) -> dict:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeRouter:
    """假的 router：記下每個請求，回答設定好的回應（或丟出設定好的例外）。"""

    def __init__(self, answer=None, status: int = 200):
        self.answer = contract("accepted") if answer is None else answer
        self.status = status
        self.raises: Exception | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raises:
            raise self.raises
        return httpx.Response(self.status, json=self.answer)


def student_check(router: FakeRouter, clock=None) -> StudentCheck:
    return StudentCheck("https://router.test", CREDENTIAL, transport=httpx.MockTransport(router),
                        clock=clock or FakeClock())


def test_an_accepted_student_comes_back_with_the_class_and_the_display_name() -> None:
    router = FakeRouter(contract("accepted"))

    who = student_check(router).check(1234, 789, SID)

    assert who == Identity(student_id=1234, class_id=56, class_session_id=789, display_name="07王小明")
    request = router.requests[0]
    assert (request.method, str(request.url)) == ("POST", "https://router.test/internal/student-check")
    assert request.headers["Authorization"] == f"Bearer {CREDENTIAL}", "用 road-test 自己的 Service Credential"
    assert json.loads(request.content) == {"student_id": 1234, "class_session_id": 789, "sid": SID}


@pytest.mark.parametrize("reason, message", [
    ("invalid", "無效的 API 金鑰"),
    ("disabled", "無效的 API 金鑰"),  # router 對停用的學生回的訊息跟 invalid 一樣
    ("expired", "API 金鑰已過期，請至 Portal 重新取得邀請碼"),
    ("not_started", "課堂尚未開始，請在開始時間後再使用"),
])
def test_a_refusal_carries_the_routers_reason(reason: str, message: str) -> None:
    answer = {**contract("refused"), "reason": reason, "message": message}

    refused = student_check(FakeRouter(answer)).check(1234, 789, SID)

    assert refused == Refusal(reason, message)
    assert not refused.is_outage


def test_the_refused_contract_example_is_read_as_expired() -> None:
    assert student_check(FakeRouter(contract("refused"))).check(1234, 789, SID) == Refusal(
        "expired", "API 金鑰已過期，請至 Portal 重新取得邀請碼")


def test_a_router_sign_in_that_ended_is_refused_as_signed_out_and_is_not_an_outage() -> None:
    refused = student_check(FakeRouter(contract("signed-out"))).check(1234, 789, SID)

    assert refused == Refusal("signed_out", "已登出，請重新登入")
    assert not refused.is_outage, "signed_out 要清 cookie，不是 router 故障"


def test_another_router_sign_in_of_the_same_student_is_asked_on_its_own() -> None:
    router = FakeRouter()
    check = student_check(router)

    check.check(1234, 789, SID)
    check.check(1234, 789, SID + 1)

    assert len(router.requests) == 2, "通過的結果只對同一個 sid 有效"
    assert json.loads(router.requests[1].content)["sid"] == SID + 1


def test_an_accepted_student_is_kept_for_60_seconds_per_student_and_class_session() -> None:
    router, clock = FakeRouter(), FakeClock()
    check = student_check(router, clock)

    check.check(1234, 789, SID)
    clock.now += 59
    assert check.check(1234, 789, SID).student_id == 1234
    assert len(router.requests) == 1, "60 秒內第二次不打 router（學生輪詢結果頁）"

    check.check(1234, 790, SID)
    assert len(router.requests) == 2, "另一堂課分開問"

    clock.now += 2
    check.check(1234, 789, SID)
    assert len(router.requests) == 3, "60 秒後重新問 router，停用大約一分鐘內生效"


def test_a_refusal_is_not_kept() -> None:
    router = FakeRouter(contract("refused"))
    check = student_check(router)

    check.check(1234, 789, SID)
    check.check(1234, 789, SID)

    assert len(router.requests) == 2


def errors(caplog) -> list[logging.LogRecord]:
    """road_test 底下的 ERROR 記錄就是送到 vans-signals 的 Signal（signals.py）。"""
    return [r for r in caplog.records if r.levelno >= logging.ERROR and r.name.startswith("road_test")]


def assert_unavailable_with_one_error(answer, caplog) -> None:
    assert answer == UNAVAILABLE
    assert answer.is_outage
    sent = errors(caplog)
    assert len(sent) == 1, "每次 Student Check 失敗送一筆 ERROR Signal"
    assert CREDENTIAL not in sent[0].getMessage()


@pytest.mark.parametrize("status, body", [
    (401, contract("unauthorized")),
    (400, contract("bad-request")),
    (429, contract("rate-limited")),
    (500, {"error": {"code": "x", "message": "y"}}),
    (503, {"error": {"code": "x", "message": "y"}}),
])
def test_router_errors_count_as_unavailable(status: int, body: dict, caplog) -> None:
    assert_unavailable_with_one_error(student_check(FakeRouter(body, status=status)).check(1234, 789, SID), caplog)


@pytest.mark.parametrize("status, body, cause", [
    (401, contract("unauthorized"), "VCR_SERVICE_CREDENTIAL"),
    (400, contract("bad-request"), "road-test 送出的請求"),
])
def test_a_road_test_misconfiguration_looks_like_an_outage_but_names_the_cause(status, body, cause, caplog) -> None:
    answer = student_check(FakeRouter(body, status=status)).check(1234, 789, SID)

    assert answer == UNAVAILABLE, "學生看到的跟 router 故障一樣：不登出"
    sent = errors(caplog)
    assert len(sent) == 1
    assert cause in sent[0].getMessage(), "Signal 要說是 road-test 設錯，不只是 HTTP 代碼"


@pytest.mark.parametrize("body", [
    {"accepted": True},
    {**contract("accepted"), "student_id": 9999},
    {**contract("accepted"), "class_session_id": 1},
    {"accepted": False},
])
def test_an_answer_that_is_not_the_contract_counts_as_unavailable(body: dict, caplog) -> None:
    assert_unavailable_with_one_error(student_check(FakeRouter(body)).check(1234, 789, SID), caplog)


def test_when_the_router_cannot_be_reached_it_is_unavailable(caplog) -> None:
    router = FakeRouter()
    router.raises = httpx.ConnectError("connection refused")

    assert_unavailable_with_one_error(student_check(router).check(1234, 789, SID), caplog)


def test_an_expired_cache_is_not_extended_while_the_router_is_down(caplog) -> None:
    router, clock = FakeRouter(), FakeClock()
    check = student_check(router, clock)
    check.check(1234, 789, SID)

    clock.now += 61
    router.raises = httpx.ConnectError("down")

    assert_unavailable_with_one_error(check.check(1234, 789, SID), caplog)
    router.raises = None
    clock.now += 1
    assert check.check(1234, 789, SID).student_id == 1234, "router 回來後重新通過"


def test_the_router_is_asked_to_answer_within_3_seconds() -> None:
    router = FakeRouter()

    student_check(router).check(1234, 789, SID)

    timeout = router.requests[0].extensions["timeout"]
    assert all(0 < v <= 3 for v in timeout.values()), f"最多等 3 秒：{timeout}"
    assert StudentCheck("https://router.test", CREDENTIAL).deadline == 3.0


def test_the_whole_call_gives_up_after_the_deadline_even_when_the_router_trickles(caplog) -> None:
    release = threading.Event()

    def stalled(request: httpx.Request) -> httpx.Response:
        release.wait(5)
        return httpx.Response(200, json=contract("accepted"))

    check = StudentCheck("https://router.test", CREDENTIAL, transport=httpx.MockTransport(stalled),
                         clock=FakeClock(), deadline=0.2)
    started = time.monotonic()
    try:
        answer = check.check(1234, 789, SID)
    finally:
        release.set()

    assert time.monotonic() - started < 2, "整次呼叫最多等到期限"
    assert_unavailable_with_one_error(answer, caplog)
