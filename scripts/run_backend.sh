#!/usr/bin/env bash
# 启动 Knowledge Steward 后端（只监听本机 127.0.0.1）。
#
#   bash scripts/run_backend.sh [--vault 库目录] [--port 端口]
#
# 先把 backend/.env 导进环境（后端自己不读这个文件），给了 --vault 就用它覆盖 KS_VAULT_DIR，
# 然后在 backend/ 下前台运行 uvicorn app.main:app。按 Ctrl+C 停止。
# 端口：--port，没给时用 .env 里的 KS_PORT，再没有就是 8787。
# 只用 POSIX 写法，macOS 自带的 bash 3.2 也能跑。

set -eu

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
BACKEND_DIR="$ROOT_DIR/backend"
VENV_PYTHON="$BACKEND_DIR/.venv/bin/python"
ENV_FILE="$BACKEND_DIR/.env"
HOST=127.0.0.1
DEFAULT_PORT=8787

usage() {
    printf '%s\n' "用法：bash scripts/run_backend.sh [--vault 库目录] [--port 端口]"
}

fail() {
    printf '后端没有启动：%s\n' "$*" >&2
    exit 1
}

VAULT_ARG=""
PORT_ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --vault)
            [ $# -ge 2 ] || fail "--vault 后面要跟库目录。"
            VAULT_ARG=$2
            shift 2
            ;;
        --vault=*)
            VAULT_ARG=${1#--vault=}
            shift
            ;;
        --port)
            [ $# -ge 2 ] || fail "--port 后面要跟端口号。"
            PORT_ARG=$2
            shift 2
            ;;
        --port=*)
            PORT_ARG=${1#--port=}
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            fail "不认识的参数：$1"
            ;;
    esac
done

if [ ! -x "$VENV_PYTHON" ] || ! "$VENV_PYTHON" -c 'import uvicorn' >/dev/null 2>&1; then
    fail "后端还没装好。先在仓库根目录运行：bash scripts/install_backend.sh"
fi
[ -f "$ENV_FILE" ] || fail "没有 backend/.env。先运行 bash scripts/install_backend.sh（它会从模板建一个），再把它填好。"

# ---- 导入配置（不打印任何值）
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# ---- 库目录
if [ -n "$VAULT_ARG" ]; then
    KS_VAULT_DIR=$VAULT_ARG
fi
VAULT_DIR=${KS_VAULT_DIR:-}
case "$VAULT_DIR" in
    "~/"*) VAULT_DIR="$HOME/${VAULT_DIR#"~/"}" ;;
esac
if [ -n "$VAULT_DIR" ]; then
    [ -d "$VAULT_DIR" ] || fail "库目录不存在或不是文件夹：${VAULT_DIR}（检查 --vault 或 backend/.env 里的 KS_VAULT_DIR）。"
    VAULT_DIR=$(cd "$VAULT_DIR" && pwd)
    KS_VAULT_DIR=$VAULT_DIR
    export KS_VAULT_DIR
else
    unset KS_VAULT_DIR
    printf '%s\n' "注意：没有设库目录（--vault 或 backend/.env 里的 KS_VAULT_DIR）。后端照常启动，但库目录会落到仓库下的 sample_vault；仓库已经不带示例库，这个文件夹不存在，读不到任何笔记（健康检查里笔记数是 0）。" >&2
fi

# ---- 端口：空串会让后端读配置时出错，所以先定下来再导出
PORT=${PORT_ARG:-${KS_PORT:-$DEFAULT_PORT}}
case "$PORT" in
    ''|*[!0-9]*) fail "端口要是数字：$PORT" ;;
esac
if [ "${#PORT}" -gt 5 ] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
    fail "端口要在 1 到 65535 之间：$PORT"
fi
KS_HOST=$HOST
KS_PORT=$PORT
export KS_HOST KS_PORT
# 产品库的路径写成空串时后端会把它当成当前目录：空串就按没设处理。
if [ -z "${KS_INDEX_DB_PATH:-}" ]; then
    unset KS_INDEX_DB_PATH
fi

printf '%s\n' "启动后端：http://$HOST:$PORT"
if [ -n "$VAULT_DIR" ]; then
    printf '%s\n' "库目录：$VAULT_DIR"
fi
printf '%s\n' "这个窗口要一直开着；按 Ctrl+C 停止后端。"

cd "$BACKEND_DIR"
exec "$VENV_PYTHON" -m uvicorn app.main:app --host "$HOST" --port "$PORT"
