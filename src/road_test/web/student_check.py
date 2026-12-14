"""road-test 自己的 Student Check 用戶端（road-test ADR 0004、router ADR 0109；沒有共用套件，router ADR 0082）。

呼叫一次 `StudentCheck.check(學生 id, 課堂 id, sid)`，回傳 Identity（這個學生在這堂課還有效）或 Refusal
（被拒，或 router 連不上）。sid 是 Student ID Token 的 sid：做出這張 token 的 Router Sign-in（router ADR 0114）。
那個 Router Sign-in 結束了，router 回 signed_out。通過的結果留 60 秒，用 (student_id, class_session_id, sid) 當索引。
VCR_URL 和 VCR_SERVICE_CREDENTIAL 見 router_client.py。
"""
import logging
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from road_test.web.router_client import TIMEOUT_SECONDS, UNAVAILABLE, KeptAnswers, Refusal, post_within

CLASSROOM_KIND = "classroom"

log = logging.getLogger(__name__)  # road_test 底下的 ERROR 會送到 vans-signals（signals.py）

# router 這樣回，是 road-test 自己設錯，不是 router 故障：寫進 Signal，才看得出要改哪裡
MISCONFIGURED = {
    401: "（router 不認得 road-test 的 Service Credential：檢查 Fly secret VCR_SERVICE_CREDENTIAL）",
    400: "（router 說 road-test 送出的請求格式不對）",
}


@dataclass(frozen=True)
class Identity:
    """Student Check 說還有效的學生。"""
    student_id: int
    class_id: int
    class_session_id: int
    display_name: str = ""  # router 給的顯示名稱，只用來顯示


class StudentCheck:
    """router 網址、Service Credential、HTTP transport、時間來源都可以換（測試用 httpx.MockTransport 和假時鐘）。"""

    def __init__(self, url: str, credential: str, *, transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic, deadline: float = TIMEOUT_SECONDS):
        self._url = url.rstrip("/") + "/internal/student-check"
        self._credential = credential
        self._http = httpx.Client(transport=transport, timeout=deadline)
        self.deadline = deadline
        self._kept: KeptAnswers[tuple[int, int, int], Identity] = KeptAnswers(clock)  # (學生, 課堂, sid) → 身分

    def check(self, student_id: int, class_session_id: int, sid: int) -> Identity | Refusal:
        return self._kept.get((student_id, class_session_id, sid),
                              lambda: self._ask(student_id, class_session_id, sid))

    def _ask(self, student_id: int, class_session_id: int, sid: int) -> Identity | Refusal:
        who = f"學生 {student_id}、課堂 {class_session_id}"
        try:
            response = post_within(self._http, self._url,
                                   {"student_id": student_id, "class_session_id": class_session_id, "sid": sid},
                                   self._credential, self.deadline, "student-check")
        except httpx.HTTPError as e:  # 連不上、逾時
            log.error("Student Check 失敗（%s）：%s，%s", self._url, type(e).__name__, who)
            return UNAVAILABLE
        if response.status_code != 200:  # 5xx、429；401、400 是 road-test 設錯，學生看到的一樣，Signal 說清楚原因
            cause = MISCONFIGURED.get(response.status_code, "")
            log.error("Student Check 失敗（%s）：HTTP %s%s，%s", self._url, response.status_code, cause, who)
            return UNAVAILABLE
        try:
            answer = read_answer(response.json())
        except (ValueError, KeyError, TypeError) as e:  # 回應不符合合約
            log.error("Student Check 的回應不符合合約：%s，%s", type(e).__name__, who)
            return UNAVAILABLE
        if isinstance(answer, Identity) and (answer.student_id, answer.class_session_id) != (student_id, class_session_id):
            log.error("Student Check 回的是別的學生或別堂課，%s", who)
            return UNAVAILABLE
        return answer


def read_answer(body: dict) -> Identity | Refusal:
    """把 router 的 Student Check 回應（tests/contracts/student-check/，從 router 的 docs/contracts/student-check 複製）讀成 Identity 或 Refusal。"""
    if not body["accepted"]:
        reason, message = body["reason"], body["message"]
        if not isinstance(reason, str) or not isinstance(message, str):
            raise TypeError("reason 和 message 要是字串")
        return Refusal(reason, message)
    if body["kind"] != CLASSROOM_KIND:
        raise ValueError("Student Check 只回 classroom")
    fields = (body["student_id"], body["class_id"], body["class_session_id"])
    if any(type(v) is not int for v in fields):
        raise TypeError("id 要是整數")
    name = body.get("display_name") or ""
    return Identity(*fields, display_name=name if isinstance(name, str) else "")
