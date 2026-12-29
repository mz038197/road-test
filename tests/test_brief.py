"""委託頁 /brief：登入的學生從這裡下載訓練影片、訓練程式，再去交件頁交模型。"""
import io
import re
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
import yaml

from road_test.web.router import FakeRouter

from conftest import STUDENT as A_STUDENT, router_answers

STUDENT = Path(__file__).parents[1] / "student"
VIDEO = bytes(range(256)) * 40  # 假的訓練影片，10240 bytes


@pytest.fixture
def client(open_site):
    """登入好的學生：這個檔案看的都是登入之後的委託頁。"""
    signed_in = open_site(router=FakeRouter(router_answers(), login_as=A_STUDENT))
    assert signed_in.get("/auth/student/login").url.path == "/brief"
    return signed_in


@pytest.fixture
def training_video(data_dir):
    (data_dir / "videos").mkdir()
    (data_dir / "videos" / "0016E5.mp4").write_bytes(VIDEO)
    return VIDEO


def test_a_signed_in_student_can_download_the_training_video(client, training_video) -> None:
    response = client.get("/downloads/0016E5.mp4")

    assert response.status_code == 200, f"登入後就能下載訓練影片：{response.text}"
    assert response.content == training_video
    assert response.headers["content-type"] == "video/mp4"
    assert "attachment" in response.headers.get("content-disposition", ""), "按連結要直接存檔，不是在分頁裡播"


def test_the_training_video_supports_range_requests_so_downloads_can_resume(client, training_video) -> None:
    response = client.get("/downloads/0016E5.mp4", headers={"Range": "bytes=100-199"})

    assert response.status_code == 206, "下載中斷後瀏覽器會用 Range 接著下載，要回 206"
    assert response.content == training_video[100:200]


def test_missing_training_video_says_so_in_chinese(client) -> None:
    response = client.get("/downloads/0016E5.mp4")

    assert response.status_code == 404
    assert "訓練影片" in response.json()["detail"], "找不到時要說是訓練影片不見了，請學生通知老師"


def test_a_signed_in_student_can_download_the_label_sample(client) -> None:
    response = client.get("/downloads/label-sample.zip")

    assert response.status_code == 200, f"登入後就能下載標註資料小範例：{response.text}"
    assert "attachment" in response.headers.get("content-disposition", ""), "按連結要直接存檔"
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = archive.namelist()
    data_files = [name for name in names if name.endswith("data.yaml")]
    assert data_files, "範例要有資料檔 data.yaml"
    data = yaml.safe_load(archive.read(data_files[0]))
    class_names = set(data["names"].values() if isinstance(data["names"], dict) else data["names"])
    assert class_names == {"car", "pedestrian", "bicyclist", "sign"}, "範例的類別名稱要剛好是四類"
    assert any("/train/" in name.replace("\\", "/") or name.replace("\\", "/").startswith("train/") for name in names), (
        "範例要有訓練分堆")
    assert any("/val/" in name.replace("\\", "/") or name.replace("\\", "/").startswith("val/") for name in names), (
        "範例要有驗證分堆")
    used = set()
    for name in names:
        if name.endswith(".txt"):
            for line in archive.read(name).decode().splitlines():
                if line.strip():
                    used.add(int(line.split()[0]))
    id_to_name = data["names"] if isinstance(data["names"], dict) else dict(enumerate(data["names"]))
    used_names = {id_to_name[i] if i in id_to_name else id_to_name[str(i)] for i in used}
    assert used_names == {"car", "pedestrian", "bicyclist", "sign"}, "範例的標註要四類都有"


def test_a_signed_in_student_can_download_the_local_training_program(client) -> None:
    response = client.get("/downloads/train_yolo.py")

    assert response.status_code == 200, f"登入後就能下載本機訓練程式：{response.text}"
    assert response.content == (STUDENT / "train_yolo.py").read_bytes(), "下載的要是 repo 裡 student/ 的那一支"
    assert "attachment" in response.headers.get("content-disposition", ""), "按連結要直接存成 train_yolo.py"


COLAB = "https://colab.research.google.com/github/mz038197/road-test/blob/main/student/train_yolo_colab.ipynb"


def test_the_brief_page_has_the_steps_and_downloads(client) -> None:
    page = client.get("/brief").text

    assert COLAB in page, "「在 Colab 開啟」要直接打開 GitHub 上 road-test repo main 的訓練筆記本"
    assert (STUDENT / "train_yolo_colab.ipynb").is_file(), "Colab 連結指的筆記本要在 repo 的 student/ 裡"
    for link in ["/downloads/0016E5.mp4", "/downloads/train_yolo.py", "/downloads/label-sample.zip", "submit.html", "/check"]:
        assert f'href="{link}"' in page, f"委託頁要有連到 {link} 的連結"
    assert "Stretch" in page, "注意事項要提醒 Roboflow 匯出時不要選 Stretch"
    for name in ["car", "pedestrian", "bicyclist", "sign"]:
        assert f"<code>{name}</code>" in page, f"委託頁要寫出類別名稱 {name}"


def test_the_brief_page_explains_labeling_at_the_top(client) -> None:
    page = client.get("/brief").text
    head, _, rest = page.partition('<div class="steps-layout">')

    assert rest, "委託頁要有步驟版面"
    assert "標註就是在照片上把車子框起來，告訴電腦『這是 car』。電腦看很多張以後，才會自己認。" in head, (
        "委託頁最上面要用簡單的話說明標註是什麼")
    assert "為什麼" in head or "才會自己認" in head, "最上面也要說為什麼要做標註"
    assert "標記" not in page, "委託頁用「標註」，不用「標記」"


