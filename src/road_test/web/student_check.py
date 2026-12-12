"""road-test 自己的 Student Check 用戶端（road-test ADR 0004、router ADR 0109；沒有共用套件，router ADR 0082）。

呼叫一次 `StudentCheck.check(學生 id, 課堂 id)`，回傳 Identity（這個學生在這堂課還有效）或 Refusal
（被拒，或 router 連不上）。通過的結果留 60 秒，用 (student_id, class_session_id) 當索引。

  VCR_URL                 router 的網址，預設 https://ai.vanscoding.com（一律走公開網址，router ADR 0077）
  VCR_SERVICE_CREDENTIAL  road-test 的 Service Credential（Fly secret；它的 SHA-256 加進 router 的 VCR_SERVICE_TOKENS）
"""
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable

import httpx

DEFAULT_URL = "https://ai.vanscoding.com"
KEEP_SECONDS = 60  # 通過的結果留多久；router 故障時不延長
TIMEOUT_SECONDS = 3.0  # 整次呼叫最多等 router 幾秒（不是每個階段各算），逾時當作 unavailable
UNAVAILABLE_REASON = "unavailable"  # router 連不上、逾時或回應不對
CLASSROOM_KIND = "classroom"

log = logging.getLogger(__name__)  # road_test 底下的 ERROR 會送到 vans-signals（signals.py）

# router 這樣回，是 road-test 自己設錯，不是 router 故障：寫進 Signal，才看得出要改哪裡
MISCONFIGURED = {
    401: "（router 不認得 road-test 的 Service Credential：檢查 Fly secret VCR_SERVICE_CREDENTIAL）",
    400: "（router 說 road-test 送出的請求格式不對）",
}


@dataclass(frozen=True)
class ClassRef:
    """老師能管理的一個班級：router 的 class_id 和班級名稱。"""
    id: int
    name: str


@dataclass(frozen=True)
class Identity:
    """Student Check 說還有效的學生。"""
    student_id: int
    class_id: int
    class_session_id: int
    display_name: str = ""  # router 給的顯示名稱，只用來顯示


@dataclass(frozen=True)
class Refusal:
    reason: str    # router 的原因代碼，或 router 連不上時的 UNAVAILABLE_REASON
    message: str   # 直接給使用者看的中文訊息（router 給的）

    @property
    def is_outage(self) -> bool:
        """router 連不上：不是學生的問題，不能把人登出。"""
        return self.reason == UNAVAILABLE_REASON


# router 連不上、逾時、5xx、429、401、400：唯一要自己帶的訊息，其他都用 router 給的
UNAVAILABLE = Refusal(UNAVAILABLE_REASON, "驗證服務暫時無法使用，請稍後再試")


def post_within(http: httpx.Client, url: str, body: dict, credential: str, deadline: float, name: str) -> httpx.Response:
    """用 Service Credential POST，整次最多等 deadline 秒；超過就丟 httpx.TimeoutException。

    httpx 的 timeout 只管單一階段。請求在另一條執行緒跑，期限到了就不等它（它自己會在 httpx 的 timeout 後結束，結果丟掉）。
    """
    outcome: list = []

    def send() -> None:
        try:
            outcome.append(http.post(url, json=body, headers={"Authorization": f"Bearer {credential}"}))
        except BaseException as e:  # 交回呼叫的執行緒處理
            outcome.append(e)

    worker = threading.Thread(target=send, name=name, daemon=True)
    worker.start()
    worker.join(deadline)
    if not outcome:
        raise httpx.TimeoutException(f"{name} 超過 {deadline:g} 秒")
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


class StudentCheck:
    """router 網址、Service Credential、HTTP transport、時間來源都可以換（測試用 httpx.MockTransport 和假時鐘）。"""

    def __init__(self, url: str, credential: str, *, transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic, deadline: float = TIMEOUT_SECONDS):
        self._url = url.rstrip("/") + "/internal/student-check"
        self._credential = credential
        self._http = httpx.Client(transport=transport, timeout=deadline)
        self.deadline = deadline
        self._clock = clock
        self._kept: dict[tuple[int, int], tuple[float, Identity]] = {}  # (學生, 課堂) → (到期時間, 身分)
        self._lock = threading.Lock()

    def check(self, student_id: int, class_session_id: int) -> Identity | Refusal:
        seat = (student_id, class_session_id)
        now = self._clock()
        with self._lock:
            kept = self._kept.get(seat)
        if kept and kept[0] > now:
            return kept[1]
        answer = self._ask(student_id, class_session_id)
        if isinstance(answer, Identity):
            with self._lock:
                # 順便清掉過期的，快取只留還在 60 秒內的
                self._kept = {s: k for s, k in self._kept.items() if k[0] > now}
                self._kept[seat] = (now + KEEP_SECONDS, answer)
        return answer

    def _ask(self, student_id: int, class_session_id: int) -> Identity | Refusal:
        who = f"學生 {student_id}、課堂 {class_session_id}"
        try:
            response = post_within(self._http, self._url,
                                   {"student_id": student_id, "class_session_id": class_session_id},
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
