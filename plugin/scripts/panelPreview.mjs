// 审批面板预览（W10 A；B 换成新面板的状态、加了自检）：不装 Obsidian，把真实的 RelationProposalView
// 渲染出来、截成整页的图。
//
// 用法：cd plugin && npm run preview:panel
//       只出一部分：npm run preview:panel -- --scenario big --state review,result --width 400 --theme dark
//       （每个参数都可以用逗号写多个）
//       自检：npm run preview:panel -- --check
//       （在真实的浏览器里按脚本操作面板并断言，W10 卡 B.5 的 7 条，逐条打印；任何一条不成立就以非 0 退出）
//
// 做的事：
//   1. 用 esbuild 把 preview/main.ts 打成网页，输出到 preview/dist/（`obsidian` 指到 preview/obsidianShim.ts，
//      Node 内置的 crypto、child_process 指到 preview/nodeShim.ts）；插件的 styles.css 原样复制过去。
//   2. 找一个 Chromium 内核的浏览器（环境变量 KS_PREVIEW_BROWSER 优先）。找不到就只生成网页，退出码 0。
//   3. 每张图跑两次无界面浏览器（只用命令行，不加 npm 依赖）：第一次 --dump-dom 读页面写在 <html> 上的
//      data-preview-height，第二次按这个高度 --screenshot（同时再读一次 DOM 确认）。页面报错、没画完、
//      没有中文字体，都以非 0 退出。
// 截图输出到 preview/out/<场景>-<状态>-<宽度>-<dark|light>.png。时区、语言固定成 Asia/Shanghai、zh-CN，
// 让“创建时间”这类按本地格式显示的文字每次都一样。

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import esbuild from "esbuild";

const PLUGIN_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PREVIEW_DIR = path.join(PLUGIN_DIR, "preview");
const DIST_DIR = path.join(PREVIEW_DIR, "dist");
const OUT_DIR = path.join(PREVIEW_DIR, "out");

const STATES = [
  "list",
  "review",
  "merge-open",
  "supersede-open",
  "links-open",
  "link-detail-open",
  "decided",
  "result"
];
const DEFAULT_MATRIX = {
  big: STATES,
  ruled: STATES,
  selected: ["review", "links-open", "link-detail-open", "result"],
  "select-failed": ["review", "links-open", "result"],
  small: ["review", "merge-open"],
  "links-only": ["review", "links-open", "link-detail-open", "result"]
};
/** 自检（W10 卡 B.5）：编号 → 说明。第 7 条对默认矩阵里的每个场景、状态各跑一次。 */
const CHECKS = [
  ["1", "big：“要你决定”有 3 张卡，互链清单默认收起并显示 26；“不用处理”里是 14 和 2"],
  ["2", "要决定的没决定完时提交按钮不可点；决定完就可点，哪怕一条互链都没勾"],
  ["3", "展开清单、勾 5 条、提交：29 条决定，互链 5 approve、21 reject，另 3 条是卡片上的；互链 decision_ms 之和等于清单累计的毫秒数"],
  ["4", "不展开互链清单直接提交：26 条互链都是 skip、decision_ms 都是 0"],
  ["5", "在合并稿和“区别说明”里打字：焦点还在原来的输入框上，“将写入的内容”跟着变"],
  ["6", "勾选一条互链之后，清单仍然展开，页面滚动位置变化不超过 2 像素"],
  ["7", "所有状态下的可见文字里，没有夹具和白名单之外的英文单词"],
  ["8", "selected：说明框里有“取舍没留 2 对”那一行、总数 = 条目数 + 18 + 2，互链清单说明换成“每条下面的一句话”，条目理由带两种前缀；select-failed：有“没能把互链再挑一遍”的提示、清单说明保持原文"]
];
const WIDTHS = [400, 720];
const THEMES = ["dark", "light"];
const PROBE_HEIGHT = 1000;
const VIRTUAL_TIME_BUDGET_MS = 60_000;
const BROWSER_TIMEOUT_MS = 120_000;

const APPROXIMATION_NOTE = (
  "注意：Obsidian 的主题样式是近似的（preview/obsidian-base.css 凭印象写的默认主题），不是 Obsidian 的真实渲染；"
  + "面板代码（src/views/RelationProposalView.ts）和插件的 styles.css 是真的。"
);

