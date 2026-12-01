#!/usr/bin/env bash
# T10: M1 baseline -- check inputs, (optionally) run the judges, score every
# run, merge the report, publish the summary.
#
#   A1_RUN=<run_dir> A2_RUN=<run_dir> B_RUN=<run_dir> [OUT_DIR=<dir>] [BATCH_ID=<id>] \
#       bash eval/relations/m1_baseline.sh [--no-publish]
#
# A1_RUN / A2_RUN / B_RUN: existing judging run directories (manifest.json +
#   judgments.jsonl). All three given = score only (the normal T10 use). A
#   system whose variable is unset is judged first with run_judges.py (B then
#   needs the model env vars already exported by the caller).
# OUT_DIR: batch output directory; default data/private/replay/v2/reports/<BATCH_ID>
#   (BATCH_ID defaults to m1-<UTC timestamp>). Must not exist or be empty;
#   inside the repo it must be git-ignored.
# --no-publish (or M1_NO_PUBLISH=1): skip copying the merged summary to
#   eval/results/relations/m1-baseline-summary.json. Publishing is refused if
#   any judging or scoring run is not official.
#
# Writes under OUT_DIR: <run_id>/{report.md,report.json,summary.json,manifest.json}
# per scored run (score.py), then report.md + m1-baseline-summary.json
# (m1_report.py). Nothing is written to a non-ignored repo path before the
# publish step: score.py records whether the tree is clean when it starts, so
# a stray write would make every later scoring run non-official. The script
# checks `git status --porcelain` is unchanged across scoring to enforce that.
#
# Never calls a model unless a judge has to be run from scratch (B).
set -euo pipefail

CALLER_PWD="$PWD"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY="backend/.venv/bin/python"
V2="data/private/replay/v2"
PAIRS="$V2/pairs.jsonl"
PAIRS_HASH_FILE="$V2/pairs.sha256"
LABELS="$V2/labels.primary.jsonl"
STATS="$V2/pairs_stats.json"
PRICES="eval/relations/prices.json"
# New-section vectorizing calls (T10 card, "新章节向量调用的账本").
INDEX_LEDGERS=(
  "$V2/runs/pairs-20261130-075419-adaf86d/ledger.jsonl"
  "$V2/runs/index-20261130-072224-af6efdb/ledger.jsonl"
  "$V2/runs/index-20261130-072937-af6efdb/ledger.jsonl"
)
PUBLISH_PATH="eval/results/relations/m1-baseline-summary.json"
MAX_B_FAIL_RATE="0.05"
SYSTEMS=(A1 A2 B)

die() {
  echo "STOP: $*" >&2
  exit 1
}

abs_from_caller() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *) printf '%s\n' "$CALLER_PWD/$1" ;;
  esac
}

publish=1
if [[ "${M1_NO_PUBLISH:-}" == "1" ]]; then
  publish=0
fi
for arg in "$@"; do
  case "$arg" in
    --no-publish) publish=0 ;;
    -h | --help)
      sed -n '2,/^set -euo pipefail/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) die "未知参数: $arg" ;;
  esac
done

[[ -x "$PY" ]] || die "找不到 $PY"

# -- output directory ---------------------------------------------------------
BATCH_ID="${BATCH_ID:-m1-$(date -u +%Y%m%d-%H%M%S)}"
if [[ -n "${OUT_DIR:-}" ]]; then
  OUT_DIR="$(abs_from_caller "$OUT_DIR")"
else
  OUT_DIR="$ROOT/$V2/reports/$BATCH_ID"
fi
if [[ -e "$OUT_DIR" ]]; then
  [[ -d "$OUT_DIR" ]] || die "OUT_DIR 已存在且不是目录: $OUT_DIR"
  [[ -z "$(ls -A "$OUT_DIR")" ]] || die "OUT_DIR 已存在且非空，拒绝覆盖: $OUT_DIR"
fi
case "$OUT_DIR/" in
  "$ROOT/"*)
    git check-ignore -q -- "$OUT_DIR/.probe" ||
      die "OUT_DIR 在仓库里但没被 .gitignore 忽略，评分会把工作区弄脏: $OUT_DIR"
    ;;
esac

# -- static pre-checks --------------------------------------------------------
echo "== 前置检查"
for path in "$PAIRS" "$PAIRS_HASH_FILE" "$LABELS" "$STATS" "$PRICES" "${INDEX_LEDGERS[@]}"; do
  [[ -f "$path" ]] || die "缺少输入文件: $path"
done

check_out="$("$PY" eval/relations/build_pairs.py --check --version v2 2>&1)" ||
  die "build_pairs.py --check --version v2 没通过:
$check_out"
[[ "$(printf '%s\n' "$check_out" | tail -n 1)" == "OK" ]] ||
  die "build_pairs.py --check --version v2 没打印 OK:
$check_out"
echo "build_pairs.py --check --version v2: OK"

