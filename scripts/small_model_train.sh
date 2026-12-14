#!/usr/bin/env bash
# M4 小模型：在 Mac 上训练和预测（重排模型 BAAI/bge-reranker-v2-m3 加三类的头，整体微调）。
#
#   bash scripts/small_model_train.sh smoke [--bundle 训练包] [其他参数]   几分钟的冒烟：确认下载、设备、内存，量速度
#   bash scripts/small_model_train.sh train --bundle 训练包 [其他参数]     全量训练，然后预测
#   bash scripts/small_model_train.sh help
#
# 第一次运行在仓库根目录建 .venv-train/，装 eval/small_model/requirements-train.txt 里的依赖
# （PyTorch、transformers）；依赖文件改了会自动重装。其余参数原样交给
# eval/small_model/train_reranker.py（smoke --help、train --help 看全部参数）。
#
# 环境变量：
#   HF_ENDPOINT       换 HuggingFace 的下载地址（连不上时用镜像，例如 https://hf-mirror.com）
#   PIP_INDEX_URL     换 PyPI 的地址（pip 自己认，例如 https://pypi.tuna.tsinghua.edu.cn/simple）
#   PYTHON            指定建虚拟环境用的 Python（默认依次找 python3.13、python3.12、python3.11、python3）
#   SMALL_MODEL_VENV  虚拟环境的位置（默认 仓库根目录/.venv-train）
# 只用 POSIX 写法，macOS 自带的 bash 3.2 也能跑。

set -eu

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
VENV_DIR=${SMALL_MODEL_VENV:-"$ROOT_DIR/.venv-train"}
VENV_PYTHON="$VENV_DIR/bin/python"
REQUIREMENTS="$ROOT_DIR/eval/small_model/requirements-train.txt"
TRAIN_SCRIPT="$ROOT_DIR/eval/small_model/train_reranker.py"
STAMP="$VENV_DIR/.requirements.sha256"

usage() {
    cat <<'EOF'
用法：
  bash scripts/small_model_train.sh smoke [--bundle 训练包.tar.gz] [其他参数]
      几分钟的冒烟：下载基座、确认设备和内存、量 512 和 1024 两种长度的速度；
      给了训练包就顺便检查它，并估计全量训练要多久。
  bash scripts/small_model_train.sh train --bundle 训练包.tar.gz [其他参数]
      全量训练，然后给训练包里要预测的章节对打分。
  bash scripts/small_model_train.sh help
      显示这段说明。smoke --help、train --help 显示全部参数。

常用参数：--batch-size 2 --grad-accum 8 --max-length 1024 --epochs 3 --activation-checkpointing
连不上 HuggingFace 时：HF_ENDPOINT=https://hf-mirror.com bash scripts/small_model_train.sh smoke
说明见 eval/small_model/README.md。
EOF
}

say() {
    printf '%s\n' "$*"
}

fail() {
    printf '没有开始：%s\n' "$*" >&2
    exit 1
}

# 参数错误：说明原因，再附上用法，退出码 2。
bad_args() {
    printf '参数不对：%s\n\n' "$*" >&2
    usage >&2
    exit 2
}

is_python_311() {
    "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

python_version() {
    "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null
}

find_python() {
    if [ -n "${PYTHON:-}" ]; then
        is_python_311 "$PYTHON" || fail "PYTHON=$PYTHON 用不了，或者版本低于 3.11。"
        command -v "$PYTHON"
        return
    fi
    for candidate in python3.13 python3.12 python3.11 python3; do
        if command -v "$candidate" >/dev/null 2>&1 && is_python_311 "$candidate"; then
            command -v "$candidate"
            return
        fi
    done
    say "没有找到 Python 3.11 或更新的版本（试过 python3.13、python3.12、python3.11、python3）。" >&2
    say "请先装一个再重跑：从 https://www.python.org/downloads/ 下载 macOS 安装包，或 brew install python@3.12。" >&2
    exit 1
}

# ---- 1. 子命令和参数（不需要虚拟环境就能检查的部分）
[ $# -ge 1 ] || bad_args "缺子命令（smoke 或 train）。"
COMMAND=$1
shift
case "$COMMAND" in
    help | -h | --help)
        usage
        exit 0
        ;;
    smoke | train) ;;
    *) bad_args "不认识的子命令：${COMMAND}（只有 smoke、train、help）。" ;;
esac

BUNDLE=""
WANTS_HELP=0
PREV=""
for arg in "$@"; do
    if [ "$PREV" = "--bundle" ]; then
        BUNDLE=$arg
    fi
    case "$arg" in
        --bundle=*) BUNDLE=${arg#--bundle=} ;;
        -h | --help) WANTS_HELP=1 ;;
    esac
    PREV=$arg
