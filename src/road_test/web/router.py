"""router 介面：路考網站跟 router 打交道的事都經過這裡，由 main 傳進 create_app。

正式環境接真的 router（RealRouter），測試和本機開發接假的 router（FakeRouter）。

  ROAD_TEST_ROUTER  real（預設）或 fake。fake 只能在本機用：在 Fly 上（有 FLY_APP_NAME）會拒絕啟動
  VCR_URL、VCR_SERVICE_CREDENTIAL  真的 router，見 router_client.py
  VCR_OAUTH_CLIENT_ID、VCR_OAUTH_CLIENT_SECRET、ROAD_TEST_PUBLIC_URL  登入，見 oauth.py（ROAD_TEST_PUBLIC_URL
                    也決定寫入請求的 Origin 檢查，見 origin.py）
"""
import base64
import hashlib
import secrets
import time
from collections.abc import Collection, Mapping
from typing import Callable, Protocol
from urllib.parse import urlencode

from road_test.web.oauth import (CALLBACK_PATH, REFUSED, UNAVAILABLE_LOGIN, LoginFailure, OAuthClient, StudentGrant,
                                 TeacherGrant)
from road_test.web.router_client import DEFAULT_URL, UNAVAILABLE, Refusal
from road_test.web.student_check import Identity, StudentCheck, read_answer
from road_test.web.teacher_classes import ManagedClasses, TeacherClasses
from road_test.web.teacher_classes import read_answer as read_classes

DEV_SITTING_SECONDS = 3 * 3600  # 假的 router 的一堂課
# 假的 router 在本機開發時登入成這個學生
DEV_STUDENT = Identity(student_id=1234, class_id=56, class_session_id=789, display_name="本機學生")
DEV_SID = 9001  # 假的 router 的 Router Sign-in id（ID token 的 sid）
DEV_TEACHER = TeacherGrant(42, "本機老師", DEV_SID)
_DEV_TEACHERS = {42: {"accepted": True, "user_id": 42, "is_admin": False, "classes": [{"id": 56, "name": "本機班級"}]}}
# 假的 router 被問到不認得的學生時的回答。跟 router 的一字不差：router 的 Student Check 對 invalid 和 disabled
# 都回 AuthenticationError 的訊息（router 的 key_check_use_case.py 的 REFUSAL_NOTICES）
NOT_A_STUDENT = {"accepted": False, "reason": "invalid", "message": "無效的 API 金鑰"}
# Router Sign-in 已結束時，Student Check 和 Teacher Classes 都這樣回（router 的 docs/contracts/*/signed-out.json）
SIGNED_OUT = {"accepted": False, "reason": "signed_out", "message": "已登出，請重新登入"}


def student_answer(student: Identity) -> dict:
    """router 的 Student Check 對這個學生的通過回應（docs/contracts/student-check/accepted.json 的格式）。"""
    return {"accepted": True, "kind": "classroom", "student_id": student.student_id, "class_id": student.class_id,
            "class_session_id": student.class_session_id, "display_name": student.display_name}


def student_session_key(student: Identity) -> tuple[int, int]:
    """Student Check 的索引：哪個學生在哪一堂課，(student_id, class_session_id)。FakeRouter 的 answers 和 down 用它。"""
    return student.student_id, student.class_session_id