def test_the_brief_page_shows_a_boxed_image_and_a_good_vs_bad_comparison(client) -> None:
    page = client.get("/brief").text
    head, _, rest = page.partition('<div class="steps-layout">')
    images = re.findall(r'<img\b[^>]*>', head)

    assert rest, "委託頁要有步驟版面"
    boxed = [tag for tag in images if "框" in tag]
    assert boxed, "委託頁最上面要有一張框好的圖"
    assert any("框得好" in tag for tag in images), "最上面要有框得好的對照圖"
    assert any("框得不好" in tag or "框得差" in tag for tag in images), "最上面要有框得不好的對照圖"


def test_the_brief_page_has_a_coding_agent_paste_and_the_label_spec(client) -> None:
    page = client.get("/brief").text

    assert "訓練" in page and "路考" in page, "委託頁要保留路考目標"
    assert "做標註工具" in page or "自己做標註工具" in page, "主路徑要寫自己用 AI 做標註工具"
    assert "標註檢查" in page, "主路徑可以提到標註檢查"
    paste = page
    assert "從影片取圖" in paste or "從訓練影片取出" in paste, "貼給 Coding Agent 的那段要寫從影片取圖"
    assert "畫框" in paste and "類別" in paste, "那段要寫畫框選類別"
    assert "規定的格式" in paste or "下面的格式" in paste, "那段要寫存成規定的格式"
    assert "先用簡單的話" in paste and "標註" in paste, "那段要請 AI 先用簡單的話說明標註"
    assert "data.yaml" in page, "規格要寫資料檔 data.yaml"
    assert "path: dataset" in page, "貼給 Coding Agent 的那段要寫 path: dataset"
    assert "path: ." in page, "那段要提醒不要寫 path: ."
    assert "train" in page and "val" in page, "規格要有訓練分堆和驗證分堆"
    assert "0 到 1" in page or "0到1" in page, "框的數字是 0 到 1 的中心與寬高"
    assert "正方形" in page, "要寫不要把幀拉成正方形"
    assert "Roboflow" in page, "做不出工具的組仍可用 Roboflow"
    assert "dataset/" in page, "本機訓練仍把資料放成 dataset/"
    assert "解壓" in page, "備案要把 Roboflow 匯出的壓縮檔解壓成 dataset/"
    assert "<canvas" not in page, "網站仍然沒有標註畫布"
    assert "標記" not in page, "委託頁用「標註」，不用「標記」"


def test_the_submission_form_moved_to_its_own_page(client) -> None:
    page = client.get("/submit.html")

    assert page.status_code == 200
    assert 'id="submit"' in page.text and "submit.js" in page.text, "交件表單在 submit.html"


@pytest.mark.parametrize("page", ["/brief", "/submit.html", "/result.html", "/admin"])
def test_every_link_on_the_site_pages_works(client, training_video, page: str) -> None:
    html = client.get(page).text
    links = re.findall(r'(?:href|src)="([^"#?]+)', html)

    assert links, f"{page} 應該有連結"
    for link in links:
        if link.startswith("http"):
            continue
        response = client.get(urlsplit(urljoin(f"http://testserver{page}", link)).path)
        assert response.status_code == 200, f"{page} 裡的 {link} 打不開（{response.status_code}）"


@pytest.mark.parametrize("page", ["/brief", "/submit.html"])
def test_step_navigation_jumps_to_each_step(client, page: str) -> None:
    html = client.get(page).text
    anchors = re.findall(r'href="#([^"]+)"', html)
    ids = set(re.findall(r'\bid="([^"]+)"', html))

    assert anchors, f"{page} 要有步驟導覽（連到頁內每一步）"
    missing = [a for a in anchors if a not in ids]
    assert not missing, f"{page} 的步驟導覽連到不存在的地方：{missing}"


@pytest.mark.parametrize("page", ["/brief", "/submit.html"])
def test_step_navigation_reads_each_number_as_a_step(client, page: str) -> None:
    html = client.get(page).text
    nav = re.search(r'<nav class="[^"]*step-nav.*?</nav>', html, re.S).group(0)
    numbers = re.findall(r'<span class="step-num"[^>]*>(\d+)</span>', nav)
    spoken = re.findall(r'<span class="sr-only">([^<]+)</span>', nav)

    assert numbers, f"{page} 的步驟導覽要有步驟編號"
    assert spoken == [f"第 {n} 步：" for n in numbers], f"{page} 的步驟編號要念成「第 N 步」，不要跟後面的字黏在一起：{spoken}"


@pytest.mark.parametrize("page", ["/brief", "/submit.html", "/result.html", "/admin"])
def test_pages_load_nothing_from_other_sites(client, page: str) -> None:
    html = client.get(page).text
    external = re.findall(r'<(?:link|script)[^>]+(?:href|src)="(https?://[^"]+)"', html)

    assert not external, f"{page} 不要從外站載字型或程式，學校網路擋外站時會卡住：{external}"


def test_submission_fields_are_named_after_what_they_ask_for(client) -> None:
    html = client.get("/submit.html").text
    labels = {
        target: re.sub(r"<[^>]+>", "", text)  # label 裡面就算有其他標籤，也只看文字
        for target, text in re.findall(r'<label\b[^>]*\bfor="([^"]+)"[^>]*>(.*?)</label>', html, re.S)
    }

    assert "模型檔" in labels.get("model", ""), f"上傳欄位的名稱要寫「模型檔」：{labels.get('model')}"
    assert "CONF" in labels.get("conf", ""), f"CONF 欄位的名稱要寫「CONF」：{labels.get('conf')}"