class PreviewScriptError extends Error {}

function say(line = "") {
  console.log(line);
}

// ---------------------------------------------------------------- 参数

function parseArgs(argv) {
  const filters = {};
  let check = false;
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--check") {
      check = true;
      continue;
    }
    const match = /^--(scenario|state|width|theme)(?:=(.*))?$/.exec(arg);
    if (!match) {
      throw new PreviewScriptError(
        `不认识的参数 ${arg}。可用：--check  --scenario ${Object.keys(DEFAULT_MATRIX).join(",")}  --state ${STATES.join(",")}  --width 400,720  --theme dark,light`
      );
    }
    const value = match[2] ?? argv[index + 1];
    if (match[2] === undefined) {
      index += 1;
    }
    if (value === undefined || value === "") {
      throw new PreviewScriptError(`参数 --${match[1]} 后面缺值`);
    }
    filters[match[1]] = value.split(",").map((part) => part.trim()).filter(Boolean);
  }

  const scenarios = filters.scenario ?? Object.keys(DEFAULT_MATRIX);
  for (const scenario of scenarios) {
    if (!(scenario in DEFAULT_MATRIX)) {
      throw new PreviewScriptError(`没有场景 ${scenario}（可选：${Object.keys(DEFAULT_MATRIX).join("、")}）`);
    }
  }
  for (const state of filters.state ?? []) {
    if (!STATES.includes(state)) {
      throw new PreviewScriptError(`没有状态 ${state}（可选：${STATES.join("、")}）`);
    }
  }
  const widths = (filters.width ?? WIDTHS.map(String)).map((value) => {
    const width = Number(value);
    if (!Number.isInteger(width) || width < 240 || width > 2000) {
      throw new PreviewScriptError(`宽度 ${value} 不对（要 240–2000 的整数像素）`);
    }
    return width;
  });
  const themes = filters.theme ?? THEMES;
  for (const theme of themes) {
    if (!THEMES.includes(theme)) {
      throw new PreviewScriptError(`主题 ${theme} 不对（dark 或 light）`);
    }
  }

  const shots = [];
  for (const scenario of scenarios) {
    // 指定了 --state 就照指定的出；没指定就出验收要的那一组。
    const states = filters.state ?? DEFAULT_MATRIX[scenario];
    for (const state of states) {
      for (const width of widths) {
        for (const theme of themes) {
          shots.push({ scenario, state, width, theme });
        }
      }
    }
  }
  return { shots, check };
}

// ---------------------------------------------------------------- 打包

async function buildPage() {
  fs.mkdirSync(DIST_DIR, { recursive: true });
  await esbuild.build({
    absWorkingDir: PLUGIN_DIR,
    entryPoints: ["preview/main.ts"],
    bundle: true,
    format: "iife",
    platform: "browser",
    target: "es2022",
    sourcemap: "linked",
    logLevel: "warning",
    outfile: path.join(DIST_DIR, "main.js"),
    alias: {
      obsidian: "./preview/obsidianShim.ts",
      crypto: "./preview/nodeShim.ts",
      child_process: "./preview/nodeShim.ts"
    }
  });
  fs.copyFileSync(path.join(PLUGIN_DIR, "styles.css"), path.join(DIST_DIR, "styles.css"));
  fs.copyFileSync(path.join(PREVIEW_DIR, "obsidian-base.css"), path.join(DIST_DIR, "obsidian-base.css"));
  const indexPath = path.join(DIST_DIR, "index.html");
  fs.writeFileSync(indexPath, [
    "<!doctype html>",
    "<html lang=\"zh-CN\">",
    "<head>",
    "<meta charset=\"utf-8\">",
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
    "<title>审批面板预览</title>",
    "<!-- 近似的 Obsidian 默认主题（不是真实渲染），然后是插件原样的 styles.css -->",
    "<link rel=\"stylesheet\" href=\"obsidian-base.css\">",
    "<link rel=\"stylesheet\" href=\"styles.css\">",
    "</head>",
    "<body>",
    "<script src=\"main.js\"></script>",
    "</body>",
    "</html>",
    ""
  ].join("\n"));
  return indexPath;
}

