"""路考網站這個 OAuth Client：到 router 登入、用授權碼換 ID token 並驗過（road-test ADR 0003、0004，router ADR 0094、0109、
0110）。驗法照 router 的 docs/contracts/id-token/README.md「How a Partner Service checks an ID token」。

  VCR_URL                  router 的網址，見 router_client.py
  VCR_OAUTH_CLIENT_ID      在 router 登記的 client id，預設 road-test
  VCR_OAUTH_CLIENT_SECRET  client secret（Fly secret，不進 git）
  ROAD_TEST_PUBLIC_URL     路考網站的公開網址，預設 https://lukao.vanscoding.com；callback 要跟 router 登記的一樣。
                           寫入請求的 Origin 也要等於它的 origin（見 origin.py）

學生走 `openid student`、老師走 `openid teacher`：router 只回 ID token，不回金鑰，也不回 refresh token。
"""
import hmac
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote_plus, urlencode

import httpx
import jwt

from road_test.web.router_client import DEFAULT_URL, TIMEOUT_SECONDS, UNAVAILABLE_REASON

DEFAULT_CLIENT_ID = "road-test"
DEFAULT_PUBLIC_URL = "https://lukao.vanscoding.com"
CALLBACK_PATH = "/auth/callback"
# router 的 end-session endpoint，discovery 的 end_session_endpoint（router ADR 0114，docs/contracts/discovery）
LOGOUT_PATH = "/oauth/logout"
ID_TOKEN_ALGORITHMS = ("RS256", "ES256")  # router 的簽章金鑰只會是這兩種（router 的 oauth_signing.py）
CLOCK_SKEW_SECONDS = 30  # 容許 router 和網站的時鐘差幾秒（router 的規則是最多 60 秒）
JWKS_RETRY_SECONDS = 60
MISSING_KIDS_KEPT = 100  # 記住幾個找不到的 kid；不讓亂給的 kid 把記憶體撐大

log = logging.getLogger(__name__)  # road_test 底下的 ERROR 會送到 vans-signals（signals.py）


def configured_public_url(env: Mapping[str, str]) -> str | None:
    """環境變數 ROAD_TEST_PUBLIC_URL；沒設定是 None。"""
    return (env.get("ROAD_TEST_PUBLIC_URL") or "").strip() or None


def public_url_from_env(env: Mapping[str, str]) -> str:
    """路考網站的公開網址：OAuth callback 和寫入請求的 Origin 檢查都用它。沒設定就用預設的正式網址。"""
    return configured_public_url(env) or DEFAULT_PUBLIC_URL


@dataclass(frozen=True)
class StudentGrant:
    """驗過的 Student ID Token 說的學生：router 的學生 id、班級、課堂、ID token 的 exp（這堂課結束的時間），
    和 sid（做出這張 token 的 Router Sign-in，router ADR 0114）。"""
    student_id: int
    class_id: int
    class_session_id: int
    expires: int
    sid: int


@dataclass(frozen=True)
class LoginFailure:
    reason: str  # "refused"（router 不收這個授權碼）或 UNAVAILABLE_REASON（router 連不上或回應不對）


@dataclass(frozen=True)
class TeacherGrant:
    """驗過的 ID token 說的老師：router 的 user id、顯示名稱和 sid（做出這張 token 的 Router Sign-in）。"""
    user_id: int
    display_name: str
    sid: int


REFUSED = LoginFailure("refused")
UNAVAILABLE_LOGIN = LoginFailure(UNAVAILABLE_REASON)


def _bad_token(why: str) -> LoginFailure:
    log.error("ID token 驗證失敗：%s", why)  # 不記 token 內容，也不記 nonce
    return REFUSED


