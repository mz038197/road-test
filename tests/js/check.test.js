// 標註檢查（static/check.js）的測試：給檢查一份資料夾，讀中文訊息。
// node --test tests/js/*.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SAMPLE = path.join(__dirname, "../../student/label-sample");

function readFolder(root, prefix = "") {
  const files = [];
  for (const name of fs.readdirSync(root)) {
    const full = path.join(root, name);
    const rel = prefix ? `${prefix}/${name}` : name;
    if (fs.statSync(full).isDirectory()) files.push(...readFolder(full, rel));
    else files.push({ path: rel.replaceAll("\\", "/"), bytes: new Uint8Array(fs.readFileSync(full)) });
  }
  return files;
}

function sampleFiles() {
  return readFolder(SAMPLE);
}

function textOf(result) {
  return (result.errors || []).join("\n");
}

function loadChecker() {
  return require("../../src/road_test/web/static/check.js");
}

function asValidSplit(files) {
  return files.map(file => {
    const nextPath = file.path.replaceAll("val/", "valid/");
    if (file.path !== "data.yaml") return { ...file, path: nextPath };
    const text = new TextDecoder().decode(file.bytes).replace("val: val/images", "val: valid/images");
    return { path: nextPath, bytes: new TextEncoder().encode(text) };
  });
}

test("缺少資料檔時用中文說缺少資料檔", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().filter(file => file.path !== "data.yaml");

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /缺少資料檔|沒有資料檔/);
});

test("類別名稱不對時用中文說類別名稱不對", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (file.path !== "data.yaml") return file;
    const text = new TextDecoder().decode(file.bytes).replace("sign", "traffic");
    return { path: file.path, bytes: new TextEncoder().encode(text) };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /類別名稱/);
});

test("缺少訓練分堆時用中文說缺少訓練分堆", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().filter(file => !file.path.startsWith("train/"));

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /訓練/);
});

test("缺少驗證分堆時用中文說缺少驗證分堆", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().filter(file => !file.path.startsWith("val/"));

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /驗證/);
  assert.match(textOf(result), /val/);
  assert.match(textOf(result), /valid/);
});

test("圖片讀不進來時用中文說是哪一張", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (file.path !== "train/images/street-060.jpg") return file;
    return { path: file.path, bytes: new TextEncoder().encode("這不是圖片") };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /讀不進來/);
  assert.match(textOf(result), /第 \d+ 張（street-060\.jpg）/);
});

test("框超出圖片時用中文說是哪一張", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (file.path !== "train/labels/street-060.txt") return file;
    return { path: file.path, bytes: new TextEncoder().encode("0 0.99 0.5 0.4 0.2\n") };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /第 \d+ 張（street-060\.jpg）的框超出圖片/);
});

test("整份資料沒用過 sign 時用中文說少了 sign", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (!file.path.endsWith(".txt")) return file;
    const kept = new TextDecoder().decode(file.bytes).split(/\r?\n/).filter(line => !line.trim().startsWith("3 "));
    return { path: file.path, bytes: new TextEncoder().encode(kept.join("\n")) };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /少了 sign/);
});

test("小範例能通過", async () => {
  const { checkLabelFolder } = loadChecker();

  const result = await checkLabelFolder(sampleFiles());

  assert.equal(result.passed, true, textOf(result));
  assert.deepEqual(result.errors, []);
});

test("小範例的訓練圖不是同一張照片", () => {
  const images = sampleFiles().filter(file => file.path.startsWith("train/images/"));
  const hashes = new Set(images.map(file => Buffer.from(file.bytes).toString("base64")));

  assert.ok(images.length >= 3, "小範例要有幾張不同的訓練圖");
  assert.equal(hashes.size, images.length, "小範例的訓練圖不能是同一張照片");
});

test("驗證分堆用 valid 時，格式正確仍能通過", async () => {
  const { checkLabelFolder } = loadChecker();

  const result = await checkLabelFolder(asValidSplit(sampleFiles()));

  assert.equal(result.passed, true, textOf(result));
  assert.deepEqual(result.errors, []);
});

