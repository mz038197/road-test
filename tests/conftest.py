"""路考網站測試共用的東西：小路考、假偵測器、假的 router、交件的小幫手。

假偵測器不讀真的 ONNX：交上去的「模型」是一份 JSON，寫好類別名稱和每一幀要回傳的框。
寫壞的 JSON 就當成讀不進來的模型。這樣每個測試看交了什麼，就知道偵測器會框出什麼。
"""
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from road_test.detector import ModelRejected
from road_test.web.app import RoadTest, create_app
from road_test.web.oauth import OAuthClient, TeacherGrant
from road_test.web.router import FakeRouter, RealRouter, student_session_key
from road_test.web.student_check import Identity, StudentCheck
from road_test.web.teacher_classes import TeacherClasses

CLASSES = ["car", "pedestrian", "bicyclist", "sign"]
PED = [100, 100, 140, 200]
CAR = [300, 200, 400, 260]
GHOST = [600, 50, 640, 130]

# 小路考：10 幀的影片，第 2、5、8 幀是計分幀（每秒一幀，fps = 3）。
# 行人第 2 幀起就是必看，一直到第 5 幀；車第 8 幀才出現。
MINI = {
    "sequence": "Mini", "width": 960, "height": 720, "fps": 3,
    "frames": [
        {"name": "Mini_f00002.png", "frame": 2, "objects": [{"cls": "pedestrian", "box": PED, "relevant": True}]},
        {"name": "Mini_f00005.png", "frame": 5, "objects": [{"cls": "pedestrian", "box": PED, "relevant": True}]},
        {"name": "Mini_f00008.png", "frame": 8, "objects": [{"cls": "car", "box": CAR, "relevant": True}]},
    ],
}
FRAME_COUNT = 10