class OAuthClient:
    def __init__(self, router_url: str, client_id: str, client_secret: str, public_url: str,
                 *, transport: httpx.BaseTransport | None = None):
        self._router_url = router_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = public_url.rstrip("/") + CALLBACK_PATH
        self._home = public_url.rstrip("/") + "/"
        self._http = httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS)
        self._jwks: dict[str, dict] = {}  # kid → router 的公鑰
        self._missing_kids: dict[str, float] = {}  # 找不到的 kid → 什麼時候以後可以再抓 JWKS

    @classmethod
    def from_env(cls, env: Mapping[str, str], *, transport: httpx.BaseTransport | None = None) -> "OAuthClient":
        def setting(name: str, default: str = "") -> str:
            return (env.get(name) or "").strip() or default

        return cls(setting("VCR_URL", DEFAULT_URL), setting("VCR_OAUTH_CLIENT_ID", DEFAULT_CLIENT_ID),
                   setting("VCR_OAUTH_CLIENT_SECRET"), public_url_from_env(env),
                   transport=transport)

    def _login_url(self, scope: str, state: str, code_challenge: str, nonce: str) -> str:
        query = urlencode({"response_type": "code", "client_id": self._client_id, "scope": scope,
                           "redirect_uri": self._redirect_uri, "state": state,
                           "code_challenge": code_challenge, "code_challenge_method": "S256", "nonce": nonce})
        return f"{self._router_url}/oauth/authorize?{query}"

    def student_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        return self._login_url("openid student", state, code_challenge, nonce)

    def teacher_login_url(self, state: str, code_challenge: str, nonce: str) -> str:
        return self._login_url("openid teacher", state, code_challenge, nonce)

    def logout_url(self) -> str:
        """登出要轉去的 router end-session endpoint。router 結束 Router Sign-in 後導到 Google 登出，不回網站，
        所以不必讀 discovery；client_id 和 post_logout_redirect_uri 照合約帶上。"""
        query = urlencode({"client_id": self._client_id, "post_logout_redirect_uri": self._home})
        return f"{self._router_url}{LOGOUT_PATH}?{query}"

    def _redeem(self, code: str, code_verifier: str) -> httpx.Response | LoginFailure:
        try:
            response = self._http.post(
                f"{self._router_url}/oauth/token",
                # RFC 6749 §2.3.1：id 和 secret 先表單編碼再放進 Basic，router 會用 unquote_plus 解回來
                auth=(quote_plus(self._client_id), quote_plus(self._client_secret)),
                data={"grant_type": "authorization_code", "code": code, "code_verifier": code_verifier,
                      "redirect_uri": self._redirect_uri})
        except httpx.HTTPError as e:
            log.error("OAuth token 交換失敗：%s", type(e).__name__)  # 不記例外內容，避免帶到授權碼
            return UNAVAILABLE_LOGIN
        if response.status_code == 400 and _error_code(response) == "invalid_grant":
            return REFUSED  # 授權碼過期、用過、或 PKCE 對不上
        if response.status_code != 200:
            log.error("OAuth token 交換失敗：HTTP %s（%s）", response.status_code, _error_code(response))
            return UNAVAILABLE_LOGIN
        return response

    def _id_token_claims(self, code: str, code_verifier: str, nonce: str,
                         required: tuple[str, ...]) -> dict | LoginFailure:
        """換 ID token，驗簽章（router 的 JWKS）、issuer、audience、時間和 nonce，回傳裡面的 claims。學生和老師用同一套驗法。"""
        response = self._redeem(code, code_verifier)
        if isinstance(response, LoginFailure):
            return response
        try:
            token = response.json()["id_token"]
        except (ValueError, KeyError, TypeError):
            token = None
        if not isinstance(token, str) or not token:
            log.error("OAuth token 的回應不符合合約")
            return UNAVAILABLE_LOGIN
        return self._verify(token, nonce, required)

    def exchange_student_code(self, code: str, code_verifier: str, nonce: str) -> StudentGrant | LoginFailure:
        """`openid student`：Student ID Token 說的學生和課堂，到期是 ID token 的 exp（ADR 0004）。
        nonce 是這次登入記下的，ID token 的 nonce 要跟它一樣。"""
        claims = self._id_token_claims(code, code_verifier, nonce, ("class_id", "class_session_id", "sid"))
        if isinstance(claims, LoginFailure):
            return claims
        subject, class_id, session_id, sid = claims["sub"], claims["class_id"], claims["class_session_id"], claims["sid"]
        if not _is_user_id(subject) or any(type(v) is not int for v in (class_id, session_id, sid)):
            return _bad_token("sub、class_id、class_session_id 或 sid 不符合合約")
        return StudentGrant(int(subject), class_id, session_id, int(claims["exp"]), sid)

    def exchange_teacher_code(self, code: str, code_verifier: str, nonce: str) -> TeacherGrant | LoginFailure:
        """`openid teacher`：ID token 說的老師的 user id 和顯示名稱。nonce 的驗法和學生的一樣。"""
        claims = self._id_token_claims(code, code_verifier, nonce, ("sid",))
        if isinstance(claims, LoginFailure):
            return claims
        subject, name, sid = claims["sub"], claims.get("name", ""), claims["sid"]
        if not _is_user_id(subject) or not isinstance(name, str) or type(sid) is not int:
            return _bad_token("sub、name 或 sid 不符合合約")
        return TeacherGrant(int(subject), name, sid)

    def _verify(self, token: str, nonce: str, required: tuple[str, ...]) -> dict | LoginFailure:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as e:
            return _bad_token(type(e).__name__)
        alg, kid = header.get("alg"), header.get("kid")
        if alg not in ID_TOKEN_ALGORITHMS or not isinstance(kid, str):
            return _bad_token("演算法或 kid 不對")
        jwk = self._signing_key(kid)
        if isinstance(jwk, LoginFailure):
            return jwk
        if jwk is None or jwk.get("alg") != alg:  # 演算法看 JWKS 登記的，不照 token 自己說的
            return _bad_token("JWKS 沒有對應的金鑰")
        try:
            claims = jwt.decode(token, jwt.PyJWK(jwk, alg).key, algorithms=[alg], audience=self._client_id,
                                issuer=self._router_url, leeway=CLOCK_SKEW_SECONDS,
                                options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce", *required]})
        except (jwt.InvalidTokenError, jwt.PyJWKError) as e:
            return _bad_token(type(e).__name__)
        got = claims["nonce"]
        if not isinstance(got, str) or not hmac.compare_digest(got.encode(), nonce.encode()):
            return _bad_token("nonce 跟這次登入的不一樣")  # 別次登入的 ID token
        return claims

    def _signing_key(self, kid: str) -> dict | None | LoginFailure:
        """這個 kid 的公鑰；沒看過就重抓 JWKS（router 換金鑰），同一個找不到的 kid 一分鐘內不重抓。"""
        if kid in self._jwks:
            return self._jwks[kid]
        now = time.monotonic()
        if now < self._missing_kids.get(kid, now):
            return None
        try:
            response = self._http.get(f"{self._router_url}/oauth/jwks")
            if response.status_code != 200:
                log.error("JWKS 失敗：HTTP %s", response.status_code)
                return UNAVAILABLE_LOGIN
            self._jwks = {key["kid"]: key for key in response.json()["keys"]}
        except httpx.HTTPError as e:
            log.error("JWKS 失敗：%s", type(e).__name__)
            return UNAVAILABLE_LOGIN
        except (ValueError, KeyError, TypeError):
            log.error("JWKS 的回應不符合合約")
            return UNAVAILABLE_LOGIN
        if kid not in self._jwks:
            self._remember_missing(kid, now)
        return self._jwks.get(kid)

    def _remember_missing(self, kid: str, now: float) -> None:
        """記下這個 kid 一分鐘內不重抓。過期的先丟掉；還是太多就丟最舊的。"""
        self._missing_kids = {k: until for k, until in self._missing_kids.items() if now < until}
        while len(self._missing_kids) >= MISSING_KIDS_KEPT:
            del self._missing_kids[next(iter(self._missing_kids))]
        self._missing_kids[kid] = now + JWKS_RETRY_SECONDS


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error") or "")[:40]
    except (ValueError, AttributeError):
        return ""


def _is_user_id(subject) -> bool:
    """router 的 sub 是 user id 的十進位字串。"""
    return isinstance(subject, str) and subject.isascii() and subject.isdigit()
