"""老師能管理哪些班級：用 Service Credential 問 router 的 teacher-classes（router ADR 0094），通過的留 60 秒。

回傳 ManagedClasses（admin 是所有班級）或 Refusal（不是老師、Router Sign-in 已結束，或 router 連不上）。
請求帶 sid，也就是老師 ID token 的 sid（router ADR 0114）；那個 Router Sign-in 結束了，router 回 signed_out。
通過的結果用 (user_id, sid) 當索引。
"""
import logging
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from road_test.web.router_client import TIMEOUT_SECONDS, UNAVAILABLE, KeptAnswers, Refusal, post_within

log = logging.getLogger(__name__)  # road_test 底下的 ERROR 會送到 vans-signals（signals.py）


@dataclass(frozen=True)
class ClassRef:
    """老師能管理的一個班級：router 的 class_id 和班級名稱。"""
    id: int
    name: str


@dataclass(frozen=True)
class ManagedClasses:
    is_admin: bool
    classes: tuple[ClassRef, ...]


class TeacherClasses:
    def __init__(self, url: str, credential: str, *, transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic, deadline: float = TIMEOUT_SECONDS):
        self._url = url.rstrip("/") + "/internal/teacher-classes"
        self._credential = credential
        self._http = httpx.Client(transport=transport, timeout=deadline)
        self._deadline = deadline
        self._kept: KeptAnswers[tuple[int, int], ManagedClasses] = KeptAnswers(clock)  # (user id, sid) → 班級

    def of(self, user_id: int, sid: int) -> ManagedClasses | Refusal:
        return self._kept.get((user_id, sid), lambda: self._ask(user_id, sid))

    def _ask(self, user_id: int, sid: int) -> ManagedClasses | Refusal:
        try:
            response = post_within(self._http, self._url, {"user_id": user_id, "sid": sid}, self._credential,
                                   self._deadline, "teacher-classes")
        except httpx.HTTPError as e:
            log.error("teacher-classes 失敗（%s）：%s", self._url, type(e).__name__)
            return UNAVAILABLE
        if response.status_code != 200:  # 401 是 Service Credential 設錯
            log.error("teacher-classes 失敗（%s）：HTTP %s", self._url, response.status_code)
            return UNAVAILABLE
        try:
            return read_answer(response.json())
        except (ValueError, KeyError, TypeError) as e:
            log.error("teacher-classes 的回應不符合合約：%s", type(e).__name__)
            return UNAVAILABLE


def read_answer(body: dict) -> ManagedClasses | Refusal:
    """把 router 的回應（docs/contracts/teacher-classes）讀成 ManagedClasses 或 Refusal。"""
    if not body["accepted"]:
        return Refusal(body["reason"], body["message"])
    return ManagedClasses(bool(body["is_admin"]), tuple(ClassRef(c["id"], c["name"]) for c in body["classes"]))