class Router(Protocol):
    def check_student(self, student_id: int, class_session_id: int, sid: int) -> Identity | Refusal:
        """Student Check：這個學生在這堂課還有效嗎（router 連不上時是 UNAVAILABLE），通過的留 60 秒。"""
        ...

    def student_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        """學生登入（openid student scope）要轉去的授權網址，帶 state、PKCE（S256）和 nonce。"""
        ...

    def exchange_student_code(self, code: str, code_verifier: str, nonce: str) -> StudentGrant | LoginFailure:
        """用授權碼加 PKCE verifier 換 Student ID Token 並驗過（nonce 要是這次登入的），拿到學生、課堂和到期時間。"""
        ...

    def teacher_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        """老師登入（openid teacher scope）要轉去的授權網址，帶 state、PKCE（S256）和 nonce。"""
        ...

    def exchange_teacher_code(self, code: str, code_verifier: str, nonce: str) -> TeacherGrant | LoginFailure:
        """用授權碼換 ID token 並驗過（nonce 要是這次登入的），拿到老師的 user id 和顯示名稱。"""
        ...

    def teacher_classes(self, user_id: int, sid: int) -> ManagedClasses | Refusal:
        """這位老師能管理哪些班級（admin 是全部），留 60 秒；不是老師、Router Sign-in 已結束或 router 連不上是 Refusal。"""
        ...

    def logout_url(self) -> str:
        """登出時要轉去的地方：router 的 end-session endpoint，結束這個瀏覽器的 Router Sign-in（router ADR 0114）。"""
        ...


class RealRouter:
    """真的 router：Student Check 有 60 秒快取和 3 秒逾時，登入走 OAuthClient。"""

    def __init__(self, student_check: StudentCheck, oauth: OAuthClient, teacher_classes: TeacherClasses):
        self._student_check = student_check
        self._oauth = oauth
        self._teacher_classes = teacher_classes

    def check_student(self, student_id: int, class_session_id: int, sid: int) -> Identity | Refusal:
        return self._student_check.check(student_id, class_session_id, sid)

    def student_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        return self._oauth.student_login_url(state, code_challenge, nonce)

    def exchange_student_code(self, code: str, code_verifier: str, nonce: str) -> StudentGrant | LoginFailure:
        return self._oauth.exchange_student_code(code, code_verifier, nonce)

    def teacher_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        return self._oauth.teacher_login_url(state, code_challenge, nonce)

    def exchange_teacher_code(self, code: str, code_verifier: str, nonce: str) -> TeacherGrant | LoginFailure:
        return self._oauth.exchange_teacher_code(code, code_verifier, nonce)

    def teacher_classes(self, user_id: int, sid: int) -> ManagedClasses | Refusal:
        return self._teacher_classes.of(user_id, sid)

    def logout_url(self) -> str:
        return self._oauth.logout_url()


