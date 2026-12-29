"""路考網站（FastAPI）：交件、排隊、成績、路考紀錄，前端是 static/ 裡的純 HTML、JS、CSS。

啟動：`uv run road-test-site`（見 main.py），資料夾由 ROAD_TEST_DATA 指定。
"""
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import secrets
import sqlite3
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from road_test import paths
from road_test.detector import CLASSES, Detector, ModelRejected
from road_test.web.login import (ADMIN_PATH, ATTEMPT_NOTICES, NOTICE_HEADER, NOTICES, OLD_CLASSROOM_COOKIE,
                                 StudentCookie, TeacherCookie, TeacherSession, back_home, clear_marker,
                                 clear_old_classroom_cookie, clear_student_cookie, clear_teacher_cookie, has_marker,
                                 login_routes, require_student)
from road_test.web.origin import OriginCheck, refused_origin
from road_test.web.router import Router
from road_test.web.router_client import UNAVAILABLE_REASON, Refusal
from road_test.web.student_check import Identity
from road_test.web.teacher_classes import ClassRef, ManagedClasses
from road_test.web.upload_limit import UploadLimit
from road_test.web.results import score_result
from road_test.web.settings import DEFAULT_MAX_UPLOAD_MB
from road_test.web.store import AlreadyMember, Busy, DuplicateGroup, Member, NoFinalLeft, NoSuchGroup, NotMember, Store
from road_test.web.worker import Worker

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
PAGES = Path(__file__).parent / "pages"  # 要由伺服器判斷登入的頁面（首頁、委託頁、後台）
# 首頁要用的；其他前端檔案都要登入。home-0016E5.webp 是首頁的行車畫面：訓練影片 0016E5 第 7800 幀
PUBLIC_FILES = frozenset({"style.css", "common.js", "header.js", "logo.svg", "home-0016E5.webp"})
mimetypes.add_type("image/webp", ".webp")  # Windows 的登錄檔常常沒有 .webp，不加會送成 application/octet-stream
SIGNED_OUT_ACTIONS = ('<p><a class="button" href="/auth/student/login">登入</a></p>'
                      '<p class="hint">用老師給的邀請碼登入，再用暱稱或 Google 確認身分。</p>')
STUDENT_ACTIONS = '<p><a class="button" href="/brief">進入路考</a></p>'
TEACHER_ENTRY = '<a href="/admin">進入後台</a>'  # 首頁標題列右上角，只有老師 cookie 有效時才放進頁面
KIND_NAMES = {"mock": "模擬路考", "final": "正式路考"}
TRAINING_VIDEO = "0016E5"  # 訓練影片，在路考資料夾的 videos/ 裡；不會出現在路考裡
_NOT_ASKED = object()  # 這次請求還沒問過 Teacher Classes
VIDEO_URL_HOURS = 6  # 路考影片網址幾小時後失效（結果頁每次拿成績都會拿到新的網址）
NOT_OPEN = "這一班還沒開放路考"  # 班級還沒建立組別時學生看到的
STUDENTS_ONLY = "只有學生能交件。老師沒有組別，要示範交件請用邀請碼以學生身分登入。"
STUDENTS_ONLY_HEADER = "X-Students-Only"  # 交件頁看到這個標頭，就告訴老師只有學生能交件，不導回首頁
CONTENT_SECURITY_POLICY = "script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"


@dataclass(frozen=True)
class RoadTest:
    kind: str          # "mock"（模擬路考）或 "final"（正式路考）
    sequence: str      # 影片／答案的名稱，例如 0006R0
    frame_count: int   # 影片一共幾幀


@dataclass(frozen=True)
class Viewer:
    """誰在看：學生看自己選的組，老師看自己能管理的班級（road-test ADR 0003）；老師示範學生流程時兩個都有。"""
    member: Member | None = None
    classes: frozenset[int] = frozenset()

    def can_manage_row(self, row) -> bool:
        return row["class_id"] in self.classes

    def can_see_row(self, row) -> bool:
        """這次交件看不看得到：只給同組的組員和管這個班級的老師（還沒選組的學生什麼都看不到）。"""
        return self.can_manage_row(row) or (self.member is not None and row["group_id"] == self.member.group_id)


