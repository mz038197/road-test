# 學生登入只拿身分：cookie 存網站自己簽章的學生身分，不存課堂金鑰

狀態：已採用（VC-177）。修改 ADR 0003 的學生登入（cookie 不再存課堂金鑰）。對應 vans_coding_router 的 ADR 0109（統一登入規則、`openid student`、Student Check）。VC-236 依 router ADR 0114 修改：cookie 記 `sid`、Student Check 帶 `sid`、cookie 和標記沒有 `Max-Age`、登出到 router。

ADR 0003 把學生的課堂金鑰原樣放進 cookie。cookie 被偷時，別人可以在路考網站冒用這個學生，還拿得到能呼叫模型的金鑰，一直到下課。router ADR 0109 定了統一規則：人在瀏覽器登入時，網站只拿身分，不保存金鑰。路考網站的學生登入是唯一不符合這條規則的地方，所以照這條規則改。改完以後，學生和老師的登入用同一套做法。

## 決定

- **學生登入走 `openid student`**：首頁的「登入」一樣轉到 router 的授權頁。學生第一次加入這堂課要輸入邀請碼，之後同一個瀏覽器只要確認是不是本人（router 的 Classroom Sign-in）。router 只回 Student ID Token，不回金鑰，也不回 refresh token。路考網站用 router 的公鑰驗這張 ID token，做法和老師的 ID token 一樣。
- **網站自己簽章的學生身分 cookie**：驗過 ID token 以後，路考網站發一張自己簽章的 cookie，裡面只有 `student_id`、`class_id`、`class_session_id`、`sid` 和到期時間。`sid` 是 Student ID Token 的 `sid`，也就是做出這張 token 的 Router Sign-in（router ADR 0114）。cookie 的旗標和老師 cookie 一樣：HttpOnly、Secure、SameSite=Lax。cookie 沒有 `Max-Age`，關瀏覽器就沒了。簽章裡的到期時間是 ID token 的 `exp`，也就是登入時這堂課的結束時間。沒有 `sid` 的舊 cookie 當成沒登入。簽章密語和老師 cookie 共用 `ROAD_TEST_TEACHER_COOKIE_SECRET`，再導出學生 cookie 專用的簽章密鑰，兩種 cookie 不能互換。換掉這把密語以後，學生和老師都要重新登入。
- **cookie 不存顯示名稱**：畫面上的名稱一律用 Student Check 回傳的顯示名稱。這樣只有一個來源，Google 名稱改了也會跟著更新。
- **有效性用 Student Check**：每個要學生身分的請求，路考網站用自己的 Service Credential 問 router 的 Student Check：「這個學生在這堂課還有效嗎」。請求帶 cookie 裡的 `sid`。通過的結果留 60 秒，用 `student_id`、`class_session_id` 和 `sid` 當作索引。老師結束課堂或停用學生以後，學生一分鐘內就進不了路考網站。Router Sign-in 結束以後（登出、撤銷、換人、2 小時期限），router 回 `signed_out`，學生一樣一分鐘內就進不了。
- **被拒時**：只要原因不是 router 連不上，路考網站就清掉學生 cookie。原因也包括 `signed_out`。網站回到首頁顯示「這堂課已經結束，或登入已失效，請重新登入」。`not_started` 也是這樣處理，學生等課堂開始後再按一次「登入」。router 連不上、逾時或回應不對時，不登出，顯示「驗證服務暫時無法使用，請稍後再試」，也不延長 60 秒的結果。
- **舊的 cookie**：上線以後，看到舊的 `road_test_classroom` cookie 就刪掉，當成沒登入。有 `road_test_signed_in` 標記的人會看到「請重新登入」。路考網站不拿舊的金鑰去換新的 cookie。
- **`road_test_signed_in` 標記**：它用來分辨「課堂結束或登入已失效」和「第一次來」。VC-236 以前，它比學生 cookie 多留一天。現在它和學生 cookie 一樣沒有 `Max-Age`，關瀏覽器就沒了。這樣下一個用這台電腦的人不會看到「登入已失效」。首頁說過一次「登入已失效」就清掉標記，登出也清掉標記。
- **登出到 router**：`POST /auth/logout` 清掉學生 cookie、標記和老師 cookie，再用 303 把瀏覽器送到 router 的 end-session endpoint。router 結束 Router Sign-in，再送到 Google 登出（見 ADR 0003 的「跟著 Router Sign-in 登出」）。學生的程式（VS Code、VansPod）用課堂金鑰，不受影響。

## 考慮過的做法

- **照 ADR 0003，cookie 存課堂金鑰**：不採用。cookie 被偷時，別人拿得到能呼叫模型的金鑰。
- **用 `openid classroom`，收到金鑰後丟掉**：不採用。網站還是會收到金鑰和 refresh token，只要一行記錄或一個 bug 就會把它們留下來。
- **cookie 固定留 12 小時，和老師 cookie 一樣**：不採用。學生的登入只在課堂時間內有效，cookie 不應該比這堂課活得更久。老師延長課堂以後，學生重新登入只要按一次確認。
- **cookie 存顯示名稱**：不採用。Student Check 每次都回傳最新的名稱，存兩份會不一樣。

## 後果

- cookie 被偷時，別人只能在路考網站冒用這個學生，直到下課，拿不到金鑰。
- 老師延長課堂以後，學生的 cookie 在原本的結束時間過期，學生要再按一次「登入」。
- 上線那天，已經登入的學生要重新登入一次。
- 上線順序：router 先上線新的 scope（`openid`、`student`、`teacher`、`key`）和 Student Check，路考網站再上線。router 的設定裡，路考網站的 scope 是 `[openid, student, teacher]`。換名稱的這段期間，router 還接受舊的 `classroom`，所以舊版的路考網站上線前不會壞。舊名稱什麼時候拿掉，見 router ADR 0109。
