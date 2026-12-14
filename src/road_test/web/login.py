"""學生從首頁、老師從 /admin 登入（road-test ADR 0003、0004）：/auth 底下的路徑和四張 cookie。

  road_test_login      登入途中的 state、PKCE verifier 和 nonce（router ADR 0110）：簽章、10 分鐘、只限 /auth，
                       callback 用一次就刪掉
  road_test_student    網站自己簽章的學生身分（student_id、class_id、class_session_id、sid、到期）：HttpOnly、Secure、
                       SameSite=Lax，沒有 Max-Age，關瀏覽器就沒了。簽章裡的到期是 Student ID Token 的 exp（這堂課結束）。
                       不存金鑰，也不存顯示名稱
  road_test_signed_in  標記「這個瀏覽器的學生登入過」，值只有 1：一樣沒有 Max-Age。學生 cookie 失效後，靠它分得出
                       「登入已失效」和第一次來；首頁說過一次就清掉，登出也清掉
  road_test_teacher    網站自己簽章的老師身分（user id、顯示名稱、sid）：同樣的旗標，沒有 Max-Age

sid 是 ID token 的 sid：做出這張 token 的 Router Sign-in（router ADR 0114）。Student Check 和 Teacher Classes 都帶它；
那個 Router Sign-in 結束了，router 回 signed_out，網站就清掉 cookie。沒有 sid 的舊 cookie 當成沒登入。
登出清掉所有 cookie，再 303 到 router 的 end-session endpoint，Router Sign-in 也跟著結束。

舊的 road_test_classroom（ADR 0003 的課堂金鑰）一看到就刪掉，當成沒登入，見 app.py。
"""
import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from road_test.web.oauth import LoginFailure, StudentGrant, TeacherGrant
from road_test.web.router import Router
from road_test.web.router_client import UNAVAILABLE_REASON, Refusal
from road_test.web.student_check import Identity

OLD_CLASSROOM_COOKIE = "road_test_classroom"  # ADR 0003 的課堂金鑰 cookie，只剩刪掉它
STUDENT_COOKIE = "road_test_student"
LOGIN_COOKIE = "road_test_login"
LOGIN_SECONDS = 600
MARKER_COOKIE = "road_test_signed_in"
TEACHER_COOKIE = "road_test_teacher"
# 唯一一把 cookie 簽章密語，老師、學生和登入途中的 cookie 各導出自己的簽章密鑰。名稱沿用舊的，改名要動 Fly secret
COOKIE_SECRET_ENV = "ROAD_TEST_TEACHER_COOKIE_SECRET"
ADMIN_PATH = "/admin"
NOTICE_HEADER = "X-Login-Notice"  # 學生 API 回 401 時帶首頁提示條的代碼，前端照著導回首頁

NOTICES = {  # 首頁的提示條：網址只帶代碼，文字一律從這裡來，不把網址上的內容放進頁面
    "login_required": "請先登入。",
    "login_failed": "這次登入沒有完成或已經逾時，請再按一次「登入」。",
    "login_denied": "登入已取消，要繼續請再按一次「登入」。",
    "expired": "這堂課已經結束，或登入已失效，請重新登入",
    UNAVAILABLE_REASON: "驗證服務暫時無法使用，請稍後再試",
}
ATTEMPT_NOTICES = ("login_failed", "login_denied", UNAVAILABLE_REASON)  # 剛才那次登入的結果，比「課堂結束」優先

_COOKIE_FLAGS = {"httponly": True, "secure": True, "samesite": "lax"}


class LoginKind(StrEnum):
    STUDENT = "student"
    TEACHER = "teacher"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _signing_key(secret: bytes, purpose: bytes) -> bytes:
    """從 cookie 簽章密語導出某一種 cookie 專用的簽章密鑰，不同用途的 cookie 不能互換。"""
    return hmac.new(secret, purpose, hashlib.sha256).digest()


def _seal(key: bytes, payload: dict) -> str:
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{hmac.new(key, body.encode(), hashlib.sha256).hexdigest()}"


def _open(key: bytes, sealed: str) -> dict | None:
    body, _, signature = sealed.partition(".")
    expected = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return None
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def go_home(notice: str) -> RedirectResponse:
    return RedirectResponse(f"/?notice={notice}", status_code=303)


def clear_student_cookie(response: Response) -> None:
    """只清學生 cookie、留著標記：同一頁接下來的請求才說得出「課堂結束」。標記由首頁說過一次後清掉。"""
    response.delete_cookie(STUDENT_COOKIE, path="/", **_COOKIE_FLAGS)


