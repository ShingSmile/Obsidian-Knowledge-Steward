#!/usr/bin/env bash
# 安装 Knowledge Steward 后端：找 Python 3.12 以上 → 建 backend/.venv → 装依赖 → 没有 backend/.env 时从模板复制。
#
#   bash scripts/install_backend.sh
#
# 可以重复运行：已有的虚拟环境接着用，已有的 backend/.env 不动（也不读它的内容）。
# 不替你安装 Python：找不到合适的版本时说明怎么装，然后退出（退出码 1）。
# 只用 POSIX 写法，macOS 自带的 bash 3.2 也能跑。

set -eu

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
BACKEND_DIR="$ROOT_DIR/backend"
VENV_DIR="$BACKEND_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
ENV_FILE="$BACKEND_DIR/.env"
ENV_TEMPLATE="$BACKEND_DIR/.env.example"

say() {
    printf '%s\n' "$*"
}

fail() {
    printf '安装没有完成：%s\n' "$*" >&2
    exit 1
}

# 这个解释器能不能用、版本是不是 3.12 以上。
is_python_312() {
    "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1
}

python_version() {
    "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null
}

[ -f "$BACKEND_DIR/pyproject.toml" ] || fail "找不到 $BACKEND_DIR/pyproject.toml；请在仓库里运行这个脚本。"
[ -f "$ENV_TEMPLATE" ] || fail "找不到配置模板 $ENV_TEMPLATE。"

# ---- 1. 虚拟环境
if [ -e "$VENV_DIR" ]; then
    if [ ! -x "$VENV_PYTHON" ] || ! is_python_312 "$VENV_PYTHON"; then
        say "已有的 backend/.venv 用不了（可能是 Python 升级或被移动过），或者版本低于 3.12。"
        say "删掉它再重跑这个脚本："
        say "    rm -rf \"$VENV_DIR\""
        say "    bash scripts/install_backend.sh"
        exit 1
    fi
    say "[1/3] 接着用已有的虚拟环境 backend/.venv（Python $(python_version "$VENV_PYTHON")）。"
else
    PYTHON=""
    for candidate in python3.13 python3.12 python3; do
        if command -v "$candidate" >/dev/null 2>&1 && is_python_312 "$candidate"; then
            PYTHON=$(command -v "$candidate")
            break
        fi
    done
    if [ -z "$PYTHON" ]; then
        say "没有找到 Python 3.12 或更新的版本（试过 python3.13、python3.12、python3）。"
        if command -v python3 >/dev/null 2>&1; then
            found=$(python_version python3 || true)
            say "现在的 python3 版本：${found:-无法运行}。"
        fi
        say "请先自己装一个，再重跑这个脚本。任选一种："
        say "  - 从 https://www.python.org/downloads/ 下载 macOS 安装包（3.12 或更新）；"
        say "  - 用 Homebrew：brew install python@3.12"
        exit 1
    fi
    say "[1/3] 用 $PYTHON（Python $(python_version "$PYTHON")）建虚拟环境 backend/.venv ..."
    if ! "$PYTHON" -m venv "$VENV_DIR"; then
        rm -rf "$VENV_DIR"
        fail "建虚拟环境失败。Linux 上可能要先装 python3-venv 这类系统包；macOS 上换一个从 python.org 或 Homebrew 装的 Python 再试。"
    fi
fi

# ---- 2. 依赖（第一次要从 PyPI 下载，需要联网）
say "[2/3] 安装后端和它的依赖（pip install -e backend）..."
if ! "$VENV_PYTHON" -m pip install --disable-pip-version-check -e "$BACKEND_DIR"; then
    fail "pip 安装失败，看上面的报错；多半是网络问题，联网后重跑这个脚本即可。"
fi
"$VENV_PYTHON" -c 'import app.main' >/dev/null 2>&1 \
    || fail "依赖装完了，但后端导入失败；请运行 backend/.venv/bin/python -c 'import app.main' 看报错。"

# ---- 3. 配置文件：只在没有时复制模板，已有的绝不覆盖、不读出内容
if [ -e "$ENV_FILE" ]; then
    say "[3/3] 已有 backend/.env，没有改动它。"
else
    cp "$ENV_TEMPLATE" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    say "[3/3] 从模板建了 backend/.env（只有你自己能读写）。"
fi

say ""
say "后端装好了。下一步："
say "  1. 打开 backend/.env，填库目录和两个模型的地址、密钥、模型名（每一项的说明在文件里，"
say "     也见 docs/安装与试用.md 第 3 节）。"
say "  2. 启动后端（这个终端窗口要一直开着）："
say "         bash scripts/run_backend.sh"
say "  3. 另开一个终端确认它起来了："
say "         curl -s http://127.0.0.1:8787/health"
say "  4. 装 Obsidian 插件：见 docs/安装与试用.md 第 4 节。"
