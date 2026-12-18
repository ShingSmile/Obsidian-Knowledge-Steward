#!/usr/bin/env bash
# 在自己的库上提取知识库规范、挑出同意的规则（线上判断只用你同意的）。
#
#   bash scripts/vault_guide.sh extract [--vault 库目录]
#   bash scripts/vault_guide.sh show    [--vault 库目录]
#   bash scripts/vault_guide.sh approve [--vault 库目录] 规则编号… | --all | --none
#
# 先把 backend/.env 导进环境（和 run_backend.sh 一样），给了 --vault 就用它覆盖 KS_VAULT_DIR，
# 然后转给 eval/writeback/vault_guide.py。extract 会调用强模型、花一点钱；草稿和生效的规范都放在
# 数据目录（KS_RELATION_LIVE_DIR）的 guide/ 下，不会往库目录里写文件。
# 只用 POSIX 写法，macOS 自带的 bash 3.2 也能跑。

set -eu

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
BACKEND_DIR="$ROOT_DIR/backend"
VENV_PYTHON="$BACKEND_DIR/.venv/bin/python"
ENV_FILE="$BACKEND_DIR/.env"
CLI="$ROOT_DIR/eval/writeback/vault_guide.py"

usage() {
    printf '%s\n' "用法：bash scripts/vault_guide.sh <子命令> [--vault 库目录] [参数]"
    printf '%s\n' ""
    printf '%s\n' "子命令："
    printf '%s\n' "  extract                      读库的 git 修改历史，让强模型总结规则，写成草稿（要花钱）"
    printf '%s\n' "  show                         看生效的规范，和草稿里还没同意的规则编号"
    printf '%s\n' "  approve 规则编号…            把同意的规则写成生效的规范，如 approve R1 R3"
    printf '%s\n' "  approve --all                草稿里的规则全部同意"
    printf '%s\n' "  approve --none               一条都不同意（删掉生效的规范，线上判断不带规范）"
    printf '%s\n' ""
    printf '%s\n' "先 extract 看总结出的规则，再 approve 写上同意的。不做这一步系统照常工作，只是判断时不带规范。"
}

fail() {
    printf '没有运行：%s\n' "$*" >&2
    exit 1
}

# ---- 先挑出 --vault，其余参数原样转给命令行（不用数组，bash 3.2 / POSIX 都能跑）
VAULT_ARG=""
SUB=""
if [ $# -eq 0 ]; then
    usage >&2
    exit 1
fi
for ARG in "$@"; do
    case "$ARG" in
        -h|--help)
            usage
            exit 0
            ;;
    esac
done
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
        *)
            SUB="$SUB
$1"
            shift
            ;;
    esac
done

if [ ! -x "$VENV_PYTHON" ]; then
    fail "后端还没装好。先在仓库根目录运行：bash scripts/install_backend.sh"
fi
[ -f "$ENV_FILE" ] || fail "没有 backend/.env。先运行 bash scripts/install_backend.sh（它会从模板建一个），再把它填好。"

# ---- 导入配置（不打印任何值）
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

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
    printf '%s\n' "注意：没有设库目录（--vault 或 backend/.env 里的 KS_VAULT_DIR），库目录会落到仓库下的 sample_vault；仓库已经不带示例库，这个文件夹不存在：extract 会报“库目录不存在”后退出，show 和 approve 不读库目录，照常运行。" >&2
fi
# 路径写成空串时后端会把它当成当前目录：空串就按没设处理。
for NAME in KS_RELATION_LIVE_DIR KS_INDEX_DB_PATH; do
    eval "VALUE=\${$NAME:-}"
    if [ -z "$VALUE" ]; then
        unset "$NAME"
    fi
done

# 把收集的参数（换行分隔）还原成位置参数
OLD_IFS=$IFS
IFS='
'
set -f
# shellcheck disable=SC2086
set -- $SUB
set +f
IFS=$OLD_IFS

cd "$BACKEND_DIR"
exec "$VENV_PYTHON" "$CLI" "$@"