test("檢查頁一起載入 common.js 和 check.js 時不會因 CLASS_NAMES 重複宣告而失敗", () => {
  const context = {
    console,
    document: { getElementById: () => null, referrer: "" },
    sessionStorage: { removeItem() {}, getItem() { return null; }, setItem() {} },
    location: { origin: "https://site.test", pathname: "/check", replace() {} },
  };
  vm.createContext(context);
  const common = fs.readFileSync(path.join(__dirname, "../../src/road_test/web/static/common.js"), "utf8");
  const check = fs.readFileSync(path.join(__dirname, "../../src/road_test/web/static/check.js"), "utf8");

  vm.runInContext(common, context);
  vm.runInContext(check, context);
});

test("沒有框的圖片可以通過", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles();
  const cars = files.find(file => file.path === "train/images/street-060.jpg");
  files.push({ path: "train/images/empty.jpg", bytes: cars.bytes });
  files.push({ path: "train/labels/empty.txt", bytes: new TextEncoder().encode("") });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, true, textOf(result));
});

test("選到的資料夾名稱在路徑前面時，小範例仍能通過", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => ({ ...file, path: `label-sample/${file.path}` }));

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, true, textOf(result));
});

test("第 12 張的框超出圖片時，錯誤寫出第 12 張", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles();
  const cars = files.find(file => file.path === "train/images/street-060.jpg");
  const label = new TextEncoder().encode("0 0.5 0.5 0.2 0.2\n");
  let extra = 1;
  while (files.filter(file => /\/images\/.+\.jpg$/.test(file.path)).length < 12) {
    const stem = `extra-${String(extra).padStart(2, "0")}`;
    files.push({ path: `train/images/${stem}.jpg`, bytes: cars.bytes });
    files.push({ path: `train/labels/${stem}.txt`, bytes: label });
    extra += 1;
  }
  files.sort((a, b) => a.path.localeCompare(b.path));
  const images = files.filter(file => /\/images\/.+\.jpg$/.test(file.path)).map(file => file.path).sort();
  assert.equal(images.length, 12);
  const twelfth = images[11];
  const labelPath = twelfth.replace("/images/", "/labels/").replace(/\.jpg$/, ".txt");
  const mutated = files.map(file => {
    if (file.path !== labelPath) return file;
    return { path: file.path, bytes: new TextEncoder().encode("0 0.99 0.5 0.4 0.2\n") };
  });

  const result = await checkLabelFolder(mutated);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /第 12 張（[^）]+）的框超出圖片/);
});

test("標註檔沒有對應圖片時用中文說出來", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles();
  files.push({ path: "train/labels/ghost.txt", bytes: new TextEncoder().encode("0 0.5 0.5 0.2 0.2\n") });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /沒有對應圖片|找不到對應圖片/);
});

test("類別編號不是四類之一時用中文說是哪一張", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (file.path !== "train/labels/street-060.txt") return file;
    return { path: file.path, bytes: new TextEncoder().encode("9 0.5 0.5 0.2 0.2\n") };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /類別編號/);
  assert.match(textOf(result), /第 \d+ 張/);
});

test("沒有標註檔的圖片當作沒有東西，可以通過", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().filter(file => file.path !== "train/labels/street-060.txt");

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, true, textOf(result));
  assert.deepEqual(result.errors, []);
});

test("小範例拿掉一張空圖的標註檔後仍能通過", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles();
  const cars = files.find(file => file.path === "train/images/street-060.jpg");
  files.push({ path: "train/images/empty.jpg", bytes: cars.bytes });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, true, textOf(result));
  assert.deepEqual(result.errors, []);
});

test("標註行格式不對時用中文說是哪一張", async () => {
  const { checkLabelFolder } = loadChecker();
  const files = sampleFiles().map(file => {
    if (file.path !== "val/labels/street-300.txt") return file;
    return { path: file.path, bytes: new TextEncoder().encode("這一行不是框\n") };
  });

  const result = await checkLabelFolder(files);

  assert.equal(result.passed, false);
  assert.match(textOf(result), /格式/);
  assert.match(textOf(result), /第 \d+ 張/);
});