class FakeDetector:
    def __init__(self, path: Path):
        try:
            spec = json.loads(Path(path).read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ModelRejected("模型讀不進來，請確認上傳的是匯出的 .onnx 檔。") from e
        self.names = spec["names"]
        self.boxes = spec.get("boxes", {})
        self.crash = spec.get("crash", False)

    def detect(self, video: Path, frames):
        if self.crash:
            raise RuntimeError("ONNX Runtime 爆掉了")
        for n in frames:
            yield n, [{"cls": c, "box": b, "conf": conf} for c, b, conf in self.boxes.get(str(n), [])]


def model(boxes: dict | None = None, names: list[str] = CLASSES, crash: bool = False) -> bytes:
    """假模型：boxes = {影片幀號: [(類別, 框, 信心分數), ...]}；crash：收件時正常、偵測時才出錯。"""
    boxes = {str(k): v for k, v in (boxes or {}).items()}
    return json.dumps({"names": names, "boxes": boxes, "crash": crash}).encode()


# 學生：假的 router 的 Student Check 依 (student_id, class_session_id) 回答 router 的合約範例檔
# （tests/contracts/student-check/，複製自 router 的 docs/contracts/student-check/）
CONTRACTS = Path(__file__).parent / "contracts" / "student-check"
STUDENT = Identity(1234, 56, 789, "小明")              # 56 班的學生
CLASSMATE = Identity(1235, 56, 789, "小華")
THIRD_STUDENT = Identity(1236, 56, 789, "小美")
OTHER_CLASS_STUDENT = Identity(2001, 57, 790, "別班的")  # 57 班的學生
DOWN_STUDENT = Identity(1299, 56, 789, "")             # router 問到這個學生時回 503
ENDED_STUDENT = Identity(1298, 56, 788, "")            # router 說他這堂課已經結束
# 老師的代號：signed_in() 用它拿老師 cookie
TEACHER_KEY, ADMIN_KEY, NO_CLASS_KEY = "teacher", "admin", "teacher-without-classes"
ALL_CLASSES = [{"id": 56, "name": "週一 程式設計"}, {"id": 57, "name": "週三 進階班"}, {"id": 58, "name": "週五 別人的班"}]


def contract(name: str) -> dict:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def accepted(student: Identity) -> dict:
    """router 的 Student Check 對這個學生的通過回應。"""
    return {**contract("accepted"), "student_id": student.student_id, "class_id": student.class_id,
            "class_session_id": student.class_session_id, "display_name": student.display_name}


def router_answers() -> dict[tuple[int, int], dict]:
    answers = {student_session_key(s): accepted(s) for s in (STUDENT, CLASSMATE, THIRD_STUDENT, OTHER_CLASS_STUDENT)}
    answers[student_session_key(ENDED_STUDENT)] = contract("refused")
    return answers


def teacher_contract(name: str) -> dict:
    path = CONTRACTS.parent / "teacher-classes" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


# 老師的 router user id（teacher-classes 的回答）
TEACHER_ID, ADMIN_ID, NO_CLASS_ID = 42, 1, 77
TEACHERS = {
    TEACHER_ID: teacher_contract("accepted"),
    ADMIN_ID: {**teacher_contract("accepted"), "user_id": ADMIN_ID, "is_admin": True, "classes": ALL_CLASSES},
    NO_CLASS_ID: {**teacher_contract("accepted"), "user_id": NO_CLASS_ID, "classes": []},
}


def fake_router(answers: dict | None = None, student_check_clock=None, asked: list | None = None) -> RealRouter:
    """假的 router：只換掉 HTTP 那一層，網站自己的 Student Check 用戶端（快取、記錄、錯誤處理）照樣跑。
    answers 是 {(student_id, class_session_id): Student Check 的回應}，可以在測試中改。
    asked 有給的話，記下每個 Student Check 和 Teacher Classes 請求的路徑和本文。"""
    answers = router_answers() if answers is None else answers

    def http(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if asked is not None:
            asked.append({"path": request.url.path, **body})
        if request.url.path == "/internal/teacher-classes":
            answer = TEACHERS.get(body["user_id"])
            return httpx.Response(200, json=answer or teacher_contract("refused"))
        assert request.url.path == "/internal/student-check", request.url
        key = (body["student_id"], body["class_session_id"])
        if key == student_session_key(DOWN_STUDENT):
            return httpx.Response(503)
        return httpx.Response(200, json=answers.get(key, {**contract("refused"), "reason": "invalid",
                                                           "message": "無效的 API 金鑰"}))

    transport = httpx.MockTransport(http)
    clock = {"clock": student_check_clock} if student_check_clock else {}
    return RealRouter(StudentCheck("https://router.test", "road-test-credential", transport=transport, **clock),
                      OAuthClient("https://router.test", "road-test", "client-secret", "https://site.test",
                                  transport=transport),
                      TeacherClasses("https://router.test", "road-test-credential", transport=transport))


def bearer(key) -> dict:
    return {"Authorization": f"Bearer {key}"}


# 測試站的網址。瀏覽器從網站自己的頁面送出 POST、PUT 時會帶 Origin，測試的用戶端也一律帶上（VC-170）
SITE = "https://testserver"
SAME_SITE = {"Origin": SITE}

# 測試站共用的 cookie 簽章密語；老師和學生的 cookie 都是走一次真的登入流程拿到的（見 cookie_jar）
TEACHER_COOKIE_SECRET = "teacher-cookie-secret-for-tests"
TEACHER_USERS = {TEACHER_KEY: TEACHER_ID, ADMIN_KEY: ADMIN_ID, NO_CLASS_KEY: NO_CLASS_ID}
_teacher_cookies: dict[int, str] = {}
_student_cookies: dict[Identity, str] = {}
_login: dict = {}


@pytest.fixture(scope="session", autouse=True)
def cookie_jar(tmp_path_factory):
    """每位測試老師登入一次，留下 cookie；學生第一次用到時登入一次。後面的測試帶 cookie 進來，不用每次跑登入。"""
    data = tmp_path_factory.mktemp("login")
    (data / "answers").mkdir()
    router = FakeRouter({})
    app = create_app(data, load_detector=FakeDetector, workers=0, router=router,
                     cookie_secret=TEACHER_COOKIE_SECRET,
                     road_tests={"mock": RoadTest("mock", "Mini", FRAME_COUNT)})
    with TestClient(app, base_url=SITE, headers=SAME_SITE, follow_redirects=False) as c:
        _login.update(router=router, client=c)
        for user_id in TEACHER_USERS.values():
            router.teacher_login_as = TeacherGrant(user_id, "測試老師", sid=7000 + user_id)
            c.get(c.get("/auth/teacher/login").headers["location"])
            _teacher_cookies[user_id] = c.cookies["road_test_teacher"]
            c.cookies.clear()
        yield


def as_student(student: Identity) -> dict:
    """登入的學生：網站自己簽章的學生 cookie（到期是這堂課結束，假的 router 給 3 小時）。"""
    if student not in _student_cookies:
        c = _login["client"]
        _login["router"].login_as = student
        c.get(c.get("/auth/student/login").headers["location"])
        _student_cookies[student] = c.cookies["road_test_student"]
        c.cookies.clear()
    return {"Cookie": f"road_test_student={_student_cookies[student]}"}


def signed_in(who) -> dict:
    """這個人的憑證：老師帶老師 cookie，學生帶學生 cookie。"""
    if who in TEACHER_USERS:
        return {"Cookie": f"road_test_teacher={_teacher_cookies[TEACHER_USERS[who]]}"}
    return as_student(who)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / "answers").mkdir()
    (tmp_path / "answers" / "Mini.json").write_text(json.dumps(MINI), encoding="utf-8")
    return tmp_path


@pytest.fixture
def open_site(data_dir: Path):
    """開一個路考網站（同一個路考資料夾可以開很多次，當成重開機）。"""
    opened = []

    def open_(**options) -> TestClient:
        options.setdefault("router", fake_router())
        options.setdefault("cookie_secret", TEACHER_COOKIE_SECRET)
        app = create_app(data_dir, load_detector=FakeDetector,
                         road_tests={"mock": RoadTest("mock", "Mini", FRAME_COUNT),
                                     "final": RoadTest("final", "Mini", FRAME_COUNT)}, workers=0, **options)
        c = TestClient(app, base_url=SITE, headers=SAME_SITE)  # 登入的 cookie 是 Secure，只在 https 送出
        c.__enter__()
        opened.append(c)
        return c

    yield open_
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def client(open_site) -> TestClient:
    return open_site()


# 交件測試用的班級：56 班（TEACHER_KEY 管）有 01、02、03 三組，每組一個學生
STUDENTS = {"01": STUDENT, "02": CLASSMATE, "03": THIRD_STUDENT}
CLASS_ID = 56


def seat(client: TestClient) -> None:
    """老師替 56 班建好 01、02、03 組，每個學生選進自己那組（已經建好就不再建）。"""
    if client.get(f"/api/teacher/classes/{CLASS_ID}", headers=signed_in(TEACHER_KEY)).json()["groups"]:
        return
    for group, key in STUDENTS.items():
        gid = client.post(f"/api/teacher/classes/{CLASS_ID}/groups", json={"name": group},
                          headers=signed_in(TEACHER_KEY)).json()["id"]
        joined = client.post("/api/student/group", json={"group_id": gid}, headers=as_student(key))
        assert joined.status_code == 201, joined.text


def submit(client: TestClient, group: str = "01", content: bytes | None = None,
           filename: str = "best.onnx", conf: float | None = None, kind: str = "mock", confirm: bool = True):
    """這組的學生交件。正式路考預設勾了「交了就不能重交」的確認（confirm=False 就是沒勾）。"""
    seat(client)
    data = {"kind": kind}
    if conf is not None:
        data["conf"] = str(conf)
    if kind == "final" and confirm:
        data["confirm"] = "true"
    return client.post("/api/submissions", data=data, headers=as_group(group),
                       files={"model": (filename, content or model(), "application/octet-stream")})


def run_queue(client: TestClient) -> None:
    """把排隊的路考全部跑完（測試裡不開背景 worker）。"""
    client.app.state.worker.run_until_idle()


def as_group(group: str) -> dict:
    """這組的學生的 cookie。"""
    return as_student(STUDENTS[group])


def records(client: TestClient, group: str) -> list[dict]:
    """這組的路考紀錄（學生看的），新的在前面。"""
    seat(client)
    response = client.get("/api/student/records", headers=as_group(group))
    assert response.status_code == 200, response.text
    return response.json()


def set_final(client: TestClient, is_open: bool):
    """老師開關 56 班的正式路考。"""
    seat(client)
    return client.put(f"/api/teacher/classes/{CLASS_ID}/final", json={"open": is_open},
                      headers=signed_in(TEACHER_KEY))