def clear_old_classroom_cookie(response: Response) -> None:
    """刪掉 ADR 0003 留下的舊課堂金鑰 cookie（road_test_classroom）。它不算登入，也不拿去換新的 cookie。"""
    response.delete_cookie(OLD_CLASSROOM_COOKIE, path="/", **_COOKIE_FLAGS)


def clear_teacher_cookie(response: Response) -> None:
    response.delete_cookie(TEACHER_COOKIE, path="/", **_COOKIE_FLAGS)


def clear_marker(response: Response) -> None:
    response.delete_cookie(MARKER_COOKIE, path="/", **_COOKIE_FLAGS)


def has_marker(request: Request) -> bool:
    return MARKER_COOKIE in request.cookies


def signed_out_notice(request: Request) -> str:
    """沒有學生 cookie 的人該看到哪個提示：登入過的是課堂結束，第一次來的是請先登入。"""
    return "expired" if has_marker(request) else "login_required"


def refused_student(who: Refusal) -> HTTPException:
    """API 怎麼回被拒的學生：router 連不上回 503、不清 cookie；其他回 401 並清掉學生 cookie。"""
    if who.is_outage:
        return HTTPException(503, who.message)
    cleared = Response()
    clear_student_cookie(cleared)
    return HTTPException(401, NOTICES["expired"],
                         headers={NOTICE_HEADER: "expired", "Set-Cookie": cleared.headers["set-cookie"]})


def require_student(request: Request, who: Identity | Refusal | None) -> Identity:
    """要學生身分的 API：不是學生就丟出對應的 HTTPException。"""
    if who is None:
        notice = signed_out_notice(request)
        raise HTTPException(401, NOTICES[notice], headers={NOTICE_HEADER: notice})
    if isinstance(who, Refusal):
        raise refused_student(who)
    return who


def back_home(request: Request, who: Refusal | None) -> Response:
    """頁面擋下沒登入或被拒的學生（router 故障不走這裡）：回首頁說明原因，被拒的學生 cookie 順便清掉。"""
    if who is None:
        return go_home(signed_out_notice(request))
    response = go_home("expired")
    clear_student_cookie(response)
    return response


@dataclass(frozen=True)
class StudentSession:
    """學生 cookie 說的人：router 的學生 id、班級、課堂和 sid。還有沒有效，每次帶 sid 問 Student Check。"""
    student_id: int
    class_id: int
    class_session_id: int
    sid: int


def _sid(payload: dict) -> int | None:
    """cookie 裡的 sid；沒有 sid 的舊 cookie 是 None，當成沒登入（router ADR 0114）。"""
    sid = payload.get("sid")
    return sid if type(sid) is int else None


class StudentCookie:
    """網站自己簽章的學生 cookie（ADR 0004）：到期是 ID token 的 exp。簽章密鑰和老師 cookie 的不同，兩種不能互換。"""

    def __init__(self, secret: bytes, clock: Callable[[], float]):
        self._key = _signing_key(secret, b"road-test-student-cookie")
        self._clock = clock

    def issue(self, grant: StudentGrant) -> str:
        return _seal(self._key, {"student_id": grant.student_id, "class_id": grant.class_id,
                                 "class_session_id": grant.class_session_id, "sid": grant.sid,
                                 "expires": grant.expires})

    def read(self, request: Request) -> StudentSession | None:
        payload = _open(self._key, request.cookies.get(STUDENT_COOKIE, ""))
        if payload is None or "expires" not in payload or self._clock() >= payload["expires"]:
            return None
        sid = _sid(payload)
        if sid is None:
            return None
        return StudentSession(payload["student_id"], payload["class_id"], payload["class_session_id"], sid)


@dataclass(frozen=True)
class TeacherSession:
    """老師 cookie 說的人：router 的 user id、顯示名稱和 sid。還有沒有效，帶 sid 問 Teacher Classes。"""
    user_id: int
    display_name: str
    sid: int


class TeacherCookie:
    """網站自己簽章的老師 cookie（ADR 0003）。換掉簽章密語，所有老師都要重新登入。
    cookie 本身沒有期限：Router Sign-in 結束（最多 2 小時），Teacher Classes 就回 signed_out（ADR 0003、router ADR 0114）。"""

    def __init__(self, secret: bytes):
        self._key = _signing_key(secret, b"road-test-teacher-cookie")

    def issue(self, grant: TeacherGrant) -> str:
        return _seal(self._key, {"user_id": grant.user_id, "display_name": grant.display_name, "sid": grant.sid})

    def read(self, request: Request) -> TeacherSession | None:
        payload = _open(self._key, request.cookies.get(TEACHER_COOKIE, ""))
        # 舊格式的 cookie 簽章對得上但沒有 sid：當成沒登入，重新登入一次就好
        sid = None if payload is None else _sid(payload)
        if sid is None:
            return None
        return TeacherSession(payload["user_id"], payload["display_name"], sid)


