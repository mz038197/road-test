# 登入改走 router 的 OAuth：學生的 cookie 存課堂金鑰，老師的 cookie 自己簽章

狀態：已採用。修改 ADR 0001（不再貼金鑰、顯示名稱改用 router 給的、老師不再用個人金鑰）。對應 vans_coding_router 的 ADR 0094、0095、0096。學生登入的部分由 ADR 0004 修改（cookie 不再存課堂金鑰）。老師 cookie 的期限和登出由 VC-236 修改（router ADR 0114），見下面的「跟著 Router Sign-in 登出」。

路考網站改成跟 club-booking-board 一樣有首頁登入，學生和老師不再貼金鑰。路考網站在 router 註冊自己的 OAuth Client，允許 `classroom` 和 `openid teacher` 兩種 scope。

- **學生**：首頁只有一顆「登入」，走 `classroom`，一定要輸入邀請碼，再用暱稱或 Google。router 回來的 access_token 就是這位學生這堂課的課堂金鑰，路考網站把它原樣放進 HttpOnly、Secure、SameSite=Lax 的 cookie，有效到 `expires_in`，也就是這堂課結束，用不到 refresh token。之後每個請求從 cookie 取金鑰，跟以前一樣經 Key Check 驗、留 60 秒。所以學生這邊仍然是「網站不自己發身分」，網站閒置重啟也不受影響；老師在 router 提早結束課堂或停用學生，一分鐘內生效。
- **老師**：沒有任何入口出現在學生看得到的地方，老師直接開 `/admin`，沒登入就轉到 router 的 Google 登入（`openid teacher`，只有教師和 admin 能過）。router 這時不給金鑰，只給一張 ID token，而且只有 5 分鐘效力，存進 cookie 會讓老師每 5 分鐘重登。所以這是 ADR 0001「不發自己的 cookie」的例外：登入時驗過 ID token，路考網站發一張自己簽章的 cookie，簽章密語放在 Fly secret。原本這張 cookie 12 小時有效；VC-236 以後它沒有期限，關瀏覽器就沒了（見下面）。能管理哪些班級，每次用 Service Credential 向 router 的 teacher-classes 查，留 60 秒。
- **顯示名稱**：用 Key Check 回的顯示名稱（router ADR 0095），每次驗金鑰時更新。學生選組時不再填名字；是不是同一個人只看 router 的學生 id。
- 沒登入只看得到首頁。委託和訓練影片下載要登入，學生或老師都可以（老師要投影委託頁）；交件只有學生能做。學生的登入只在課堂時間內有效。

## 跟著 Router Sign-in 登出（VC-236）

router 的 ADR 0114 定了一條規則：網站的登入跟著 router 的 Router Sign-in。Router Sign-in 結束時，每個網站在 60 秒內登出。老師在一個網站按「登出」，Router Sign-in 也結束。路考網站的老師登入照這條規則改：

- **cookie 記 sid**：老師 ID token 有 `sid`，也就是做出這張 token 的 Router Sign-in。路考網站把 `sid` 放進自己簽章的老師 cookie，和 user id 放在一起。沒有 `sid` 的舊 cookie 當成沒登入，老師重新登入一次。
- **每個用到老師 cookie 的地方都問 Teacher Classes**：後台、後台 API、首頁的「進入後台」、委託頁、下載、結果頁和標題列都一樣。請求帶 `sid`。通過的結果留 60 秒，用 user id 和 `sid` 當索引。
- **被拒時清 cookie**：只要原因不是 router 連不上，路考網站就清掉老師 cookie。原因包括 `signed_out`（Router Sign-in 已結束）和 `not_a_teacher`。API 回 401 和 `login_required`，頁面當成沒登入。router 連不上時，老師 cookie 留著，後台 API 回 503。
- **cookie 沒有期限**：老師 cookie 沒有 `Max-Age`，關瀏覽器就沒了。網站自己不再算 12 小時。真正的期限是 Router Sign-in 的期限（最多 2 小時），router 用 `signed_out` 告訴網站。
- **登出到 router**：`POST /auth/logout` 清掉老師、學生和登入途中的所有 cookie，再用 303 把瀏覽器送到 router 的 end-session endpoint（`{VCR_URL}/oauth/logout`，帶 `client_id` 和 `post_logout_redirect_uri`）。router 結束 Router Sign-in，再送到 Google 登出，不回路考網站。這個網址和 discovery 的 `end_session_endpoint` 一樣；路考網站不讀 discovery，照其他 router 網址的做法，用 `VCR_URL` 組出來。Origin 檢查照舊。

## 考慮過的做法

- **學生也發網站自己簽章的 cookie**：不採用。router 給的就是課堂金鑰，直接存它就好，網站少一個要保管的身分，停用也照舊一分鐘生效。
- **老師存 ID token**：不採用。只有 5 分鐘效力。
- **首頁放「老師登入」按鈕，或頁尾放小字連結**：不採用。學生不該看到老師的入口；老師把 `/admin` 存成書籤即可。學生就算找到 `/admin`，router 也不會讓他過。
- **一顆登入，由 router 判斷學生或老師**：不採用。兩種 scope 問的東西不同，要改 router 的登入頁，會影響其他服務。
- **保留貼金鑰當備案**：不採用。兩條路要維護，也容易混淆。