// ---------------------------------------------------------------- 找浏览器

function isExecutable(file) {
  try {
    fs.accessSync(file, fs.constants.X_OK);
    return fs.statSync(file).isFile();
  } catch {
    return false;
  }
}

function versionOf(dirName) {
  const match = /-(\d+)$/.exec(dirName);
  return match ? Number(match[1]) : 0;
}

/** Playwright 缓存里的浏览器，新版本在前；无界面的 chrome-headless-shell 依赖少，排在完整的 Chromium 前面。 */
function playwrightCandidates() {
  const roots = [
    process.env.PLAYWRIGHT_BROWSERS_PATH,
    path.join(os.homedir(), ".cache", "ms-playwright"),
    path.join(os.homedir(), "Library", "Caches", "ms-playwright")
  ].filter(Boolean);
  const kinds = [
    ["chromium_headless_shell-", [
      "chrome-headless-shell-linux64/chrome-headless-shell",
      "chrome-linux/headless_shell",
      "chrome-headless-shell-mac-arm64/chrome-headless-shell",
      "chrome-headless-shell-mac-x64/chrome-headless-shell"
    ]],
    ["chromium-", [
      "chrome-linux64/chrome",
      "chrome-linux/chrome",
      "chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium",
      "chrome-mac/Chromium.app/Contents/MacOS/Chromium"
    ]]
  ];
  const found = [];
  for (const [prefix, relatives] of kinds) {
    for (const root of roots) {
      let entries = [];
      try {
        entries = fs.readdirSync(root).filter((name) => name.startsWith(prefix));
      } catch {
        continue;
      }
      entries.sort((first, second) => versionOf(second) - versionOf(first));
      for (const entry of entries) {
        for (const relative of relatives) {
          found.push(path.join(root, entry, relative));
        }
      }
    }
  }
  return found;
}

function pathCandidates() {
  const names = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable"];
  const dirs = (process.env.PATH ?? "").split(path.delimiter).filter(Boolean);
  return names.flatMap((name) => dirs.map((dir) => path.join(dir, name)));
}

function findBrowser() {
  const fromEnv = process.env.KS_PREVIEW_BROWSER;
  if (fromEnv) {
    if (!isExecutable(fromEnv)) {
      throw new PreviewScriptError(`KS_PREVIEW_BROWSER 指向的文件不存在或不能执行：${fromEnv}`);
    }
    return fromEnv;
  }
  const candidates = [
    ...playwrightCandidates(),
    ...pathCandidates(),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium"
  ];
  return candidates.find(isExecutable) ?? null;
}

// ---------------------------------------------------------------- 跑浏览器

function decodeEntities(value) {
  return value
    .replace(/&quot;/g, "\"")
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&");
}

/** 从 --dump-dom 的输出里读 <html> 上的属性。 */
function readHtmlAttributes(dom) {
  const tag = /<html\b[^>]*>/i.exec(dom);
  if (!tag) {
    return null;
  }
  const attributes = {};
  for (const match of tag[0].matchAll(/([\w:-]+)="([^"]*)"/g)) {
    attributes[match[1]] = decodeEntities(match[2]);
  }
  return attributes;
}

function launchFailure(browser, result) {
  const stderr = (result.stderr ?? "").trim().split("\n").slice(-8).join("\n");
  const lines = [`浏览器没有正常运行：${browser}`];
  if (result.error) {
    lines.push(`  ${result.error.message}`);
  }
  if (result.status !== null && result.status !== 0) {
    lines.push(`  退出码 ${result.status}`);
  }
  if (stderr) {
    lines.push(`  stderr 最后几行：\n${stderr.replace(/^/gm, "    ")}`);
  }
  if (process.platform === "linux" && /error while loading shared libraries/.test(stderr)) {
    const ldd = spawnSync("ldd", [browser], { encoding: "utf8" });
    const missing = (ldd.stdout ?? "").split("\n").filter((line) => line.includes("not found")).map((line) => line.trim());
    if (missing.length > 0) {
      lines.push(`  缺这些系统库（ldd）：${missing.map((line) => line.split(" ")[0]).join("、")}`);
    }
    lines.push("  装上缺的系统库（Ubuntu 上 `npx playwright install-deps chromium` 列的那些），或用 KS_PREVIEW_BROWSER 换一个能跑的浏览器。");
  }
  return new PreviewScriptError(lines.join("\n"));
}