def check_classes(names) -> None:
    names, wanted = set(names), set(CLASSES)

    def listed(items: set[str]) -> str:
        items = sorted(items)
        if len(items) > 6:  # 例如交了 COCO 的模型，80 類全列出來太長
            return f"{'、'.join(items[:6])} 等 {len(items)} 類"
        return "、".join(items) or "無"

    if names != wanted:
        extra, missing = listed(names - wanted), listed(wanted - names)
        raise ModelRejected(f"模型的類別名稱跟標註規範不一樣：多了 {extra}，少了 {missing}。"
                            "類別名稱要是 car、pedestrian、bicyclist、sign（大小寫要一樣），請回 Roboflow 改好後重新訓練。")


def _video_key(data_dir: Path) -> bytes:
    """影片網址簽章用的金鑰，放在路考資料夾（video.key），第一次啟動時產生，重開機後舊網址照樣能用。"""
    path = data_dir / "video.key"
    if not path.exists():
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    return bytes.fromhex(path.read_text(encoding="utf-8").strip())


def create_app(data_dir: Path, load_detector: Callable[[Path], Detector], road_tests: dict[str, RoadTest], *,
               workers: int, router: Router, fill_chunk: int = 500, student_dir: Path | None = None,
               clock: Callable[[], float] = time.time, cookie_secret: str | None = None,
               max_upload_bytes: int = DEFAULT_MAX_UPLOAD_MB * 1_000_000, public_url: str | None = None) -> FastAPI:
    """data_dir：路考資料夾；load_detector：讀模型檔的函式（讀不進來要丟 ModelRejected）；
    road_tests：{"mock": RoadTest, "final": RoadTest}；workers：背景 worker 數（main 用 settings.from_env 的預設），0 就不開（測試自己跑 run_until_idle）；
    student_dir：發給學生的訓練程式（預設 paths.student_dir()）；clock：現在幾秒（測試換成假時鐘）；
    max_upload_bytes：交件的大小上限（超過回 413，見 upload_limit.py）；
    router：router 介面，跟 router 打交道的事都經過它（見 router.py；main 依環境選，測試接假的 router）；
    cookie_secret：老師、學生和登入途中 cookie 共用的簽章密語（ROAD_TEST_TEACHER_COOKIE_SECRET，正式環境由 main
    要求一定要有）；沒給就每次啟動隨機產生（本機開發），重啟後老師和學生要重新登入。
    public_url：網站的公開網址（ROAD_TEST_PUBLIC_URL），寫入請求的 Origin 要等於它的 origin（見 origin.py）；
    沒給就用請求自己的網址（本機開發和測試）。
    """
    signing_secret = (cookie_secret or secrets.token_hex(32)).encode()
    teacher_cookie = TeacherCookie(signing_secret)
    student_cookie = StudentCookie(signing_secret, clock)
    data_dir = Path(data_dir)
    student_dir = Path(student_dir) if student_dir else paths.student_dir()
    store = Store(data_dir)
    worker = Worker(store, load_detector, data_dir, fill_chunk=fill_chunk)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker.start(workers)
        yield
        worker.stop()

    app = FastAPI(title="路考網站", lifespan=lifespan)
    app.state.store = store
    app.add_middleware(UploadLimit, max_bytes=max_upload_bytes)
    app.state.worker = worker
    origin_check = OriginCheck(public_url)

    # 先登記的 middleware 在裡層：Origin 檢查在 CSP 裡面（被拒的回應也有 CSP），在大小上限外面（不讀本文就拒絕）
    @app.middleware("http")
    async def refuse_writes_from_other_sites(request: Request, call_next):
        # VC-170：老師、學生的寫入和登出都要從網站自己的頁面送出（SameSite=Lax 擋不住別的 *.vanscoding.com）
        if not origin_check.allows(request):
            return refused_origin()
        return await call_next(request)

    @app.middleware("http")
    async def content_security_policy(request: Request, call_next):
        # 只跑網站自己的 script，不載入第三方、不跑 inline script
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        return response

    @app.middleware("http")
    async def drop_the_old_classroom_cookie(request: Request, call_next):
        # ADR 0004：舊的課堂金鑰 cookie 一看到就刪掉。它不算登入，網站也不拿它去換新的 cookie
        response = await call_next(request)
        if OLD_CLASSROOM_COOKIE in request.cookies:
            clear_old_classroom_cookie(response)
        return response

    @app.middleware("http")
    async def clear_a_refused_teacher(request: Request, call_next):
        # Teacher Classes 拒絕了這個老師 cookie（包括 signed_out）：這次的回應順便清掉它（router ADR 0114）
        response = await call_next(request)
        if getattr(request.state, "teacher_refused", False):
            clear_teacher_cookie(response)
        return response

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        # 記在 road_test 底下才會送到 vans-signals（見 signals.py）；不記查詢字串，網址上可能有簽章
        log.error("%s %s 出錯", request.method, request.url.path, exc_info=exc)
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    video_key = _video_key(data_dir)

    def video_signature(row, expires: int) -> str:
        """影片網址的簽章：綁定這次路考（編號＋上傳時間）和到期時間，改網址上的到期時間簽章就對不上。"""
        message = f"{row['id']}:{row['sequence']}:{row['uploaded_at']}:{expires}".encode()
        return hmac.new(video_key, message, hashlib.sha256).hexdigest()[:32]

    def video_url(row) -> str:
        expires = int(clock()) + VIDEO_URL_HOURS * 3600
        return f"/api/submissions/{row['id']}/video?e={expires}&t={video_signature(row, expires)}"

    def asked_teacher_classes(request: Request) -> tuple[TeacherSession, ManagedClasses | Refusal] | None:
        """老師 cookie 和 Teacher Classes 的回答（帶 sid，通過的留 60 秒，router ADR 0114）。沒有老師 cookie 時是 None。
        一次請求只問 router 一次。router 拒絕（包括 signed_out）時，這次的回應清掉老師 cookie；router 連不上時 cookie 留著。"""
        asked = getattr(request.state, "teacher_classes", _NOT_ASKED)
        if asked is _NOT_ASKED:
            session = teacher_cookie.read(request)
            asked = None if session is None else (session, router.teacher_classes(session.user_id, session.sid))
            if asked is not None and isinstance(asked[1], Refusal) and not asked[1].is_outage:
                request.state.teacher_refused = True
            request.state.teacher_classes = asked
        return asked

    def signed_in_teacher(request: Request) -> TeacherSession | None:
        """登入的老師：老師 cookie 加 Teacher Classes。router 拒絕就當成沒登入；router 連不上時照舊算登入。"""
        asked = asked_teacher_classes(request)
        if asked is None:
            return None
        session, answer = asked
        if isinstance(answer, Refusal) and not answer.is_outage:
            return None
        return session

    def not_signed_in() -> HTTPException:
        return HTTPException(401, NOTICES["login_required"], headers={NOTICE_HEADER: "login_required"})

    def teacher(request: Request) -> TeacherSession:
        """老師要有網站自己簽章的老師 cookie，Teacher Classes 也要接受它；學生 cookie 和 Authorization 標頭都進不了後台。"""
        session = signed_in_teacher(request)
        if session is None:
            raise not_signed_in()
        return session

    def classes_of(request: Request) -> ManagedClasses:
        """登入老師能管理的班級：用這次請求已經問過的 Teacher Classes 回答。"""
        session_and_answer = asked_teacher_classes(request)
        if session_and_answer is None:
            raise not_signed_in()
        answer = session_and_answer[1]
        if isinstance(answer, Refusal):
            if answer.is_outage:
                raise HTTPException(503, answer.message)
            raise not_signed_in()
        return answer

    def managed(request: Request, session: TeacherSession = Depends(teacher)) -> ManagedClasses:
        """router 的 teacher-classes 說這位老師能管哪些班級（admin 是所有班級）；一個都沒有就不能用後台。"""
        answer = classes_of(request)
        if not answer.is_admin and not answer.classes:
            raise HTTPException(403, "你沒有可管理的班級")
        return answer

    def student(request: Request) -> Identity:
        """登入的學生（學生 cookie 加 Student Check，ADR 0004）：只能在自己的 class_id 裡選組、交件、看自己這組。"""
        try:
            return require_student(request, identify(request))
        except HTTPException as refused:
            if refused.status_code != 401 or signed_in_teacher(request) is None:
                raise
            # 老師是登入的，只是不是學生：別導回首頁說「請先登入」。失效的學生 cookie 照樣清掉
            headers = {STUDENTS_ONLY_HEADER: "1"}
            if "Set-Cookie" in refused.headers:
                headers["Set-Cookie"] = refused.headers["Set-Cookie"]
            raise HTTPException(403, STUDENTS_ONLY, headers=headers) from None

    def identify(request: Request) -> Identity | Refusal | None:
        """問 Student Check 學生 cookie 裡的學生還有沒有效；每次通過都讓組員的顯示名稱跟著 router（ADR 0004）。"""
        session = student_cookie.read(request)
        if session is None:
            return None
        who = router.check_student(session.student_id, session.class_session_id, session.sid)
        if isinstance(who, Identity) and who.display_name:
            store.update_display_name(who.class_id, who.student_id, who.display_name)
        return who

    def student_label(student_id: int) -> str:
        """router 還沒給顯示名稱時用的名字。"""
        return f"學生 {student_id}"

    def class_state(class_id: int) -> dict:
        is_open = store.class_final_open(class_id)
        return {"final_open": is_open, "kinds": [
            {"kind": k, "name": KIND_NAMES[k], "open": (k == "final") == is_open} for k in road_tests]}

    @app.get("/api/me")
    def who_am_i(request: Request, response: Response):
        """標題列要顯示的身分，不回 401。學生被拒就清掉學生 cookie；router 連不上時留著 cookie，並帶上要顯示的原因。"""
        response.headers["Cache-Control"] = "no-store"
        who = identify(request)
        if isinstance(who, Refusal) and not who.is_outage:
            clear_student_cookie(response)
        session = signed_in_teacher(request)
        if session is not None:
            return {"role": "teacher", "display_name": session.display_name}
        if isinstance(who, Refusal) and who.is_outage:
            return {"role": None, "message": NOTICES[UNAVAILABLE_REASON]}
        if not isinstance(who, Identity):
            return {"role": None}
        row = store.member(who.class_id, who.student_id)
        name = who.display_name or (row["display_name"] if row else student_label(who.student_id))
        return {"role": "student", "display_name": name, "group_name": row["group_name"] if row else None}

    @app.get("/api/student")
    def student_state(who: Identity = Depends(student)):
        """學生進來時看的：自己班級的組別、自己選了哪一組、哪一種路考現在收件、這組還剩幾次正式路考。"""
        groups = store.class_groups(who.class_id)
        row, member = membership(who)
        return {"class_id": who.class_id, "student_id": who.student_id,
                "groups": [{"id": g["id"], "name": g["name"]} for g in groups],
                "message": "" if groups else NOT_OPEN,
                "member": member_view(row), "members": group_members(row), **class_state(who.class_id),
                "finals_left": member and store.finals_left(member)}

    def membership(who: Identity) -> tuple[sqlite3.Row | None, Member | None]:
        """這個學生在自己班級選的組：組員資料列（含組名）和 Member；還沒選組兩個都是 None。"""
        row = store.member(who.class_id, who.student_id)
        return row, row and Member(who.class_id, row["group_id"], who.student_id)

    def member_view(row) -> dict | None:
        return row and {"group_id": row["group_id"], "group_name": row["group_name"], "display_name": row["display_name"]}

    def group_members(row) -> list[str]:
        """自己這組全部組員的顯示名稱（含自己）；還沒選組是空的。"""
        if row is None:
            return []
        return [m["display_name"] for m in store.members(row["class_id"]) if m["group_id"] == row["group_id"]]

    def joined_member(who: Identity) -> Member:
        _row, member = membership(who)
        if member is None:
            raise HTTPException(409, "請先選組別，選好之後才能交件、看路考紀錄。")
        return member

    @app.get("/api/student/records")
    def student_records(who: Identity = Depends(student)):
        """自己這組的路考紀錄，新的在前面。"""
        return [{**summary(r), "display_name": r["display_name"]}
                for r in store.of_class_group(joined_member(who).group_id)]

    class Join(BaseModel):
        group_id: int

    @app.post("/api/student/group", status_code=201)
    def join_group(body: Join, who: Identity = Depends(student)):
        """第一次進來選組，之後鎖定；選錯由老師改。只能選自己班級的組。顯示名稱是 router 給的，
        還沒部署 display_name 的 router 不給名字時先用學生編號，之後 Student Check 時會更新。"""
        name = who.display_name or student_label(who.student_id)
        try:
            return member_view(store.join(who.class_id, who.student_id, body.group_id, name))
        except NoSuchGroup:
            raise HTTPException(404, "你的班級沒有這個組別。") from None
        except AlreadyMember:
            raise HTTPException(409, "你已經選過組別了，選錯請找老師改。") from None

    def viewer(request: Request) -> Viewer:
        """老師 cookie 看自己能管理的班級（後台播放任一組用）；學生 cookie 看自己選的組。Authorization 一律不看。
        老師同時用學生身分示範時，兩邊都看得到。"""
        session = signed_in_teacher(request)
        if session is None:
            return Viewer(member=membership(student(request))[1])
        who = identify(request)
        return Viewer(member=membership(who)[1] if isinstance(who, Identity) else None,
                      classes=frozenset(c.id for c in classes_of(request).classes))

    def visible(submission_id: int, who: Viewer):
        row = store.get(submission_id)
        if row is None or not who.can_see_row(row):
            raise HTTPException(404, "找不到這次路考。")
        return row

    def summary(row) -> dict:
        result = json.loads(row["result"]) if row["result"] else None
        return {
            "id": row["id"], "group": row["group_name"],
            "class_id": row["class_id"], "group_id": row["group_id"], "student_id": row["student_id"], "kind": row["kind"], "kind_name": KIND_NAMES[row["kind"]],
            "sequence": row["sequence"], "conf": row["conf"], "conf_locked": row["kind"] == "final",
            "filename": row["filename"],
            "status": row["status"], "score": result["score"] if result else None, "error": row["error"],
            "uploaded_at": row["uploaded_at"], "started_at": row["started_at"],
            "scored_at": row["scored_at"], "done_at": row["done_at"],
        }

    class FinalSwitch(BaseModel):
        open: bool

    @app.post("/api/submissions", status_code=201)
    def submit(kind: str = Form("mock"), conf: float = Form(0.35), confirm: bool = Form(False),
               model: UploadFile = File(), who: Identity = Depends(student)):
        """交件。正式路考要 confirm=true（學生確認了「交了就不能重交」），交出的 CONF 就鎖定。

        交到自己選的班級組別：正式路考開關看班級、次數看組別。"""
        member = joined_member(who)
        is_open = store.class_final_open(member.class_id)
        if kind not in road_tests:
            raise HTTPException(400, f"{KIND_NAMES.get(kind, kind)}目前沒有開放。")
        # 以收到交件的時間為準：開關在這一刻是什麼就照什麼，收下之後老師再關也照樣跑完
        if kind == "final" and not is_open:
            raise HTTPException(400, "正式路考目前沒有開放，要等老師在課堂上開放才能交。")
        if kind == "mock" and is_open:
            raise HTTPException(400, "正式路考開放期間，模擬路考暫停收件，等老師關閉正式路考後再交。")
        if not 0.05 <= conf <= 1:
            raise HTTPException(400, "CONF 要在 0.05 到 1 之間。")
        if kind == "final" and not confirm:
            raise HTTPException(400, "正式路考交了就不能重交，請先勾選確認。")
        busy = HTTPException(409, "你們這組已經有一件路考在跑，等它跑完再交。")
        no_final = HTTPException(409, "你們這組的正式路考次數用完了。要重交請找老師加次數。")
        if kind == "final" and store.finals_left(member) <= 0:
            raise no_final
        if kind == "mock" and store.active(member):
            raise busy
        upload = store.models_dir / f"upload-{uuid.uuid4().hex}.tmp"
        with upload.open("wb") as f:
            while chunk := model.file.read(1 << 20):
                f.write(chunk)
        try:
            try:
                detector = load_detector(upload)
            except ModelRejected:
                raise
            except Exception as e:
                raise ModelRejected("模型讀不進來，請確認上傳的是訓練程式匯出的 .onnx 檔。") from e
            check_classes(detector.names)
            rt = road_tests[kind]
            sid = store.add(member, kind, rt.sequence, conf, model.filename or "", upload, rt.frame_count,
                            priority=1 if kind == "final" else 0)  # 正式路考插到模擬路考前面
        except ModelRejected as e:
            raise HTTPException(422, str(e)) from e
        except Busy:
            raise busy from None
        except NoFinalLeft:
            raise no_final from None
        finally:
            upload.unlink(missing_ok=True)
        worker.wake()
        return {"id": sid, "status": "queued", "position": store.position(sid)}

    @app.get("/api/submissions/{sid}")
    def submission(sid: int, who: Viewer = Depends(viewer)):
        """排隊與進度；有成績之後 result 是計分結果（見 results.score_result）。"""
        row = visible(sid, who)
        return {**summary(row), "can_manage": who.can_manage_row(row),
                "position": store.position(sid), "video_url": video_url(row),
                "progress": {"done": row["frames_done"], "total": row["frames_total"]},
                "result": json.loads(row["result"]) if row["result"] else None}

    @app.get("/api/submissions/{sid}/rescore")
    def rescore(sid: int, conf: float, who: Viewer = Depends(viewer)):
        """CONF 滑桿：用新的 CONF 重算存下來的框（低門檻 0.05 的全部框），回傳跟 result 一樣格式的成績。

        只是讓學生看看調 CONF 的效果：不重新偵測、不排隊、不改交件的成績。正式路考的 CONF 鎖定，不能重算。
        """
        row = visible(sid, who)
        if row["kind"] == "final":
            raise HTTPException(400, "正式路考的 CONF 交件時就鎖定了，不能重算。")
        if not row["result"]:
            raise HTTPException(409, "成績還沒出來，等成績出來再調 CONF。")
        if not 0.05 <= conf <= 1:
            raise HTTPException(400, "CONF 要在 0.05 到 1 之間。")
        answers = worker.answers(row["sequence"])
        frames = [f["frame"] for f in answers["frames"]]
        return score_result(answers, store.detections(sid, frames), conf)

    @app.get("/api/submissions/{sid}/detections")
    def detections(sid: int, who: Viewer = Depends(viewer)):
        """每一幀（含非計分幀）的偵測框，給播放用。還沒偵測的幀是 null。"""
        row = visible(sid, who)
        answers = worker.answers(row["sequence"])
        stored = store.detections(sid)
        return {
            "sequence": row["sequence"], "fps": answers["fps"], "width": answers["width"], "height": answers["height"],
            "classes": list(CLASSES), "box_format": ["x1", "y1", "x2", "y2", "conf", "class"],
            "scoring_frames": [f["frame"] for f in answers["frames"]],
            "frames": [stored.get(n) for n in range(row["frames_total"])],
        }

    @app.get("/api/submissions/{sid}/video")
    def video(sid: int, t: str = "", e: int = 0):
        """這次路考的影片，給結果頁的 <video> 播放（支援 Range，拖時間軸才順）。

        <video> 的權限放在網址的簽章 t 裡：看得到這次結果的人（自己這組、老師）
        才拿得到 video_url。網址 6 小時後失效（e 是到期時間）；簽章不對、過期一律 403，不透露有沒有這次路考。
        """
        row = store.get(sid)
        if row is None or e < clock() or not hmac.compare_digest(t, video_signature(row, e)):
            raise HTTPException(403, "影片網址不對或已經失效，請回結果頁重新整理。")
        path = worker.video(row["sequence"])
        if not path.is_file():
            raise HTTPException(404, "找不到路考影片，請通知老師。")
        return FileResponse(path, media_type="video/mp4")

    app.include_router(login_routes(router, clock, signing_secret, teacher_cookie, student_cookie))

    @app.get(ADMIN_PATH)
    def admin(request: Request):
        """後台：沒有老師 cookie 就轉到老師登入，登入後回到這一頁。"""
        if signed_in_teacher(request) is None:
            target = f"{ADMIN_PATH}?{request.url.query}" if request.url.query else ADMIN_PATH
            return RedirectResponse(f"/auth/teacher/login?{urlencode({'next': target})}", status_code=303,
                                    headers={"Cache-Control": "no-store"})
        return FileResponse(PAGES / "admin.html", media_type="text/html",
                            headers={"Cache-Control": "private, no-cache", "Vary": "Cookie"})

    @app.get("/teacher.html", include_in_schema=False)
    def old_back_office():
        return RedirectResponse(ADMIN_PATH, status_code=302)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, notice: str = ""):
        """首頁：沒登入只有網站名稱、說明和「登入」；學生看到「進入路考」，老師在標題列看到「進入後台」。
        router 故障時只說明原因，不放「登入」。提示條的文字只從 NOTICES 來。"""
        who = identify(request)
        is_teacher = signed_in_teacher(request) is not None
        outage = isinstance(who, Refusal) and who.is_outage
        refused = isinstance(who, Refusal) and not outage
        ended = refused or (who is None and has_marker(request))  # 課堂結束或登入失效，說一次就清掉標記
        if ended and not is_teacher and notice not in ATTEMPT_NOTICES:
            notice = "expired"
        if outage and not is_teacher:
            notice = UNAVAILABLE_REASON
        if is_teacher or outage:
            actions = ""
        else:
            actions = STUDENT_ACTIONS if isinstance(who, Identity) else SIGNED_OUT_ACTIONS
        response = home_page(notice, actions, TEACHER_ENTRY if is_teacher else "")
        if refused:
            clear_student_cookie(response)
        if ended:
            clear_marker(response)
        return response

    def home_page(notice: str, actions: str, account: str = "", status_code: int = 200) -> HTMLResponse:
        message = NOTICES.get(notice)
        html = (PAGES / "home.html").read_text(encoding="utf-8")
        html = html.replace("<!--notice-->", f'<p class="error" role="alert">{message}</p>' if message else "")
        html = html.replace("<!--actions-->", actions).replace("<!--account-->", account)
        return HTMLResponse(html, status_code=status_code, headers={"Cache-Control": "no-cache", "Vary": "Cookie"})

    def page_gate(request: Request) -> Response | None:
        """登入才看得到的頁面：放行回 None，不然回要給他看的回應。router 故障時留在原網址說明，不當成登出。"""
        if signed_in_teacher(request) is not None:
            return None
        who = identify(request)
        if isinstance(who, Identity):
            return None
        if isinstance(who, Refusal) and who.is_outage:
            return home_page(UNAVAILABLE_REASON, "", status_code=503)
        return back_home(request, who)

    @app.get("/index.html", include_in_schema=False)
    def old_home():
        return RedirectResponse("/", status_code=302)

    @app.get("/brief")
    def brief(request: Request):
        """委託頁：要登入（學生或老師）。Student Check 拒絕就清學生 cookie 回首頁；router 連不上時不清 cookie。"""
        return page_gate(request) or FileResponse(PAGES / "brief.html", media_type="text/html",
                                                  headers={"Cache-Control": "private, no-cache", "Vary": "Cookie"})

    @app.get("/check")
    def check(request: Request):
        """標註檢查頁：登入規則和委託頁相同。檢查在瀏覽器裡跑，主機不收標註資料。"""
        return page_gate(request) or FileResponse(PAGES / "check.html", media_type="text/html",
                                                  headers={"Cache-Control": "private, no-cache", "Vary": "Cookie"})

    def signed_in(request: Request) -> Identity | TeacherSession:
        """下載要登入（學生或老師）：沒登入或登入失效回 401（失效時清 cookie），router 連不上回 503、不清 cookie。"""
        return signed_in_teacher(request) or require_student(request, identify(request))

    # 委託頁的下載：要登入
    @app.get(f"/downloads/{TRAINING_VIDEO}.mp4", dependencies=[Depends(signed_in)])
    def training_video():
        """訓練影片：學生自己挑幀標註。支援 Range，下載中斷可以接著下。"""
        path = data_dir / "videos" / f"{TRAINING_VIDEO}.mp4"
        if not path.is_file():
            raise HTTPException(404, "找不到訓練影片，請通知老師。")
        return FileResponse(path, media_type="video/mp4", filename=path.name)

    @app.get("/downloads/train_yolo.py", dependencies=[Depends(signed_in)])
    def training_program():
        """本機訓練程式（Colab 版在 GitHub，委託頁用「在 Colab 開啟」連過去）。"""
        path = student_dir / "train_yolo.py"
        if not path.is_file():
            raise HTTPException(404, "找不到訓練程式，請通知老師。")
        return FileResponse(path, media_type="text/x-python; charset=utf-8", filename=path.name)

    @app.get("/downloads/label-sample.zip", dependencies=[Depends(signed_in)])
    def label_sample():
        """標註資料小範例：data.yaml、訓練分堆、驗證分堆，四類都有。"""
        folder = student_dir / "label-sample"
        if not folder.is_dir():
            raise HTTPException(404, "找不到標註資料範例，請通知老師。")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(folder.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(folder).as_posix())
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="label-sample.zip"'})

    def managed_class(class_id: int, who: ManagedClasses = Depends(managed)) -> ClassRef:
        klass = next((c for c in who.classes if c.id == class_id), None)
        if klass is None:
            raise HTTPException(404, "找不到這個班級，或你不能管理它。")
        return klass

    def group_view(row, members: list | None = None) -> dict:
        view = {"id": row["id"], "name": row["name"], "final_tries": row["final_tries"]}
        if members is not None:
            view["members"] = [{"student_id": m["student_id"], "display_name": m["display_name"]}
                               for m in members if m["group_id"] == row["id"]]
        return view

    def class_view(klass: ClassRef) -> dict:
        members = store.members(klass.id)
        return {"id": klass.id, "name": klass.name, "final_open": store.class_final_open(klass.id),
                "groups": [group_view(g, members) for g in store.class_groups(klass.id)]}

    @app.get("/api/teacher/classes")
    def teacher_classes(who: ManagedClasses = Depends(managed)):
        """老師能管理的班級（router 的 teacher-classes 給的，帶班級名稱）。"""
        return {"is_admin": who.is_admin, "classes": [{"id": c.id, "name": c.name} for c in who.classes]}

    @app.get("/api/teacher/classes/{class_id}")
    def teacher_class(klass: ClassRef = Depends(managed_class)):
        """一個班級的組別（每組幾次正式路考）和正式路考開關。"""
        return class_view(klass)

    @app.get("/api/teacher/classes/{class_id}/records")
    def class_records(klass: ClassRef = Depends(managed_class)):
        """這個班級所有組的路考紀錄，新的在前面，每筆帶交件的學生的顯示名稱。"""
        return [{**summary(r), "display_name": r["display_name"]} for r in store.of_class(klass.id)]

    class NewGroup(BaseModel):
        name: str = Field(min_length=1, max_length=40)
        final_tries: int = Field(1, ge=1, le=99)

    class GroupChange(BaseModel):
        name: str | None = Field(None, min_length=1, max_length=40)
        final_tries: int | None = Field(None, ge=1, le=99)

    def group_name(name: str | None) -> str | None:
        if name is not None and not name.strip():
            raise HTTPException(400, "組別要有名稱。")
        return name.strip() if name is not None else None

    taken = HTTPException(409, "這個班級已經有同名的組別了。")

    @app.post("/api/teacher/classes/{class_id}/groups", status_code=201)
    def add_class_group(body: NewGroup, klass: ClassRef = Depends(managed_class)):
        """替班級建立組別，設定這組有幾次正式路考。"""
        try:
            return group_view(store.add_class_group(klass.id, group_name(body.name), body.final_tries))
        except DuplicateGroup:
            raise taken from None

    @app.put("/api/teacher/classes/{class_id}/groups/{group_id}")
    def change_class_group(group_id: int, body: GroupChange, klass: ClassRef = Depends(managed_class)):
        """改組別的名稱或正式路考次數。"""
        try:
            row = store.change_class_group(klass.id, group_id, group_name(body.name), body.final_tries)
        except DuplicateGroup:
            raise taken from None
        if row is None:
            raise HTTPException(404, "這個班級沒有這個組別。")
        return group_view(row)

    class Move(BaseModel):
        group_id: int

    @app.put("/api/teacher/classes/{class_id}/members/{student_id}")
    def move_member(student_id: int, body: Move, klass: ClassRef = Depends(managed_class)):
        """把選錯組的學生改到同一班的另一組。之前交的路考照樣算原本那組。"""
        try:
            row = store.move(klass.id, student_id, body.group_id)
        except NoSuchGroup:
            raise HTTPException(404, "這個班級沒有這個組別。") from None
        except NotMember:
            raise HTTPException(404, "這個學生還沒在這個班級選組。") from None
        return {"student_id": student_id, **member_view(row)}

    @app.put("/api/teacher/classes/{class_id}/final")
    def switch_class_final(body: FinalSwitch, klass: ClassRef = Depends(managed_class)):
        """開關這個班級的正式路考，別的班級不受影響。"""
        store.set_class_final(klass.id, body.open)
        return class_view(klass)

    app.mount("/", FrontEnd(gate=page_gate, directory=STATIC, html=True), name="static")
    return app


class FrontEnd(StaticFiles):
    """前端檔案加 Cache-Control: no-cache：瀏覽器每次用 ETag 問一次有沒有新版（沒改是 304），部署後不會跑舊的 JS。

    只有 PUBLIC_FILES 不用登入。用白名單比對正規化後的路徑，/submit、大小寫不同的寫法都算要登入。
    """

    def __init__(self, *, gate: Callable[[Request], Response | None], **options):
        super().__init__(**options)
        self._gate = gate

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)  # 沒有這個檔案照樣 404
        if path in PUBLIC_FILES:
            return response
        stopped = await run_in_threadpool(self._gate, Request(scope))  # Student Check 會等 router，不能卡住事件迴圈
        if stopped is not None:
            return stopped
        response.headers["Cache-Control"] = "private, no-cache"
        response.headers["Vary"] = "Cookie"
        return response

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response
