"""發給學生的訓練程式（student/train_yolo.py 和 Colab 版）：不用設定組別和 CONF，輸出固定檔名的模型檔，類別名稱先檢查。

測試不裝 ultralytics（很大）：用一個假的 ultralytics 模組，只確認程式會把匯出的模型存成固定檔名。
"""
import importlib.util
import json
import re
import shutil
import sys
import types
import zipfile
from pathlib import Path

import pytest

STUDENT = Path(__file__).parents[1] / "student"
FIXED_NAME = "road-test-model.onnx"


def load_program():
    spec = importlib.util.spec_from_file_location("train_yolo", STUDENT / "train_yolo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_dataset(folder: Path, names) -> Path:
    data = folder / "data.yaml"
    data.write_text(json.dumps({"names": names}), encoding="utf-8")  # JSON 也是合法的 YAML
    return data


class FakeYOLO:
    """假的 ultralytics.YOLO：train 記下參數，export 寫出一個假的 ONNX。"""

    def __init__(self, weights):
        self.trainer = types.SimpleNamespace(best=Path("runs/best.pt"))
        self.names = {0: "car", 1: "pedestrian", 2: "bicyclist", 3: "sign"}

    def train(self, **kwargs):
        pass

    def val(self, **kwargs):
        return types.SimpleNamespace(box=types.SimpleNamespace(ap50=[0.5, 0.4, 0.3, 0.2], ap_class_index=[0, 1, 2, 3]))

    def export(self, **kwargs):
        out = Path("runs/best.onnx")
        out.parent.mkdir(exist_ok=True)
        out.write_bytes(b"onnx")
        return str(out)


@pytest.fixture
def fake_ultralytics(monkeypatch):
    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=FakeYOLO))


def test_training_writes_the_model_under_a_fixed_name_without_group_or_conf(tmp_path, monkeypatch, fake_ultralytics):
    monkeypatch.chdir(tmp_path)
    program = load_program()
    data = write_dataset(tmp_path, ["bicyclist", "car", "pedestrian", "sign"])

    upload = program.train(data=str(data), model="yolo26n.pt", epochs=1, imgsz=640, batch=-1)

    assert Path(upload).name == FIXED_NAME, "不分組別，跑完都是同一個檔名，直接上傳"
    assert (tmp_path / FIXED_NAME).read_bytes() == b"onnx", "匯出的 ONNX 要複製到執行的資料夾"
    assert not hasattr(program, "GROUP") and not hasattr(program, "CONF"), "組別和 CONF 交件時才填，訓練程式不用設定"


@pytest.mark.parametrize("names", [["car", "person", "bicyclist", "sign"], {0: "Car", 1: "pedestrian", 2: "bicyclist", 3: "sign"},
                                   ["car", "pedestrian", "bicyclist"]])
def test_wrong_class_names_stop_before_training(tmp_path, monkeypatch, fake_ultralytics, names):
    monkeypatch.chdir(tmp_path)
    program = load_program()
    data = write_dataset(tmp_path, names)

    with pytest.raises(SystemExit, match="類別名稱") as stopped:
        program.train(data=str(data), model="yolo26n.pt", epochs=1, imgsz=640, batch=-1)
    message = str(stopped.value)
    assert "規格" in message, "類別名稱錯誤要指向標註規格"
    assert "標註檢查" in message, "類別名稱錯誤要指向標註檢查"
    assert "Roboflow" not in message, "不要再叫學生只能回 Roboflow 修改"
    assert not (tmp_path / FIXED_NAME).exists(), "類別不對就不要訓練，也不要產生模型檔"


def notebook_code() -> list[str]:
    nb = json.loads((STUDENT / "train_yolo_colab.ipynb").read_text(encoding="utf-8"))
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def colab_setup_cells() -> list[str]:
    program = (STUDENT / "train_yolo.py").read_text(encoding="utf-8")
    cells = []
    for cell in notebook_code():
        if "pip install" in cell or "files.download" in cell or cell.strip() == program.strip():
            continue
        cells.append(cell)
    return cells


def run_colab_setup(cells: list[str] | None = None) -> None:
    namespace = {"__name__": "__main__"}
    for cell in cells if cells is not None else colab_setup_cells():
        exec(compile(cell, "train_yolo_colab.ipynb", "exec"), namespace)