function runBrowser(browser, url, { width, height, screenshot }) {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "ks-panel-preview-"));
  const args = [
    "--headless",
    "--disable-gpu",
    "--hide-scrollbars",
    "--force-device-scale-factor=1",
    "--lang=zh-CN",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    `--user-data-dir=${profile}`,
    `--virtual-time-budget=${VIRTUAL_TIME_BUDGET_MS}`,
    `--window-size=${width},${height}`
  ];
  if (process.platform === "linux") {
    // 只打开本地生成的页面；Ubuntu 24.04 默认不让普通用户建沙箱要的命名空间。
    args.push("--no-sandbox");
  }
  if (screenshot) {
    args.push(`--screenshot=${screenshot}`);
  }
  args.push("--dump-dom", url);
  try {
    const result = spawnSync(browser, args, {
      encoding: "utf8",
      timeout: BROWSER_TIMEOUT_MS,
      maxBuffer: 64 * 1024 * 1024,
      env: { ...process.env, TZ: "Asia/Shanghai", LANG: "zh_CN.UTF-8", LANGUAGE: "zh_CN" }
    });
    const attributes = readHtmlAttributes(result.stdout ?? "");
    if (result.error || attributes === null) {
      throw launchFailure(browser, result);
    }
    return attributes;
  } finally {
    fs.rmSync(profile, { recursive: true, force: true });
  }
}

function checkPage(attributes, label) {
  const error = attributes["data-preview-error"];
  if (error) {
    throw new PreviewScriptError(`${label}：页面报错\n  ${error}`);
  }
  if (attributes["data-preview-cjk"] === "missing") {
    throw new PreviewScriptError(
      `${label}：浏览器里没有中文字体，截图里的中文会是方框。`
      + "装一个中文字体（Ubuntu：fonts-noto-cjk），或用 FONTCONFIG_FILE 指一份含中文字体目录的 fontconfig 配置。"
    );
  }
  if (attributes["data-preview-ready"] !== "1") {
    throw new PreviewScriptError(
      `${label}：页面在 ${VIRTUAL_TIME_BUDGET_MS} 毫秒（虚拟时间）内没有画完，也没有报错。`
    );
  }
  const height = Number(attributes["data-preview-height"]);
  if (!Number.isInteger(height) || height <= 0) {
    throw new PreviewScriptError(`${label}：页面给的高度不对（${attributes["data-preview-height"]}）`);
  }
  return height;
}

function pngSize(file) {
  const header = fs.readFileSync(file).subarray(0, 24);
  if (header.length < 24 || header.toString("latin1", 1, 4) !== "PNG") {
    throw new PreviewScriptError(`${file} 不是 PNG`);
  }
  return { width: header.readUInt32BE(16), height: header.readUInt32BE(20) };
}

function shoot(browser, indexPath, shot) {
  const name = `${shot.scenario}-${shot.state}-${shot.width}-${shot.theme}`;
  const query = new URLSearchParams({
    scenario: shot.scenario,
    state: shot.state,
    width: String(shot.width),
    theme: shot.theme
  });
  const url = `${pathToFileURL(indexPath).href}?${query}`;
  const height = checkPage(runBrowser(browser, url, { width: shot.width, height: PROBE_HEIGHT }), name);

  const file = path.join(OUT_DIR, `${name}.png`);
  fs.rmSync(file, { force: true });
  const again = checkPage(runBrowser(browser, url, { width: shot.width, height, screenshot: file }), name);
  if (again !== height) {
    throw new PreviewScriptError(`${name}：两次渲染的整页高度不一样（${height} 和 ${again}），截图可能被裁掉`);
  }
  if (!fs.existsSync(file)) {
    throw new PreviewScriptError(`${name}：浏览器没有写出截图`);
  }
  const size = pngSize(file);
  if (size.width !== shot.width || size.height !== height) {
    throw new PreviewScriptError(
      `${name}：截图是 ${size.width}×${size.height}，应该是 ${shot.width}×${height}（整页可能没截全）`
    );
  }
  return { file, size };
}