PAIRS_SHA256="$(awk 'NR == 1 { print $1 }' "$PAIRS_HASH_FILE")"
[[ "$PAIRS_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "$PAIRS_HASH_FILE 格式不对"

"$PY" - "$PAIRS" "$LABELS" <<'PY' || die "标注没有覆盖全部候选对"
import sys
from app.relations.contracts import CandidatePair, LabelRecord
from app.relations.jsonl import latest_labels, read_jsonl

pairs_path, labels_path = sys.argv[1:3]
pair_ids = {pair.pair_id for pair in read_jsonl(pairs_path, CandidatePair)}
primary = {pid for (pid, annotator) in latest_labels(read_jsonl(labels_path, LabelRecord)) if annotator == "primary"}
missing = pair_ids - primary
print(f"labels.primary 覆盖: {len(pair_ids & primary)}/{len(pair_ids)}（标注里多出的 pair_id: {len(primary - pair_ids)}）")
sys.exit(1 if missing else 0)
PY

# -- judging runs (reuse or run) ----------------------------------------------
declare -A RUN_DIRS=()
for system in "${SYSTEMS[@]}"; do
  var="${system}_RUN"
  if [[ -n "${!var:-}" ]]; then
    RUN_DIRS[$system]="$(abs_from_caller "${!var}")"
    echo "$system: 复用运行目录 ${RUN_DIRS[$system]}"
    continue
  fi
  if [[ "$system" == "B" ]]; then
    # B 只跑一次正式运行 (T10 card): never start a second one by accident.
    existing_b="$("$PY" - "$V2/runs" "$PAIRS_SHA256" <<'PY'
import json
import sys
from pathlib import Path

runs_dir, pairs_sha256 = Path(sys.argv[1]), sys.argv[2]
for manifest_path in sorted(runs_dir.glob("B-*/manifest.json")):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("official") is True and pairs_sha256 in manifest.get("inputs", {}).values():
        print(manifest.get("run_id"))
PY
)"
    [[ -z "$existing_b" ]] ||
      die "未给 B_RUN，但同一份 pairs 上已有 B 正式运行（$(echo "$existing_b" | tr '\n' ' ')）；B 只跑一次，请用 B_RUN= 复用"
  fi
  echo "== $system: 未给 $var，调 run_judges.py 从零跑"
  judge_out="$("$PY" eval/relations/run_judges.py --system "$system" --pairs "$PAIRS")" ||
    die "run_judges.py --system $system 失败"
  printf '%s\n' "$judge_out"
  run_id="$(printf '%s\n' "$judge_out" | sed -n 's/^run_id=\([^ ]*\) .*/\1/p' | tail -n 1)"
  [[ -n "$run_id" ]] || die "没从 run_judges.py 的输出里读到 run_id"
  RUN_DIRS[$system]="$ROOT/$V2/runs/$run_id"
done

# -- run-directory checks -----------------------------------------------------
echo "== 运行目录检查"
declare -A RUN_IDS=()
for system in "${SYSTEMS[@]}"; do
  run_dir="${RUN_DIRS[$system]}"
  [[ -f "$run_dir/manifest.json" ]] || die "$system: 运行目录缺 manifest.json（运行还没结束？）: $run_dir"
  [[ -f "$run_dir/judgments.jsonl" ]] || die "$system: 运行目录缺 judgments.jsonl: $run_dir"
  "$PY" - "$system" "$run_dir" "$PAIRS" "$PAIRS_SHA256" "$MAX_B_FAIL_RATE" <<'PY' || die "$system: 运行目录检查没通过"
import json
import sys
from pathlib import Path

from app.relations.contracts import CandidatePair, PairJudgment
from app.relations.jsonl import read_jsonl
from app.relations.manifest import sha256_file

system, run_dir, pairs_path, pairs_sha256, max_fail_rate = sys.argv[1:6]
run_dir = Path(run_dir)
manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
problems = []
if manifest.get("official") is not True or manifest.get("git_dirty") is not False:
    problems.append("manifest 不是 official=true")
pairs_inputs = [h for p, h in manifest.get("inputs", {}).items() if Path(p).name == "pairs.jsonl"]
if not pairs_inputs or any(h != pairs_sha256 for h in pairs_inputs):
    problems.append("manifest.inputs 里 pairs 的哈希不等于 pairs.sha256")
config = manifest.get("config", {})
if config.get("limit") is not None:
    problems.append(f"config.limit 不为空（{config.get('limit')!r}）")
if config.get("system") != system:
    problems.append(f"config.system={config.get('system')!r}，不是 {system}")
if config.get("dataset_version") != "replay-v2":
    problems.append(f"config.dataset_version={config.get('dataset_version')!r}，不是 replay-v2")
judgments_path = run_dir / "judgments.jsonl"
recorded = [h for p, h in manifest.get("outputs", {}).items() if Path(p).name == "judgments.jsonl"]
if not recorded or recorded[0] != sha256_file(judgments_path):
    problems.append("judgments.jsonl 的哈希和 manifest.outputs 记录的不一致")

pair_ids = {pair.pair_id for pair in read_jsonl(pairs_path, CandidatePair)}
latest = {}
for judgment in read_jsonl(judgments_path, PairJudgment):
    latest[judgment.pair_id] = judgment
failed = sum(1 for pid in pair_ids if pid in latest and latest[pid].status == "failed")
missing = len(pair_ids - set(latest))
extra = len(set(latest) - pair_ids)
rate = (failed + missing) / len(pair_ids) if pair_ids else 1.0
print(
    f"{system}: run_id={manifest.get('run_id')} official={manifest.get('official')} "
    f"judgments={len(latest)}/{len(pair_ids)} failed={failed} missing={missing} extra={extra} "
    f"失败+缺失={rate:.2%}"
)
if extra:
    problems.append(f"judgments 里有 {extra} 个 pair_id 不在 pairs.jsonl 里")
if system == "B" and rate > float(max_fail_rate):
    problems.append(f"B 的失败+缺失判断 {failed + missing}/{len(pair_ids)} 超过 {float(max_fail_rate):.0%}，停下不出数")
for problem in problems:
    print(f"  {system}: {problem}", file=sys.stderr)
sys.exit(1 if problems else 0)
PY
  RUN_IDS[$system]="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["run_id"])' "$run_dir/manifest.json")"
done

run_dir_args=()
for system in "${SYSTEMS[@]}"; do
  run_dir_args+=("${RUN_DIRS[$system]}")
done
"$PY" - "$PRICES" "${#INDEX_LEDGERS[@]}" "${INDEX_LEDGERS[@]}" "${run_dir_args[@]}" <<'PY' || die "价格表缺少用到的模型或其来源"
import json
import sys
from pathlib import Path

prices_path = Path(sys.argv[1])
n_index = int(sys.argv[2])
index_ledgers = [Path(p) for p in sys.argv[3 : 3 + n_index]]
run_dirs = [Path(p) for p in sys.argv[3 + n_index :]]
models = set()
for ledger in [*index_ledgers, *(d / "ledger.jsonl" for d in run_dirs)]:
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.strip():
                models.add(json.loads(line)["model"])
for run_dir in run_dirs:
    model = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8")).get("config", {}).get("model")
    if model:
        models.add(model)
table = json.loads(prices_path.read_text(encoding="utf-8")).get("models", {})
bad = sorted(m for m in models if not (table.get(m) or {}).get("source_url") or not (table.get(m) or {}).get("checked_at"))
print(f"价格表: 用到的模型 {sorted(models)}；缺 source_url / checked_at 的: {bad or '无'}")
sys.exit(1 if bad else 0)
PY

# -- scoring (nothing may be written to a non-ignored repo path from here on) --
mkdir -p "$OUT_DIR"
status_before="$(git status --porcelain)"
index_args=()
for ledger in "${INDEX_LEDGERS[@]}"; do
  index_args+=(--index-ledger "$ledger")
done
score_args=()
for system in "${SYSTEMS[@]}"; do
  dest="$OUT_DIR/${RUN_IDS[$system]}"
  if ((${#score_args[@]})); then
    # score.py's run_id has one-second resolution: two scorings started in
    # the same second would share a scoring run_id.
    sleep 1
  fi
  echo "== 评分 $system -> $dest"
  "$PY" eval/relations/score.py \
    --pairs "$PAIRS" \
    --labels "$LABELS" \
    --run "${RUN_DIRS[$system]}" \
    --prices "$PRICES" \
    --sections-per-note "$STATS" \
    "${index_args[@]}" \
    --out "$dest" \
    --summary-out "$dest/summary.json" ||
    die "score.py 评分 $system 失败"
  score_args+=(--score "$system=$dest")
done

echo "== 合并报表"
"$PY" eval/relations/m1_report.py "${score_args[@]}" --prices "$PRICES" --out "$OUT_DIR" ||
  die "m1_report.py 失败"

status_after="$(git status --porcelain)"
[[ "$status_before" == "$status_after" ]] ||
  die "评分期间仓库工作区有变化（有文件写进了未忽略的位置），本批评分不可信"

# -- publish ------------------------------------------------------------------
summary_path="$OUT_DIR/m1-baseline-summary.json"
if ((publish)); then
  official="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["official"])' "$summary_path")"
  [[ "$official" == "True" ]] || die "合并摘要不是 official，拒绝发布（试跑请加 --no-publish）"
  mkdir -p "$(dirname "$PUBLISH_PATH")"
  cp "$summary_path" "$PUBLISH_PATH"
  echo "已发布: $PUBLISH_PATH"
else
  echo "跳过发布（--no-publish）"
fi
echo "批次目录: $OUT_DIR"