def required_secret(env: Mapping[str, str], name: str) -> str | None:
    """cookie 的簽章密語。正式環境（Fly）沒設就拒絕啟動；本機沒設時 create_app 每次啟動隨機產生。"""
    secret = (env.get(name) or "").strip()
    if not secret and env.get("FLY_APP_NAME"):
        raise SystemExit(f"正式環境一定要設定環境變數 {name}（Fly secret），網站拒絕啟動。")
    return secret or None


def _back_office_page(target: str) -> str:
    """登入後回到哪裡：只回後台，不轉到別的網站或別的頁面。"""
    return target if target == ADMIN_PATH or (target.startswith(f"{ADMIN_PATH}?") and target.isprintable()) else ADMIN_PATH


def login_routes(router: Router, clock: Callable[[], float], secret: bytes, teacher_cookie: TeacherCookie,
                 student_cookie: StudentCookie) -> APIRouter:
    routes = APIRouter()
    login_key = _signing_key(secret, b"road-test-login-cookie")

    def start(kind: LoginKind, login_url: Callable[[str, str, str], str], **extra) -> Response:
        # state 和 nonce 各 256 個隨機位元（規則至少 128）
        state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        response = RedirectResponse(login_url(state, challenge, nonce), status_code=303)
        response.set_cookie(LOGIN_COOKIE, _seal(login_key, {"state": state, "verifier": verifier, "nonce": nonce,
                                                            "kind": kind, "expires": int(clock()) + LOGIN_SECONDS,
                                                            **extra}),
                            max_age=LOGIN_SECONDS, path="/auth", **_COOKIE_FLAGS)
        response.headers["Cache-Control"] = "no-store"
        return response

    @routes.get("/auth/student/login")
    def student_login():
        return start(LoginKind.STUDENT, router.student_login_url)

    @routes.get("/auth/teacher/login")
    def teacher_login(next: str = ADMIN_PATH):
        return start(LoginKind.TEACHER, router.teacher_login_url, next=_back_office_page(next))

    def finish(request: Request, state: str, code: str, error: str) -> tuple[Response, StudentGrant | TeacherGrant | None]:
        pending = _open(login_key, request.cookies.get(LOGIN_COOKIE, ""))
        if (pending is None or pending.get("kind") not in tuple(LoginKind) or "nonce" not in pending
                or clock() > pending["expires"] or not hmac.compare_digest(state.encode(), pending["state"].encode())):
            return go_home("login_failed"), None
        if error:
            return go_home("login_denied" if error == "access_denied" else "login_failed"), None
        if not code:
            return go_home("login_failed"), None
        teacher = pending["kind"] == LoginKind.TEACHER
        exchange = router.exchange_teacher_code if teacher else router.exchange_student_code
        grant = exchange(code, pending["verifier"], pending["nonce"])
        if isinstance(grant, LoginFailure):
            return go_home(UNAVAILABLE_REASON if grant.reason == UNAVAILABLE_REASON else "login_failed"), None
        return RedirectResponse(_back_office_page(pending.get("next", "")) if teacher else "/brief", status_code=303), grant

    @routes.get("/auth/callback")
    def callback(request: Request, state: str = "", code: str = "", error: str = ""):
        response, grant = finish(request, state, code, error)
        response.delete_cookie(LOGIN_COOKIE, path="/auth", **_COOKIE_FLAGS)  # 登入途中的紀錄只能用一次
        # 兩種 cookie 和標記都沒有 Max-Age：關瀏覽器就沒了，真正的期限是 Router Sign-in（router ADR 0114）
        if isinstance(grant, StudentGrant):
            response.set_cookie(STUDENT_COOKIE, student_cookie.issue(grant), path="/", **_COOKIE_FLAGS)
            response.set_cookie(MARKER_COOKIE, "1", path="/", **_COOKIE_FLAGS)
        elif isinstance(grant, TeacherGrant):
            response.set_cookie(TEACHER_COOKIE, teacher_cookie.issue(grant), path="/", **_COOKIE_FLAGS)
        response.headers["Cache-Control"] = "no-store"
        return response

    @routes.post("/auth/logout")
    def logout():
        """清掉所有 cookie，再 303 到 router 的 end-session endpoint：Router Sign-in 結束，其他網站 60 秒內跟著登出。"""
        response = RedirectResponse(router.logout_url(), status_code=303, headers={"Cache-Control": "no-store"})
        clear_student_cookie(response)
        clear_marker(response)
        clear_teacher_cookie(response)
        clear_old_classroom_cookie(response)
        response.delete_cookie(LOGIN_COOKIE, path="/auth", **_COOKIE_FLAGS)
        return response

    return routes