// ---------------------------------------------------------------- 自检

const CHECK_WIDTH = 400;

/** 跑一页自检，返回页面写下的结果（{ ok, lines }）。页面报错算不成立。 */
function runCheckPage(browser, indexPath, params) {
  const query = new URLSearchParams({ width: String(CHECK_WIDTH), theme: "dark", ...params });
  const url = `${pathToFileURL(indexPath).href}?${query}`;
  const label = `自检 ${new URLSearchParams(params).toString()}`;
  try {
    const attributes = runBrowser(browser, url, { width: CHECK_WIDTH, height: PROBE_HEIGHT });
    checkPage(attributes, label);
    const raw = attributes["data-preview-check"];
    if (!raw) {
      return { ok: false, lines: [`✗ ${label}：页面没有写下自检结果`] };
    }
    return JSON.parse(raw);
  } catch (error) {
    if (error instanceof PreviewScriptError) {
      return { ok: false, lines: [`✗ ${error.message.replace(/\n/g, "\n    ")}`] };
    }
    throw error;
  }
}

function runChecks(browser, indexPath) {
  const started = Date.now();
  let allOk = true;
  for (const [id, title] of CHECKS) {
    let ok = true;
    const lines = [];
    if (id === "7") {
      for (const [scenario, states] of Object.entries(DEFAULT_MATRIX)) {
        for (const state of states) {
          const result = runCheckPage(browser, indexPath, { check: "text", scenario, state });
          ok = ok && result.ok;
          lines.push(...result.lines);
        }
      }
    } else {
      const result = runCheckPage(browser, indexPath, { check: id });
      ok = result.ok;
      lines.push(...result.lines);
    }
    allOk = allOk && ok;
    say(`${ok ? "成立" : "不成立"}  ${id}. ${title}`);
    for (const line of lines) {
      say(`      ${line}`);
    }
  }
  say(`自检${allOk ? "全部成立" : "有不成立的"}，用时 ${((Date.now() - started) / 1000).toFixed(1)} 秒。`);
  return allOk;
}

// ---------------------------------------------------------------- 主流程

async function main() {
  const { shots, check } = parseArgs(process.argv.slice(2));
  const indexPath = await buildPage();
  say(`页面已生成：${path.relative(PLUGIN_DIR, indexPath)}（也可以直接用浏览器打开，网址参数 ?scenario=big&state=review&width=400&theme=dark）`);
  say(APPROXIMATION_NOTE);

  const browser = findBrowser();
  if (browser === null && check) {
    throw new PreviewScriptError(
      "没有找到浏览器，没法自检。指定浏览器：KS_PREVIEW_BROWSER=/path/to/chrome npm run preview:panel -- --check"
    );
  }
  if (browser !== null && check) {
    say(`浏览器：${browser}`);
    if (!runChecks(browser, indexPath)) {
      process.exitCode = 1;
    }
    return;
  }
  if (browser === null) {
    say("没有找到浏览器，没有截图。");
    say("指定浏览器：KS_PREVIEW_BROWSER=/path/to/chrome npm run preview:panel");
    say("（Chrome、Chromium，或 Playwright 的 chrome-headless-shell 都可以；也会自动找 ~/.cache/ms-playwright、PATH 里的 chromium / google-chrome、macOS 的 /Applications/Google Chrome.app。）");
    return;
  }
  say(`浏览器：${browser}`);
  fs.mkdirSync(OUT_DIR, { recursive: true });

  const started = Date.now();
  for (const shot of shots) {
    const { file, size } = shoot(browser, indexPath, shot);
    say(`  ${path.relative(PLUGIN_DIR, file)}  ${size.width}×${size.height}`);
  }
  say(`共 ${shots.length} 张截图，用时 ${((Date.now() - started) / 1000).toFixed(1)} 秒。`);
  say(APPROXIMATION_NOTE);
}

main().catch((error) => {
  if (error instanceof PreviewScriptError) {
    console.error(error.message);
  } else {
    console.error(error);
  }
  process.exitCode = 1;
});