done
if [ "$WANTS_HELP" = 1 ]; then
    # 只显示参数说明：不建虚拟环境、不装依赖。
    if [ -x "$VENV_PYTHON" ]; then
        exec "$VENV_PYTHON" "$TRAIN_SCRIPT" "$COMMAND" --help
    fi
    PY=$(find_python)
    exec "$PY" "$TRAIN_SCRIPT" "$COMMAND" --help
fi
[ "$PREV" != "--bundle" ] || bad_args "--bundle 后面要跟训练包的路径。"
case "$BUNDLE" in
    --*) bad_args "--bundle 后面要跟训练包的路径，收到的是 ${BUNDLE}。" ;;
esac
if [ "$COMMAND" = "train" ] && [ -z "$BUNDLE" ]; then
    bad_args "train 要用 --bundle 指定训练包，例如 train --bundle data/private/m4/train_bundle.tar.gz"
fi
if [ -n "$BUNDLE" ] && [ ! -f "$BUNDLE" ]; then
    bad_args "找不到训练包：${BUNDLE}（相对路径从当前目录算，现在在 $(pwd)）"
fi

# ---- 2. 虚拟环境
if [ -e "$VENV_DIR" ]; then
    if [ ! -x "$VENV_PYTHON" ] || ! is_python_311 "$VENV_PYTHON"; then
        say "已有的 $VENV_DIR 用不了（可能 Python 升级过或被移动过），或者版本低于 3.11。删掉它再重跑：" >&2
        say "    rm -rf \"$VENV_DIR\"" >&2
        exit 1
    fi
else
    PY=$(find_python)
    if [ "$(uname -s)" = "Darwin" ]; then
        ARCH=$("$PY" -c 'import platform; print(platform.machine())')
        if [ "$ARCH" != "arm64" ]; then
            fail "$PY 是 $ARCH 版的 Python（多半在 Rosetta 下运行），PyTorch 没有这种 Mac 的安装包，也用不了 MPS。
请换 Apple 芯片原生的 Python（python.org 的 macOS 安装包，或 /opt/homebrew 下的 Homebrew），
再用 PYTHON=那个路径 bash scripts/small_model_train.sh $COMMAND ... 重跑。"
        fi
    fi
    say "[准备 1/2] 用 ${PY}（Python $(python_version "$PY")）建虚拟环境 $VENV_DIR ..."
    if ! "$PY" -m venv "$VENV_DIR"; then
        rm -rf "$VENV_DIR"
        fail "建虚拟环境失败；换一个从 python.org 或 Homebrew 装的 Python 再试（用 PYTHON=路径 指定）。"
    fi
fi

# ---- 3. 依赖：依赖文件没变就不重装
WANT_HASH=$("$VENV_PYTHON" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$REQUIREMENTS")
HAVE_HASH=$(cat "$STAMP" 2>/dev/null || true)
if [ "$WANT_HASH" != "$HAVE_HASH" ]; then
    say "[准备 2/2] 安装训练用的依赖（PyTorch、transformers；第一次要下载几百 MB）..."
    if ! "$VENV_PYTHON" -m pip install --disable-pip-version-check -r "$REQUIREMENTS"; then
        fail "依赖没装上，看上面的报错。多半是网络问题：联网后重跑；PyPI 慢可以换镜像，
例如 PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash scripts/small_model_train.sh $COMMAND ..."
    fi
    "$VENV_PYTHON" -c 'import torch, transformers' >/dev/null 2>&1 \
        || fail "依赖装完了但导入失败；运行 $VENV_PYTHON -c 'import torch, transformers' 看报错。"
    printf '%s\n' "$WANT_HASH" >"$STAMP"
fi

# ---- 4. 磁盘提醒（不拦）：基座约 2.3 GB，每次训练存一份模型约 2.3 GB
AVAIL_KB=$(df -Pk "$ROOT_DIR" | awk 'NR == 2 { print $4 }')
if [ -n "$AVAIL_KB" ] && [ "$AVAIL_KB" -lt 8000000 ]; then
    say "提醒：仓库所在的磁盘只剩约 $((AVAIL_KB / 1000000)) GB；基座和训练出的模型各要约 2.3 GB。"
fi

say "HuggingFace 下载地址：${HF_ENDPOINT:-https://huggingface.co（默认；连不上就设 HF_ENDPOINT=https://hf-mirror.com）}"
export PYTORCH_ENABLE_MPS_FALLBACK="${PYTORCH_ENABLE_MPS_FALLBACK:-1}"
exec "$VENV_PYTHON" "$TRAIN_SCRIPT" "$COMMAND" "$@"