class FakeRouter:
    """假的 router：answers 是 {(student_id, class_session_id): router 的 Student Check 回應}；
    down 裡的 (student_id, class_session_id) 當成 router 連不上。

    學生登入時不經過登入頁，直接帶授權碼回 callback，登入成 login_as 這個學生，到期是 clock() 加 expires_in
    （真的 router 給的是 Student ID Token 的 exp）。授權碼只能用一次、要對得上 PKCE，跟真的 router 一樣；
    換 token 時記下的 nonce 跟授權碼當初的 nonce 不同就拒絕，跟網站驗 ID token 的 nonce 一樣。
    login_down=True 時換 token 當成 router 連不上。
    老師登入成 teacher_login_as；teachers 是 {user id: router 的 teacher-classes 回應}，classes_down=True 時當成連不上。
    學生登入拿到的 sid 是 self.sid，老師的是 teacher_login_as.sid。signed_out 裡的 sid 是已經結束的 Router Sign-in：
    Student Check 和 Teacher Classes 帶這個 sid 來問，都回 signed_out，跟真的 router 一樣（router ADR 0114）。
    """

    def __init__(self, answers: Mapping[tuple[int, int], dict], *, down: Collection[tuple[int, int]] = (),
                 login_as: Identity = DEV_STUDENT, expires_in: int = DEV_SITTING_SECONDS,
                 clock: Callable[[], float] = time.time, login_down: bool = False,
                 teachers: Mapping[int, dict] | None = None, teacher_login_as: TeacherGrant = DEV_TEACHER):
        self._answers = answers
        self._down = down
        self.login_as = login_as
        self._expires_in = expires_in
        self._clock = clock
        self.login_down = login_down
        self.teachers = dict(_DEV_TEACHERS if teachers is None else teachers)
        self.teacher_login_as = teacher_login_as
        self.classes_down = False
        self.sid = DEV_SID
        self.signed_out: set[int] = set()
        self._codes: dict[str, tuple[str, str]] = {}  # 授權碼 → (code_challenge, nonce)

    def check_student(self, student_id: int, class_session_id: int, sid: int) -> Identity | Refusal:
        key = (student_id, class_session_id)
        if key in self._down:
            return UNAVAILABLE
        if sid in self.signed_out:
            return read_answer(SIGNED_OUT)
        return read_answer(self._answers.get(key, NOT_A_STUDENT))

    def student_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        code = secrets.token_urlsafe(16)
        self._codes[code] = (code_challenge, nonce)
        return f"{CALLBACK_PATH}?{urlencode({'code': code, 'state': state})}"

    def _redeem(self, code: str, code_verifier: str, nonce: str) -> LoginFailure | None:
        if self.login_down:
            return UNAVAILABLE_LOGIN
        challenge, issued_nonce = self._codes.pop(code, (None, None))
        digest = hashlib.sha256(code_verifier.encode()).digest()
        if challenge != base64.urlsafe_b64encode(digest).rstrip(b"=").decode() or issued_nonce != nonce:
            return REFUSED
        return None

    def exchange_student_code(self, code: str, code_verifier: str, nonce: str) -> StudentGrant | LoginFailure:
        who = self.login_as
        return self._redeem(code, code_verifier, nonce) or StudentGrant(
            who.student_id, who.class_id, who.class_session_id, int(self._clock()) + self._expires_in, self.sid)

    def teacher_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        # 假的 router 沒有登入頁，兩種登入一樣直接回 callback
        return self.student_login_url(state, code_challenge, nonce)

    def exchange_teacher_code(self, code: str, code_verifier: str, nonce: str) -> TeacherGrant | LoginFailure:
        return self._redeem(code, code_verifier, nonce) or self.teacher_login_as

    def teacher_classes(self, user_id: int, sid: int) -> ManagedClasses | Refusal:
        if self.classes_down:
            return UNAVAILABLE
        if sid in self.signed_out:
            return read_classes(SIGNED_OUT)
        answer = self.teachers.get(user_id)
        if answer is None:
            return Refusal("not_a_teacher", "此帳號不是教師或管理員")
        return read_classes(answer)

    def logout_url(self) -> str:
        # 假的 router 沒有 Router Sign-in 可以結束：登出後回首頁
        return "/"


def router_from_env(env: Mapping[str, str], *, teacher_classes_clock: Callable[[], float] = time.monotonic,
                    student_check_clock: Callable[[], float] = time.monotonic, **options) -> Router:
    """依 ROAD_TEST_ROUTER 選 router；options 傳給 StudentCheck、OAuthClient、TeacherClasses（測試換 transport）。"""
    choice = (env.get("ROAD_TEST_ROUTER") or "real").strip().lower()
    if choice == "real":
        url = (env.get("VCR_URL") or "").strip() or DEFAULT_URL
        credential = (env.get("VCR_SERVICE_CREDENTIAL") or "").strip()
        return RealRouter(StudentCheck(url, credential, clock=student_check_clock, **options),
                          OAuthClient.from_env(env, **options),
                          TeacherClasses(url, credential, clock=teacher_classes_clock, **options))
    if choice != "fake":
        raise SystemExit(f"環境變數 ROAD_TEST_ROUTER 要是 real 或 fake，現在是「{choice}」。")
    if env.get("FLY_APP_NAME"):
        raise SystemExit("環境變數 ROAD_TEST_ROUTER=fake 不能用在正式環境，網站拒絕啟動。")
    return FakeRouter({student_session_key(DEV_STUDENT): student_answer(DEV_STUDENT)})
