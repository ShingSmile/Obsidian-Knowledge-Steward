#!/usr/bin/env bash
# 打包 Obsidian 插件：在 plugin/ 下 npm ci → npm run typecheck → npm run build，
# 再把 main.js、manifest.json、styles.css 打成 dist/obsidian-knowledge-steward-<版本>.zip（版本取自 manifest.json）。
#
#   bash scripts/package_plugin.sh
#
# zip 里是一个以插件 id（manifest.json 的 id）命名的文件夹，里面正好这三个文件；拿到 zip 的人解压后把这个文件夹
# 放进库的 .obsidian/plugins/ 即可，不用装 Node。打 zip 用 Python 自带的 zipfile（先找 backend/.venv，再找 python3）。
# 只用 POSIX 写法，macOS 自带的 bash 3.2 也能跑。

set -eu

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
PLUGIN_DIR="$ROOT_DIR/plugin"
DIST_DIR="$ROOT_DIR/dist"

fail() {
    printf '打包没有完成：%s\n' "$*" >&2
    exit 1
}

command -v npm >/dev/null 2>&1 || fail "找不到 npm：打包要先装 Node.js（带 npm）。只装插件的人不用打包，直接用别人给的 zip。"
if [ -x "$ROOT_DIR/backend/.venv/bin/python" ]; then
    PYTHON="$ROOT_DIR/backend/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON=$(command -v python3)
else
    fail "找不到 Python（打 zip 用）：先运行 bash scripts/install_backend.sh，或者装一个 python3。"
fi

cd "$PLUGIN_DIR"
printf '%s\n' "[1/4] npm ci"
npm ci
printf '%s\n' "[2/4] npm run typecheck"
npm run typecheck
printf '%s\n' "[3/4] npm run build"
npm run build

printf '%s\n' "[4/4] 打 zip"
mkdir -p "$DIST_DIR"
"$PYTHON" - "$PLUGIN_DIR" "$DIST_DIR" <<'PY'
import json
import os
import re
import sys
import zipfile
from pathlib import Path

plugin_dir = Path(sys.argv[1])
dist_dir = Path(sys.argv[2])
files = ("main.js", "manifest.json", "styles.css")

manifest = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
plugin_id = manifest.get("id")
version = manifest.get("version")
for name, value in (("id", plugin_id), ("version", version)):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]*", value):
        sys.exit(f"打包没有完成：manifest.json 里的 {name} 不对：{value!r}")
for name in files:
    if not (plugin_dir / name).is_file():
        sys.exit(f"打包没有完成：plugin/{name} 不存在（构建失败了？）")

target = dist_dir / f"obsidian-knowledge-steward-{version}.zip"
partial = target.with_name(target.name + ".partial")
with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
    for name in files:
        archive.write(plugin_dir / name, arcname=f"{plugin_id}/{name}")
os.replace(partial, target)

print(f"生成了 {target}")
with zipfile.ZipFile(target) as archive:
    for info in archive.infolist():
        print(f"  {info.filename}  {info.file_size} 字节")
print(f"装法：解压后把 {plugin_id} 文件夹整个放进库的 .obsidian/plugins/ 下（见 docs/安装与试用.md 第 4 节）。")
PY
