# road-test

卷積神經網路的路考網站。術語見 `GLOSSARY.md`；為什麼從 Machine-Learning-Lab 拆出來，見那邊的 [ADR-0001](https://github.com/mz038197/Machine-Learning-Lab/blob/main/docs/adr/0001-road-test-own-repo.md)。

## 目錄

```
src/road_test/      Python 套件，網站和老師工具都從這裡 import
  paths.py          資料夾（讀環境變數）
  answers.py        從 CamVid 標註圖產生路考答案（make-answers）
  alignment.py      影片幀和標註幀怎麼對齊的判斷規則
  scoring.py        計分：score(answers, detections, conf) → 考官紀錄、每個計分幀的判定、成績
  detector.py       偵測器：OnnxDetector 用 onnxruntime 跑學生的 ONNX（結果跟 ultralytics 一樣）
  web/              路考網站（FastAPI）
    app.py          HTTP API；create_app(資料夾, 偵測器, 路考, router=…) 讓測試換成假偵測器、假的 router
    router.py       router 介面：跟 router 打交道的事都經過它；正式環境接真的，測試和本機開發接假的
    oauth.py        到 router 登入、用授權碼換 ID token 並驗過（state、PKCE、JWKS）
    login.py        /auth 的登入、callback、登出和 cookie
    student_check.py  呼叫 router 的 Student Check 確認學生還在這堂課（通過的留 60 秒）
    store.py        交件、偵測結果、成績、組別、組員存在 SQLite
    worker.py       排隊：先偵測計分幀算成績，再補完其餘的幀
    results.py      偵測框 → 成績（加上影片幀號）
    main.py         road-test-site 啟動指令
    pages/          由伺服器判斷登入的頁面
      home.html     首頁 /：網站名稱、說明和「登入」
      brief.html    委託頁 /brief（要登入）：說明、計分規則、注意事項、下載訓練影片和訓練程式、在 Colab 開啟
    static/         前端：純 HTML、JS、CSS。沒登入只拿得到首頁要用的 style.css、common.js、header.js、logo.svg
      submit.html   登入的學生選組、交件、看自己這組的組員和路考紀錄
      teacher.js    後台（/admin，頁面在 pages/admin.html）：老師管理自己班級的組別、組員、正式路考，看路考紀錄
      playback.js   結果頁播放的計算（時間 ↔ 幀號、某一幀的判定、考官紀錄、分數），有 node 測試
      player.js     播放器：<video> 疊 canvas、播放控制、考官紀錄
scripts/            老師一次性的腳本
  align_video.py    比對影片和標註，找出位移
  overlay_answers.py  答案框疊在路考影片上，目視檢查
student/            發給學生的訓練程式（跑完輸出 road-test-model.onnx；組別和 CONF 交件時才填）
  train_yolo.py           本機版，委託頁 /downloads/train_yolo.py 下載
  train_yolo_colab.ipynb  Colab 版，委託頁用 colab.research.google.com/github/mz038197/road-test/blob/main/student/… 打開（訓練那一格要跟 train_yolo.py 一樣，有測試）
tests/              pytest；tests/js/ 是前端的 node --test
docs/alignment.md   兩場路考的影片怎麼對齊、怎麼轉成 MP4
```

## 安裝與測試

```powershell
uv sync
uv run pytest
node --test "tests/js/*.test.js"   # 前端播放邏輯（Node 22，跟 CI 一樣；glob 要 Node 21 以上）
```

學生訓練程式要用 ultralytics，裝起來很大，另外放在 `train` 群組：

```powershell
uv sync --group train
```

## 啟動路考網站

```powershell
$env:ROAD_TEST_DATA = "D:\road-test-data"
uv run road-test-site                 # http://127.0.0.1:8000
uv run road-test-site --host 0.0.0.0 --port 8080
```

`ROAD_TEST_WORKERS`：同時跑幾段偵測（預設 CPU 核心數 ÷ 2）；`ROAD_TEST_THREADS`：每個 worker 推論用幾個執行緒（預設 CPU 核心數 ÷ worker 數）；`ROAD_TEST_IDLE_MINUTES`：沒人連線、也沒有路考在跑幾分鐘後網站自己結束（預設不結束，Fly 上是 10）；`ROAD_TEST_MAX_UPLOAD_MB`：模型檔大小上限（預設 100，超過回 413）。

`ROAD_TEST_STUDENT`：學生訓練程式的資料夾（預設 repo 的 `student/`；Docker 映像裡是 `/app/student`）。

`VCR_URL`（預設 `https://ai.vanscoding.com`）、`VCR_SERVICE_CREDENTIAL`：網站用 router 的 Student Check 確認學生 cookie 裡的學生在這堂課還有效（`src/road_test/web/student_check.py`，見 `docs/adr/0004-student-sign-in-keeps-only-an-identity.md`）。通過的結果用學生和課堂當索引留 60 秒，最多等 router 3 秒；router 連不上、逾時、5xx、429、401 都回「驗證服務暫時無法使用，請稍後再試」，不登出，並送一筆 ERROR 到 vans-signals。本機沒設定 `VCR_SERVICE_CREDENTIAL` 時，router 會回 401，所以學生的功能都不能用；測試接假的 router。

`ROAD_TEST_ROUTER`：`real`（預設）或 `fake`。本機開發設成 `fake` 就不用連 router，按「登入」是 56 班的學生，開 `/admin` 是 56 班的老師。在 Fly 上設成 `fake` 時網站拒絕啟動。

`VCR_OAUTH_CLIENT_ID`（預設 `road-test`）、`VCR_OAUTH_CLIENT_SECRET`、`ROAD_TEST_PUBLIC_URL`（預設 `https://lukao.vanscoding.com`，callback 是它加 `/auth/callback`，要跟 router 登記的一樣）：學生（`openid student`）和老師（`openid teacher`）經 router 的 OAuth 登入。`ROAD_TEST_TEACHER_COOKIE_SECRET`：唯一一把 cookie 簽章密語，老師 cookie、學生 cookie 和登入途中那張 cookie 各從它導出自己的簽章密鑰，換掉它所有老師和學生都要重新登入，正在登入的人也要重按一次。**正式環境沒設定時網站拒絕啟動**，部署前要先 `flyctl secrets set`。secret 都放 Fly secrets，不進 git。本機設 `ROAD_TEST_ROUTER=fake` 時按「登入」就直接登入成 56 班的學生，開 `/admin` 就直接登入成 56 班的老師。

Origin 檢查（VC-170）：不是 GET 的請求包括老師和學生的寫入，也包括 `POST /auth/logout`。這些請求的 `Origin` 標頭一定要等於 `ROAD_TEST_PUBLIC_URL` 的 origin，不然網站回 403。沒有 `Origin` 標頭的請求也回 403。cookie 是 SameSite=Lax。別的 `*.vanscoding.com` 頁面送出的請求也會帶這些 cookie，所以網站要檢查 Origin。本機設 `ROAD_TEST_ROUTER=fake` 又沒設 `ROAD_TEST_PUBLIC_URL` 時，Origin 要等於請求自己的網址，例如 `http://127.0.0.1:8000`。本機接真的 router 時，要把 `ROAD_TEST_PUBLIC_URL` 設成本機的網址，不然寫入請求都回 403。用 curl 送寫入請求時，要自己加 `-H "Origin: <網站的 origin>"`。

`VANS_SIGNALS_URL`、`VANS_SIGNALS_TOKEN`：網站的 ERROR 記錄（交件偵測失敗、請求裡沒想到的錯）送到 vans-signals，Slack 上 Source 是 `road-test`（Fly 上放 secrets）。兩個都設定才送，本機不用設定。送的時候不等、約 2 秒逾時、不重送，送失敗不影響使用者。見 `docs/adr/0002-errors-go-to-vans-signals.md`。

### 後台 `/admin`

沒登入時直接轉到 router 的 Google 登入（`openid teacher`），回來後網站驗過 ID token，發一張自己簽章的老師 cookie。cookie 沒有期限，關瀏覽器就沒了。它跟著 router 的 Router Sign-in：router 說 `signed_out` 時，網站在 60 秒內清掉它。登出時網站清掉所有 cookie，再轉到 router 的 `/oauth/logout`（見 `docs/adr/0003-login-through-router-oauth.md`）。舊的 `/teacher.html` 轉到這裡。
看得到的班級是 router 的 teacher-classes 給的，留 60 秒（admin 是所有班級）；沒有可管理的班級時顯示「你沒有可管理的班級」。學生的登入不能用後台，老師的 cookie 不能交件。

- **班級**：選要管理的班級（顯示班級名稱）。
- **正式路考**：這個班級的開放／關閉，別的班級不受影響。開放期間這一班的模擬路考暫停收件，排隊中的正式路考先跑。
- **組別**：替這個班級新增組別，設定每組幾次正式路考，旁邊列出每一組的組員（顯示名稱）。某組的正式路考出了問題要重交時，把這組的次數加 1。
- **組員**：學生第一次進交件頁時從自己班級的組別裡選一組，之後鎖定；顯示名稱是 router 給的，每次驗金鑰時更新。選錯組的在這裡改到同一班的另一組；之前交的路考照樣算原本那組。
- **路考紀錄**：這個班級每一組的每一次路考，看得到是組裡哪個學生交的。點「播放」在同一個分頁打開結果頁（金鑰在這個分頁），按播放器的「全螢幕」給全班看。

### 交件頁 `/submit.html`

學生從首頁登入後進來，不用貼金鑰（網站只在 HttpOnly cookie 裡記住學生身分，不存金鑰），只看得到自己班級的組別。班級還沒有組別時顯示「這一班還沒開放路考」。選好組別之後看得到全部組員，可以交件、看自己這組的路考紀錄（含交件人）和結果。課堂結束或被停用時回首頁並說明原因；router 連不上時顯示「驗證服務暫時無法使用」，不會被登出。

## 資料夾

答案、路考影片、交件、結果都不進 git（這是公開 repo）。資料放在 repo 外，用環境變數指過去：

| 環境變數 | 內容 | 誰用 |
|---|---|---|
| `ROAD_TEST_DATA` | 路考資料夾：路考影片、答案、交件、結果、組別。部署時就是 Fly 的 volume。 | 網站、老師 |
| `CAMVID_DIR` | CamVid（SegNet 版 480×360）資料夾，裡面有 `train/`、`trainannot/`、`test/`、`testannot/`。 | 只有產生答案、對齊影片時 |

路考資料夾的佈局：

```
$ROAD_TEST_DATA/
  videos/Seq05VD.mp4   正式路考，960×720，5101 幀
  videos/0006R0.mp4    模擬路考，960×720，3931 幀
  videos/0016E5.mp4    訓練影片（委託頁 /downloads/0016E5.mp4，要登入）。SAR 已改成 1:1，播放器裡是 4:3
  answers/Seq05VD.json 正式路考的答案（171 個計分幀）
  answers/0006R0.json  模擬路考的答案（101 個計分幀）
  road_test_v2.db      網站產生：交件、排隊、偵測結果、成績、組別、組員、正式路考開關（SQLite）。改成依班級分組時重新開始，舊的 road_test.db 和 groups.json 不讀、可以刪掉
  submissions/         網站產生：交上來的模型，改名成 c班級-g組別-s學生_路考種類_上傳時間_編號.onnx
```

兩支路考 MP4 都剪成「第 n 幀就是標註 f(n)」，見 `docs/alignment.md`。原始影片（MXF）和 MP4 的備份在老師的 Google Drive `影像資料集/CamVid/raw_video`。

PowerShell：

```powershell
$env:CAMVID_DIR = "G:\我的雲端硬碟\影像資料集\CamVid"
$env:ROAD_TEST_DATA = "D:\road-test-data"
```

## 產生答案

```powershell
uv run make-answers                      # 正式路考 Seq05VD，存到 $env:ROAD_TEST_DATA\answers\Seq05VD.json
uv run make-answers --sequence 0006R0    # 模擬路考
uv run make-answers --camvid <CamVid資料夾> --out <答案.json>
```

答案的座標是路考影片的 960×720（標註圖的座標乘 2），每個計分幀帶著它在 MP4 的幀號：

```json
{"sequence": "0006R0", "width": 960, "height": 720, "fps": 29.97,
 "frames": [{"name": "0006R0_f00930.png", "frame": 930,
             "objects": [{"cls": "sign", "box": [788, 300, 804, 334], "relevant": true}]}]}
```

`box` 是 `[x1, y1, x2, y2]`，`relevant` 是不是必看。


## 部署（Fly.io）

網址：<https://lukao.vanscoding.com/>（Fly 原本的 <https://road-test.fly.dev/> 也還能用）。push 到 `main` 時，GitHub Actions 先跑「測試」workflow（`.github/workflows/test.yml`：pytest 和前端測試），全部通過後 `.github/workflows/deploy.yml` 才 `flyctl deploy` 那個 commit。也可以在 Actions 頁面按「Run workflow」手動部署，手動部署也會先跑一樣的測試。

| 東西 | 在哪裡 |
|---|---|
| 程式、前端、學生訓練程式 | Docker 映像（`Dockerfile`），只有 `pyproject.toml`、`uv.lock`、`src/`、`student/` |
| 路考影片、答案、組別、交件、成績、路考紀錄 | volume `road_test_data`（5 GB，東京 nrt），掛在 `/data` = `ROAD_TEST_DATA`。重新部署不會不見 |
| router 的 Student Check、teacher-classes | Fly secrets `VCR_SERVICE_CREDENTIAL`（road-test 的 Service Credential，它的 SHA-256 加進 router 的 `VCR_SERVICE_TOKENS`，名稱 `road-test`）；`VCR_URL` 不設就是 `https://ai.vanscoding.com` |
| 登入 | Fly secrets `VCR_OAUTH_CLIENT_SECRET`（router 登記的 client secret）、`ROAD_TEST_TEACHER_COOKIE_SECRET`（cookie 簽章密語，沒設定網站拒絕啟動，用 `openssl rand -hex 32` 產生）；`VCR_OAUTH_CLIENT_ID`、`ROAD_TEST_PUBLIC_URL` 有預設值 |
| 錯誤送到 vans-signals | Fly secrets `VANS_SIGNALS_URL`、`VANS_SIGNALS_TOKEN`（road-test 自己的 token，它的 SHA-256 加進 vans-signals 的 `SIGNALS_TOKENS`，名稱 `road-test`） |
| GitHub Actions 部署用的 token | repo secret `FLY_API_TOKEN`（`flyctl tokens create deploy -a road-test`） |

機器：平常 1 台 `performance-4x`（4 個專用 CPU），2 個 worker × 2 個執行緒。沒人連線、也沒有路考在跑（Fly 的健康檢查打 `/healthz`，不算有人連線），10 分鐘後網站自己結束、機器停下來（按秒計費，停著只收 volume 和映像的儲存費）；有人連進來時 Fly 自動開機，約幾秒。Fly 自己的 auto_stop 是關掉的：它只看連線，學生關掉結果頁時背景還在補幀也會被關掉。

### 常用指令

```powershell
flyctl deploy                                  # 從本機手動部署（在 repo 根目錄）
flyctl logs -a road-test                       # 看紀錄
flyctl machine list -a road-test               # 機器開著還是停著
flyctl secrets set VCR_SERVICE_CREDENTIAL=<openssl rand -hex 32 的結果> -a road-test   # 先把它的 SHA-256 加進 router 的 VCR_SERVICE_TOKENS、部署 router
flyctl secrets set ROAD_TEST_TEACHER_COOKIE_SECRET=<openssl rand -hex 32 的結果> -a road-test   # 沒設定網站拒絕啟動
flyctl secrets unset ROAD_TEST_COOKIE_SECRET -a road-test   # 舊的第二把密語，新版部署後移除
flyctl ssh sftp shell -a road-test             # 上傳／下載 volume 上的檔案（put 本機檔 /data/...）
flyctl ssh console -a road-test                # 進機器
```

換路考影片或答案：`flyctl ssh sftp shell -a road-test` 後 `put 本機檔 /data/videos/Seq05VD.mp4`，再 `flyctl machine restart -a road-test`（影片幀數是開機時讀的）。正式路考影片 Seq05VD 只放 volume，不進映像、不進 git。

### Fly 上的實測（模擬路考 0006R0，yolo26n 四類測試模型）

`performance-4x`（4 核心）：

| worker × 執行緒 | 每個 worker 每幀 | 整台機器每幀 |
|---|---|---|
| 1 × 4 | 52 ms | 52 ms |
| **2 × 2（預設）** | 79 ms | **39 ms** |
| 4 × 1 | 130 ms | 33 ms |

交一次模擬路考（2 × 2）：上傳＋檢查 1 秒，**交件 → 成績 13 秒**，交件 → 3931 幀全部補完 169 秒。4 × 1 整台快一點，但成績要等比較久（計分幀只有一個 worker 在跑），所以預設 2 × 2。

`performance-16x`（16 核心）：

| worker × 執行緒 | 整台機器每幀 |
|---|---|
| 2 × 8 | 24.5 ms |
| 4 × 4 | 16.3 ms |
| **8 × 2（預設）** | **13.0 ms** |

### 正式路考那天：把機器升級成 16 核心

上課前（或開放正式路考前）：

```powershell
flyctl scale vm performance-16x -a road-test    # 約 10 秒，機器會重開一次
```

worker 數會跟著核心數自動變成 8 × 2，不用改設定。下課後改回來：

```powershell
flyctl scale vm performance-4x -a road-test
```

實測（performance-16x，10 組同時交模擬路考 0006R0，3931 幀、101 個計分幀）：**10 組都拿到成績 47 秒，每一幀都補完 520 秒（8.7 分鐘）**；這段時間 CONF 試算（`/rescore`）中位數 191 ms。

換成正式路考（Seq05VD，5101 幀、171 個計分幀，約 1.3 倍）的預估：

| 機器 | 10 組都拿到成績 | 10 組的每一幀都補完（播放完整） | 費用 |
|---|---|---|---|
| performance-4x | 約 2 分鐘 | 10 × 5101 × 39 ms ≈ **34 分鐘** | 平常的價錢 |
| **performance-16x** | 約 1～1.5 分鐘 | 520 秒 × 1.3 ≈ **11～12 分鐘** | 每小時約 0.7 美元，開 2 小時約 1.5 美元 |

不加到 3 台：交件、成績、路考紀錄都在**一台機器的 volume** 上的 SQLite，Fly 的 volume 不能多台共用。多台會各有一份資料，交件落在哪台、查詢就要回哪台，管理頁也看不到全部。升級同一台機器的 CPU 效果一樣（16 核心每幀快 3 倍），資料也不會分散。

注意：`fly.toml` 寫的是 `performance-4x`，**升級期間 push 到 main 的話，部署會把機器改回 4 核心**。正式路考那天不要 push。
