"""真的 router 的學生登入（`openid student`，road-test ADR 0004）：對照 token 交換和 Student ID Token 的回應範例。

tests/contracts/oauth-token/student-accepted.json 從 vans_coding_router 的 docs/contracts 複製（router commit 930679b），
id-token/student-claims.json 和 teacher-claims.json 從 router commit 3736716 複製（有 nonce，router ADR 0110）。
測試用自己簽的 token、iat 和 exp 取代範例裡的值。ID token 的驗法和老師的一樣（JWKS、RS256／ES256、kid、iat、nonce），
那些情況在 test_router_teacher.py 也有測。
"""
import base64
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import jwt
import pytest

from road_test.web.oauth import LoginFailure, StudentGrant
from road_test.web.router import router_from_env

from test_router_teacher import EC_KEY, OTHER_KEY, RSA_KEY, public_jwk

CONTRACTS = Path(__file__).parent / "contracts"
SECRET = "oauth-client-secret-for-tests"
ENV = {"VCR_URL": "https://router.test/", "VCR_OAUTH_CLIENT_ID": "road-test", "VCR_OAUTH_CLIENT_SECRET": SECRET,
       "ROAD_TEST_PUBLIC_URL": "https://site.test/"}
REFUSED, UNAVAILABLE = LoginFailure("refused"), LoginFailure("unavailable")
EXP = int(time.time()) + 5400  # 這堂課的結束時間


def sample(folder: str, name: str) -> dict:
    return json.loads((CONTRACTS / folder / f"{name}.json").read_text(encoding="utf-8"))


NONCE = sample("id-token", "student-claims")["nonce"]  # 這次登入記下的 nonce


def student_token(key=RSA_KEY, kid: str = "k1", alg: str = "RS256", **changes) -> str:
    claims = {**sample("id-token", "student-claims"), "iat": int(time.time()), "exp": EXP, **changes}
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


class Http:
    """假的 router 的 HTTP 那一層：/oauth/token 回 token，/oauth/jwks 回 keys。"""

    def __init__(self, token=None, keys=None):
        self.token = token if token is not None else student_token()
        self.keys = keys if keys is not None else [public_jwk(RSA_KEY, "k1", "RS256")]
        self.asked: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if request.url.path == "/oauth/jwks":
            return httpx.Response(200, json={"keys": self.keys})
        if isinstance(self.token, Exception):
            raise self.token
        if isinstance(self.token, httpx.Response):
            return self.token
        return httpx.Response(200, json={**sample("oauth-token", "student-accepted"), "id_token": self.token})

    def router(self, env=ENV):
        return router_from_env(env, transport=httpx.MockTransport(self))


def test_the_login_url_asks_the_router_for_openid_student_with_pkce_and_a_nonce() -> None:
    url = urlsplit(Http().router().student_login_url("the-state", "the-challenge", "the-nonce"))
    query = {k: v[0] for k, v in parse_qs(url.query).items()}

    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://router.test/oauth/authorize"
    assert query == {"response_type": "code", "client_id": "road-test", "scope": "openid student",
                     "redirect_uri": "https://site.test/auth/callback", "state": "the-state",
                     "code_challenge": "the-challenge", "code_challenge_method": "S256", "nonce": "the-nonce"}


@pytest.mark.parametrize("key, alg", [(RSA_KEY, "RS256"), (EC_KEY, "ES256")])
def test_the_code_is_exchanged_for_a_verified_student_until_the_end_of_the_class(key, alg) -> None:
    http = Http(token=student_token(key, alg=alg), keys=[public_jwk(key, "k1", alg)])

    grant = http.router().exchange_student_code("the-code", "the-verifier", NONCE)

    assert grant == StudentGrant(student_id=1234, class_id=56, class_session_id=789, expires=EXP, sid=9001)
    request = next(r for r in http.asked if r.url.path == "/oauth/token")
    assert (request.method, str(request.url)) == ("POST", "https://router.test/oauth/token")
    assert {k: v[0] for k, v in parse_qs(request.content.decode()).items()} == {
        "grant_type": "authorization_code", "code": "the-code", "code_verifier": "the-verifier",
        "redirect_uri": "https://site.test/auth/callback"}
    expected = base64.b64encode(f"road-test:{SECRET}".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}", "client secret 放標頭，不放網址"