def put_prepared_dataset(folder: Path) -> Path:
    folder.mkdir()
    write_dataset(folder, ["car", "pedestrian", "bicyclist", "sign"])
    marker = folder / "keep.txt"
    marker.write_text("prepared", encoding="utf-8")
    return marker


def install_fake_roboflow(monkeypatch, downloaded: dict) -> None:
    class FakeVersion:
        def download(self, fmt, location="dataset", overwrite=False):
            downloaded["fmt"] = fmt
            downloaded["location"] = location
            downloaded["overwrite"] = overwrite
            path = Path(location)
            if path.exists() and overwrite:
                shutil.rmtree(path)
            path.mkdir()
            write_dataset(path, ["car", "pedestrian", "bicyclist", "sign"])

    class FakeProject:
        def version(self, number):
            return FakeVersion()

    class FakeWorkspace:
        def project(self, name):
            return FakeProject()

    class FakeRoboflow:
        def __init__(self, api_key):
            downloaded["key"] = api_key

        def workspace(self, name):
            return FakeWorkspace()

    google = types.ModuleType("google")
    colab = types.ModuleType("google.colab")
    userdata = types.SimpleNamespace(get=lambda name: "test-key")
    colab.userdata = userdata
    google.colab = colab
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.colab", colab)
    roboflow = types.ModuleType("roboflow")
    roboflow.Roboflow = FakeRoboflow
    monkeypatch.setitem(sys.modules, "roboflow", roboflow)


def test_the_colab_notebook_runs_the_same_program_and_downloads_the_fixed_name() -> None:
    cells = notebook_code()
    program = (STUDENT / "train_yolo.py").read_text(encoding="utf-8")

    assert any(cell.strip() == program.strip() for cell in cells), "Colab 版的訓練那一格要跟 train_yolo.py 一模一樣"
    assert f'files.download("{FIXED_NAME}")' in cells[-1], "最後一格下載固定檔名的模型檔"
    assert not any(re.search(r"^(GROUP|CONF)\s*=", c, re.M) for c in cells), "Colab 版也不用設定組別和 CONF"


def test_local_training_still_reads_the_same_data_file() -> None:
    program = load_program()
    assert program.DATA == "dataset/data.yaml", "本機訓練仍讀 dataset/data.yaml"


def test_colab_unzips_dataset_zip_when_the_folder_is_not_there(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    sample = STUDENT / "label-sample"
    archive = tmp_path / "dataset.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        for path in sample.rglob("*"):
            if path.is_file():
                zipped.write(path, Path("dataset") / path.relative_to(sample))

    run_colab_setup()

    assert (tmp_path / "dataset" / "data.yaml").is_file(), "上傳 dataset.zip 後，那一格要解壓出 dataset/data.yaml"


def test_colab_uses_prepared_label_data_without_a_roboflow_key(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    marker = put_prepared_dataset(tmp_path / "dataset")

    run_colab_setup()

    assert marker.read_text(encoding="utf-8") == "prepared", "選了備案以外的路時，不能清掉學生已放好的資料"
    assert (tmp_path / "dataset" / "data.yaml").is_file(), "已放好的標註資料要留著給訓練讀"


def test_colab_roboflow_fallback_does_not_wipe_prepared_label_data(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    marker = put_prepared_dataset(tmp_path / "dataset")
    downloaded = {}
    install_fake_roboflow(monkeypatch, downloaded)
    cells = [cell.replace("USE_ROBOFLOW = False", "USE_ROBOFLOW = True") for cell in colab_setup_cells()]

    run_colab_setup(cells)

    assert marker.read_text(encoding="utf-8") == "prepared", "Roboflow 備案也不能清掉學生已放好的資料"
    assert "fmt" not in downloaded, "資料已放好時不要再下載"


def test_colab_can_still_download_from_roboflow_as_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    downloaded = {}
    install_fake_roboflow(monkeypatch, downloaded)
    cells = [cell.replace("USE_ROBOFLOW = False", "USE_ROBOFLOW = True") for cell in colab_setup_cells()]

    run_colab_setup(cells)

    assert downloaded.get("fmt") == "yolov8", "備案仍用 yolov8 格式下載"
    assert downloaded.get("location") == "dataset", "備案仍下載到 dataset"
    assert (tmp_path / "dataset" / "data.yaml").is_file(), "備案下載後訓練讀得到資料檔"
