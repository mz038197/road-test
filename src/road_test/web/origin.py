"""寫入請求的 Origin 檢查（VC-170）：不是 GET 的請求，Origin 一定要是路考網站自己的 origin。

老師和學生的 cookie 是 SameSite=Lax。router 的 SSO 以後，別的 *.vanscoding.com 頁面送來的請求也會帶上
這些 cookie，所以只看 cookie 不夠。沒有 Origin 標頭的寫入請求也拒絕：瀏覽器送 POST、PUT 一定會帶 Origin。
"""
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
BAD_ORIGIN = "不接受從其他網站送出的請求，請從路考網站重新操作。"


def origin_of(url: str) -> str:
    """網址的 origin（scheme://host[:port]），不含路徑和結尾的 /。"""
    parts = urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc}".lower()


class OriginCheck:
    """public_url：網站的公開網址（ROAD_TEST_PUBLIC_URL）。None 時用請求自己的網址（本機開發和測試）。"""

    def __init__(self, public_url: str | None):
        self._own = origin_of(public_url) if public_url else None

    def own_origin(self, request: Request) -> str:
        return self._own or origin_of(str(request.base_url))

    def allows(self, request: Request) -> bool:
        if request.method in SAFE_METHODS:
            return True
        origin = request.headers.get("origin", "")
        return bool(origin) and origin_of(origin) == self.own_origin(request)

    @staticmethod
    def refuse() -> JSONResponse:
        return JSONResponse({"detail": BAD_ORIGIN}, status_code=403)