@pytest.mark.parametrize("client_id, secret", [
    ("road-test", "with+plus"), ("road-test", "100%25off"), ("road-test", "a:b c/d=é"), ("road+test:1", "plain"),
])
def test_client_credentials_survive_the_routers_decoding(client_id: str, secret: str) -> None:
    """RFC 6749 §2.3.1：先表單編碼再放進 Basic；這裡照 router 的 oauth_use_case.py 解回來。"""
    http = Http(token=student_token(aud=client_id))
    env = {**ENV, "VCR_OAUTH_CLIENT_ID": client_id, "VCR_OAUTH_CLIENT_SECRET": secret}

    assert isinstance(http.router(env).exchange_student_code("the-code", "the-verifier", NONCE), StudentGrant)

    request = next(r for r in http.asked if r.url.path == "/oauth/token")
    scheme, _, encoded = request.headers["Authorization"].partition(" ")
    raw_id, raw_secret = base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
    assert scheme == "Basic"
    assert (unquote_plus(raw_id), unquote_plus(raw_secret)) == (client_id, secret)


def test_a_code_the_router_refuses_is_a_failed_login() -> None:
    http = Http(token=httpx.Response(400, json=sample("oauth-token", "invalid-grant")))

    assert http.router().exchange_student_code("used-code", "v", NONCE) == REFUSED


@pytest.mark.parametrize("token", [
    pytest.param(lambda: student_token(OTHER_KEY), id="signed-by-another-key"),
    pytest.param(lambda: student_token(aud="another-client"), id="wrong-audience"),
    pytest.param(lambda: student_token(iss="https://evil.test"), id="wrong-issuer"),
    pytest.param(lambda: student_token(exp=int(time.time()) - 3600), id="expired"),
    pytest.param(lambda: student_token(exp=None), id="no-expiry"),
    pytest.param(lambda: student_token(sub=None), id="no-subject"),
    pytest.param(lambda: student_token(sub="not-a-number"), id="subject-not-a-user-id"),
    pytest.param(lambda: student_token(class_id=None), id="no-class"),
    pytest.param(lambda: student_token(class_session_id=None), id="no-class-session"),
    pytest.param(lambda: student_token(class_session_id="789"), id="class-session-not-an-integer"),
    pytest.param(lambda: student_token(kid="unknown"), id="unknown-key-id"),
    pytest.param(lambda: student_token(iat=None), id="no-issued-at"),
    pytest.param(lambda: student_token(iat=int(time.time()) + 3600), id="issued-in-the-future"),
    pytest.param(lambda: student_token(nonce=None), id="no-nonce"),
    pytest.param(lambda: student_token(sid=None), id="no-sid"),
    pytest.param(lambda: student_token(sid="9001"), id="sid-not-an-integer"),
    pytest.param(lambda: student_token(nonce="another-sign-in"), id="nonce-of-another-sign-in"),
    pytest.param(lambda: "not.a.token", id="garbage"),
])
def test_a_student_id_token_that_does_not_verify_is_a_failed_login(token, caplog) -> None:
    assert Http(token=token()).router().exchange_student_code("the-code", "v", NONCE) == REFUSED
    assert any(r.levelno >= logging.ERROR for r in caplog.records), "要留一筆 ERROR，維運才知道"
    for secret in ("the-code", NONCE, "another-sign-in"):
        assert secret not in caplog.text, "記錄不帶授權碼和 nonce"


def test_the_same_token_does_not_sign_in_a_student_whose_sign_in_has_another_nonce() -> None:
    assert Http().router().exchange_student_code("the-code", "v", "the-nonce-of-this-sign-in") == REFUSED


def test_a_teacher_id_token_is_not_a_student_login() -> None:
    """老師的 ID token 沒有課堂：不能拿來當學生登入。"""
    teacher = {**sample("id-token", "teacher-claims"), "aud": "road-test", "iat": int(time.time()), "exp": EXP}
    token = jwt.encode(teacher, RSA_KEY, algorithm="RS256", headers={"kid": "k1"})

    assert Http(token=token).router().exchange_student_code("the-code", "v", NONCE) == REFUSED


@pytest.mark.parametrize("answer", [
    httpx.Response(401, json=sample("oauth-token", "invalid-client")),
    httpx.Response(503),
    httpx.Response(200, json={"token_type": "Bearer"}),
    httpx.Response(200, text="not json"),
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("too slow"),
])
def test_a_router_that_cannot_complete_the_exchange_is_unavailable(answer, caplog) -> None:
    assert Http(token=answer).router().exchange_student_code("the-code", "the-verifier", NONCE) == UNAVAILABLE
    logged = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
    assert logged, "要留一筆 ERROR，維運才知道登入壞了"
    for secret in (SECRET, "the-code", "the-verifier"):
        assert secret not in logged
