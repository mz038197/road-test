"""在本機或 Fly 上啟動路考網站：`uv run road-test-site [--host 0.0.0.0] [--port 8000]`。

環境變數：
  ROAD_TEST_DATA          路考資料夾（必填，見 README）
  ROAD_TEST_WORKERS、ROAD_TEST_THREADS、ROAD_TEST_IDLE_MINUTES、ROAD_TEST_MAX_UPLOAD_MB  見 settings.py
  VANS_SIGNALS_URL、VANS_SIGNALS_TOKEN  錯誤送到 vans-signals（兩個都設定才送，見 signals.py）
  VCR_URL、VCR_SERVICE_CREDENTIAL  router 的 Student Check 和 teacher-classes（見 router_client.py）
  ROAD_TEST_ROUTER        real（預設）或 fake（本機開發用，正式環境拒絕啟動，見 router.py）
  VCR_OAUTH_CLIENT_ID、VCR_OAUTH_CLIENT_SECRET、ROAD_TEST_PUBLIC_URL  登入（見 oauth.py）；
                          寫入請求的 Origin 也要等於 ROAD_TEST_PUBLIC_URL 的 origin（見 origin.py）
  ROAD_TEST_TEACHER_COOKIE_SECRET  老師、學生和登入途中 cookie 共用的簽章密語（Fly secret，正式環境沒設就拒絕啟動）
"""
import argparse
import os
from functools import partial

import cv2
import uvicorn

from road_test import paths
from road_test.detector import OnnxDetector
from road_test.web import settings
from road_test.web.app import RoadTest, create_app
from road_test.web.idle import IdleExit
from road_test.web.login import COOKIE_SECRET_ENV, required_secret
from road_test.web.oauth import configured_public_url, public_url_from_env
from road_test.web.router import FakeRouter, Router, router_from_env
from road_test.web.signals import start_signal_forwarding


# 正式路考平常關著，老師替班級開放時才收件（見 app 的 /api/teacher/classes/{class_id}/final）
SEQUENCES = {"mock": "0006R0", "final": "Seq05VD"}


def frame_count(video) -> int:
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise SystemExit(f"找不到路考影片 {video}，請參考 README 的「資料夾」一節。")
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    return n


def build_app(config: settings.Settings | None = None):
    config = config or settings.from_env(os.environ, os.cpu_count())
    router = router_from_env(os.environ)  # 先選 router：正式環境設成假的 router 就在這裡停下來
    cookie_secret = required_secret(os.environ, COOKIE_SECRET_ENV)  # 正式環境沒設簽章密語也在這裡停下來
    road_tests = {kind: RoadTest(kind, seq, frame_count(paths.videos_dir() / f"{seq}.mp4"))
                  for kind, seq in SEQUENCES.items()}
    return create_app(paths.data_dir(), partial(OnnxDetector, threads=config.threads), road_tests,
                      workers=config.workers, max_upload_bytes=config.max_upload_bytes, router=router,
                      cookie_secret=cookie_secret, public_url=site_public_url(router))


def site_public_url(router: Router) -> str | None:
    """寫入請求的 Origin 要對的網址（見 origin.py）。本機用假的 router 又沒設 ROAD_TEST_PUBLIC_URL 時是 None，
    也就是請求自己的網址（http://127.0.0.1:8000 之類），不是預設的正式網址。"""
    if isinstance(router, FakeRouter):
        return configured_public_url(os.environ)
    return public_url_from_env(os.environ)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="啟動路考網站")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    config = settings.from_env(os.environ, os.cpu_count())
    print(f"路考網站：{config.workers} 個 worker × {config.threads} 個執行緒；"
          + (f"閒置 {config.idle_minutes:g} 分鐘自動結束" if config.idle_minutes else "不會自動結束"), flush=True)
    app = build_app(config)
    # 一律包起來（/healthz 由它回應）；有設定閒置時間才會真的自己結束
    guard = IdleExit(app, busy=app.state.store.busy, minutes=config.idle_minutes or 0)
    server = uvicorn.Server(uvicorn.Config(guard, host=args.host, port=args.port))
    if config.idle_minutes:
        guard.watch(on_idle=lambda: setattr(server, "should_exit", True))  # 正常結束，exit 0
    forwarder = start_signal_forwarding()
    try:
        server.run()
    finally:
        if forwarder is not None:
            forwarder.close()  # 等還在送的 Signal 送完（最多約 3 秒）


if __name__ == "__main__":
    main()
