// 標註檢查：在瀏覽器裡核對標註資料的格式。檔案不傳到主機。

function normalizePath(path) {
  return String(path || "").replaceAll("\\", "/").replace(/^\/+/, "");
}

function stripRoot(files) {
  const paths = files.map(file => normalizePath(file.path));
  if (paths.some(path => path === "data.yaml" || path.startsWith("train/") || isValSplit(path))) {
    return files.map((file, i) => ({ ...file, path: paths[i] }));
  }
  const roots = new Set(paths.map(path => path.split("/")[0]).filter(Boolean));
  if (roots.size !== 1) return files.map((file, i) => ({ ...file, path: paths[i] }));
  const root = [...roots][0] + "/";
  return files.map((file, i) => ({
    ...file,
    path: paths[i].startsWith(root) ? paths[i].slice(root.length) : paths[i],
  }));
}

function decodeText(bytes) {
  return new TextDecoder("utf-8").decode(bytes);
}

const LABEL_CLASS_NAMES = ["car", "pedestrian", "bicyclist", "sign"];

function isValSplit(path) {
  return path.startsWith("val/") || path.startsWith("valid/");
}

function parseNames(text) {
  const lines = text.split(/\r?\n/);
  const names = [];
  let inNames = false;
  for (const raw of lines) {
    const line = raw.replace(/#.*$/, "");
    if (!inNames) {
      const list = line.match(/^names:\s*\[(.*)\]\s*$/);
      if (list) {
        return list[1].split(",").map(part => part.trim().replace(/^['"]|['"]$/g, "")).filter(Boolean);
      }
      if (/^names:\s*$/.test(line)) {
        inNames = true;
        continue;
      }
      continue;
    }
    if (/^\S/.test(line) && line.trim()) break;
    const item = line.match(/^\s*(?:-\s*)?(?:\d+\s*:\s*)?['"]?([A-Za-z0-9_]+)['"]?\s*$/);
    if (item) names.push(item[1]);
  }
  return names;
}

function sameClasses(names) {
  return names.length === LABEL_CLASS_NAMES.length && LABEL_CLASS_NAMES.every(name => names.includes(name));
}

const IMAGE_EXT = /\.(jpe?g|png)$/i;

function jpegSize(bytes) {
  if (bytes.length < 4 || bytes[0] !== 0xFF || bytes[1] !== 0xD8) return null;
  let i = 2;
  while (i < bytes.length - 8) {
    if (bytes[i] !== 0xFF) {
      i += 1;
      continue;
    }
    const marker = bytes[i + 1];
    if (marker === 0xD8 || marker === 0xD9 || marker === 0x01 || (marker >= 0xD0 && marker <= 0xD7)) {
      i += 2;
      continue;
    }
    const size = (bytes[i + 2] << 8) | bytes[i + 3];
    if (marker >= 0xC0 && marker <= 0xC3) {
      return { width: (bytes[i + 7] << 8) | bytes[i + 8], height: (bytes[i + 5] << 8) | bytes[i + 6] };
    }
    if (size < 2) return null;
    i += 2 + size;
  }
  return null;
}

function pngSize(bytes) {
  if (bytes.length < 24) return null;
  const sig = [137, 80, 78, 71, 13, 10, 26, 10];
  if (sig.some((value, i) => bytes[i] !== value)) return null;
  const width = (bytes[16] << 24) | (bytes[17] << 16) | (bytes[18] << 8) | bytes[19];
  const height = (bytes[20] << 24) | (bytes[21] << 16) | (bytes[22] << 8) | bytes[23];
  if (width < 1 || height < 1) return null;
  return { width, height };
}

function imageSize(bytes) {
  return jpegSize(bytes) || pngSize(bytes);
}

function imageFiles(folder) {
  return folder
    .filter(file => (file.path.startsWith("train/images/") || file.path.startsWith("val/images/") || file.path.startsWith("valid/images/")) && IMAGE_EXT.test(file.path))
    .sort((a, b) => a.path.localeCompare(b.path));
}

function labelPath(imagePath) {
  return imagePath.replace("/images/", "/labels/").replace(IMAGE_EXT, ".txt");
}

function imageName(path) {
  return path.split("/").pop();
}

function boxOutside(cx, cy, w, h) {
  const x1 = cx - w / 2;
  const y1 = cy - h / 2;
  const x2 = cx + w / 2;
  const y2 = cy + h / 2;
  const eps = 1e-6;
  return x1 < -eps || y1 < -eps || x2 > 1 + eps || y2 > 1 + eps;
}

async function checkLabelFolder(files) {
  const folder = stripRoot(files || []);
  const errors = [];
  const dataFile = folder.find(file => file.path === "data.yaml");
  if (!dataFile) {
    errors.push("缺少資料檔 data.yaml。");
    return { passed: false, errors };
  }
  const names = parseNames(decodeText(dataFile.bytes));
  if (!sameClasses(names)) errors.push("類別名稱不對。類別名稱必須剛好是 car、pedestrian、bicyclist、sign。");
  const hasTrain = folder.some(file => file.path.startsWith("train/images/") || file.path.startsWith("train/labels/"));
  const hasVal = folder.some(file => file.path.startsWith("val/images/") || file.path.startsWith("val/labels/") || file.path.startsWith("valid/images/") || file.path.startsWith("valid/labels/"));
  if (!hasTrain) errors.push("缺少訓練分堆 train。");
  if (!hasVal) errors.push("缺少驗證分堆 val 或 valid。");
  const byPath = new Map(folder.map(file => [file.path, file]));
  const used = new Set();
  imageFiles(folder).forEach((file, index) => {
    const n = index + 1;
    const name = imageName(file.path);
    if (!imageSize(file.bytes)) {
      errors.push(`第 ${n} 張（${name}）圖片讀不進來。`);
      return;
    }
    const label = byPath.get(labelPath(file.path));
    if (!label) return;
    for (const raw of decodeText(label.bytes).split(/\r?\n/)) {
      const line = raw.trim();
      if (!line) continue;
      const parts = line.split(/\s+/).map(Number);
      if (parts.length < 5 || parts.some(value => Number.isNaN(value))) {
        errors.push(`第 ${n} 張（${name}）的標註格式不對。`);
        break;
      }
      const className = names[parts[0]];
      if (!className || !LABEL_CLASS_NAMES.includes(className)) {
        errors.push(`第 ${n} 張（${name}）的類別編號不是四類之一。`);
        break;
      }
      used.add(className);
      if (boxOutside(parts[1], parts[2], parts[3], parts[4])) {
        errors.push(`第 ${n} 張（${name}）的框超出圖片。`);
        break;
      }
    }
  });
  const imageStems = new Set(imageFiles(folder).map(file => file.path.replace(IMAGE_EXT, "")));
  for (const file of folder) {
    if (!file.path.endsWith(".txt")) continue;
    if (!file.path.startsWith("train/labels/") && !file.path.startsWith("val/labels/") && !file.path.startsWith("valid/labels/")) continue;
    const stem = file.path.replace("/labels/", "/images/").replace(/\.txt$/, "");
    if (!imageStems.has(stem)) errors.push(`標註檔 ${file.path} 沒有對應圖片。`);
  }
  if (hasTrain && hasVal) {
    for (const name of LABEL_CLASS_NAMES) {
      if (!used.has(name)) errors.push(`少了 ${name}。`);
    }
  }
  return { passed: errors.length === 0, errors };
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { checkLabelFolder };
} else {
  const input = document.getElementById("label-folder");
  const status = document.getElementById("check-status");
  const errorList = document.getElementById("check-errors");
  const pass = document.getElementById("check-pass");

  function showResult(result) {
    status.hidden = true;
    if (result.passed) {
      errorList.hidden = true;
      errorList.replaceChildren();
      pass.hidden = false;
      return;
    }
    pass.hidden = true;
    errorList.hidden = false;
    errorList.replaceChildren(...result.errors.map(text => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
  }

  if (input) {
    input.addEventListener("change", async () => {
      pass.hidden = true;
      errorList.hidden = true;
      status.hidden = false;
      status.textContent = "正在檢查。";
      const picked = [];
      for (const file of input.files) {
        picked.push({
          path: file.webkitRelativePath || file.name,
          bytes: new Uint8Array(await file.arrayBuffer()),
        });
      }
      showResult(await checkLabelFolder(picked));
    });
  }
}
