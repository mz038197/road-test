"""road-test 用 Service Credential 問 router 的共用部分：Student Check 和 teacher-classes 都用（沒有共用套件，router ADR 0082）。

  VCR_URL                 router 的網址，預設 https://ai.vanscoding.com（一律走公開網址，router ADR 0077）
  VCR_SERVICE_CREDENTIAL  road-test 的 Service Credential（Fly secret；它的 SHA-256 加進 router 的 VCR_SERVICE_TOKENS）
"""
import threading
from dataclasses import dataclass
from typing import Callable, Generic, TypeVar

import httpx

DEFAULT_URL = "https://ai.vanscoding.com"
KEEP_SECONDS = 60  # 通過的結果留多久；router 故障時不延長
TIMEOUT_SECONDS = 3.0  # 整次呼叫最多等 router 幾秒（不是每個階段各算），逾時當作 unavailable
UNAVAILABLE_REASON = "unavailable"  # router 連不上、逾時或回應不對


@dataclass(frozen=True)
class Refusal:
    reason: str    # router 的原因代碼，或 router 連不上時的 UNAVAILABLE_REASON
    message: str   # 直接給使用者看的中文訊息（router 給的）

    @property
    def is_outage(self) -> bool:
        """router 連不上：不是使用者的問題，不能把人登出。"""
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


K = TypeVar("K")
A = TypeVar("A")


class KeptAnswers(Generic[K, A]):
    """router 通過的回答留 KEEP_SECONDS 秒。Refusal（被拒或 router 連不上）一律不留，故障時也不延長舊的。"""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._kept: dict[K, tuple[float, A]] = {}  # 索引 → (到期時間, 回答)
        self._lock = threading.Lock()

    def get(self, key: K, ask: Callable[[], A | Refusal]) -> A | Refusal:
        """還在期限內就回留著的回答，不然呼叫 ask 問 router。"""
        now = self._clock()
        with self._lock:
            kept = self._kept.get(key)
        if kept and kept[0] > now:
            return kept[1]
        answer = ask()
        if not isinstance(answer, Refusal):
            with self._lock:
                # 順便清掉過期的，只留還在期限內的
                self._kept = {k: v for k, v in self._kept.items() if v[0] > now}
                self._kept[key] = (now + KEEP_SECONDS, answer)
        return answer
