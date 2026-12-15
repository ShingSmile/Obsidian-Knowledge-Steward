"""M4b: pack the teacher's judgments and the pairs to predict into one training bundle.

    backend/.venv/bin/python eval/small_model/bundle.py \\
        --pairs <teacher pairs.jsonl> --teacher-labels <teacher_labels.jsonl> \\
        [--predict NAME=<pairs.jsonl> ...] [--out data/private/m4/train_bundle.tar.gz]

Runs on the dev machine. ``--pairs`` and every ``--predict`` file are
``CandidatePair`` JSONL (section pairs: ``new_section`` and
``candidate_section`` must be set); ``--teacher-labels`` is M4a's
``teacher_labels.jsonl`` (one line per judged pair, keys ``pair_id``,
``relation``, ``class3``, ``first_pass_relation``, ``first_pass_confidence``,
``verified``, ``run_id``). A pair in ``--pairs`` with no teacher line was not
judged: it is left out of training and counted. The training label is
``class3`` (M4a: handover when the first pass, ``first_pass_relation``, or the
final ``relation`` is merge or supersede; otherwise ``relation``). It is checked
against the relations: a final merge/supersede must be handover; a final
none/link must be itself, or handover when the first pass said merge or
supersede. Any other combination is refused.

The bundle is one ``.tar.gz`` (byte for byte the same for the same inputs and
code version) holding:

- ``manifest.json``: format version, text template version, label names, each
  file's row count and sha256, the three classes' counts, the inputs' sha256 and
  the code version. Read first; the training script refuses a bundle whose
  format version it does not know.
- ``train.jsonl``: ``pair_id``, ``group`` (a hash of the new note's key, used to
  hold out validation data by note), ``text_a``, ``text_b``, ``label`` (0 none,
  1 link, 2 handover). Only the teacher's three-class label is carried.
- ``predict-<NAME>.jsonl`` per ``--predict``: ``pair_id``, ``text_a``,
  ``text_b``. No label of any kind: the author's labels stay on this machine.

Text template v1 (``render_side``): each side is the note's title, folder, the
section's heading path and the section text, one paragraph (design doc 8.1:
the metadata the guide uses goes into the small model's input). Nothing is cut
here; long pairs are truncated when tokenized. M4d: the template lives in
``backend/app/relations/small_model.py`` (shared with the live analysis) and is
imported back here under its old names.

The bundle holds real note text, so it belongs under ``data/private/``. Stdout
carries counts and hashes only. Exit 0 on success, 1 on any input problem
(duplicate ``pair_id``, a missing field, a teacher line for an unknown pair, a
pair both trained on and predicted, an existing output file, ...), with the
problem in Chinese on stderr and no output file left behind.

This module's top level uses the standard library only (the contract model is
imported inside ``read_pairs``), because ``train_reranker.py`` imports the
format constants and ``read_bundle`` from it on the author's Mac, where the
backend is not installed. For the same reason the shared module is loaded from
its file (``_load_small_model``), not imported as ``app.relations.small_model``.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile
from types import ModuleType
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
SMALL_MODEL_PATH = BACKEND_DIR / "app" / "relations" / "small_model.py"
_SMALL_MODEL_NAME = "_ks_small_model_shared"


def _load_small_model() -> ModuleType:
    """``backend/app/relations/small_model.py`` (M4d: the text template and the encoding, shared with the live
    analysis), loaded from its file: importing it as ``app.relations.small_model`` would run the package's
    ``__init__``, which needs pydantic, and the Mac's training environment has only torch and transformers. The
    module uses the standard library only. Loaded once per process (kept in ``sys.modules`` under a private name)."""
    module = sys.modules.get(_SMALL_MODEL_NAME)
    if module is None:
        spec = importlib.util.spec_from_file_location(_SMALL_MODEL_NAME, SMALL_MODEL_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SMALL_MODEL_NAME] = module
        spec.loader.exec_module(module)
    return module


small_model = _load_small_model()
TEXT_TEMPLATE_VERSION: str = small_model.TEXT_TEMPLATE_VERSION
render_side = small_model.render_side

BUNDLE_FORMAT = 1
LABEL_NAMES: tuple[str, ...] = ("none", "link", "handover")
RELATION_TO_CLASS3 = {"none": "none", "link": "link", "merge": "handover", "supersede": "handover"}
HANDOVER_RELATIONS = frozenset({"merge", "supersede"})
TEACHER_KEYS = (
    "pair_id", "relation", "class3", "first_pass_relation", "first_pass_confidence", "verified", "run_id",
)
TRAIN_KEYS = ("pair_id", "group", "text_a", "text_b", "label")
PREDICT_KEYS = ("pair_id", "text_a", "text_b")
MANIFEST_NAME = "manifest.json"
TRAIN_NAME = "train.jsonl"
# The training script writes the held-out validation set's scores as
# ``predictions-val.jsonl``, so a predict set may not be called "val".
RESERVED_PREDICT_NAMES = frozenset({"val"})
_PREDICT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
DEFAULT_OUT = ROOT_DIR / "data" / "private" / "m4" / "train_bundle.tar.gz"


class BundleError(ValueError):
    """An input or bundle problem; the message is for the person running the script."""


def predict_file_name(name: str) -> str:
    return f"predict-{name}.jsonl"


def pair_texts(pair: Any) -> tuple[str, str]:
    """``(text_a, text_b)`` of a ``CandidatePair``: the new section, then the candidate section
    (``small_model.pair_texts``, after checking that it is a section pair)."""
    if pair.new_section is None or pair.candidate_section is None:
        raise BundleError(f"{pair.pair_id}: 不是章节对（new_section 或 candidate_section 缺失）")
    return small_model.pair_texts(pair)


def group_of(note_key: str) -> str:
    """The new note's group id: a hash of its key (never its path)."""
    return hashlib.sha256(note_key.encode("utf-8")).hexdigest()[:16]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _jsonl(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows).encode("utf-8")


# ---------------------------------------------------------------- reading inputs


def read_pairs(path: Path) -> list[Any]:
    """Read a ``CandidatePair`` JSONL file; every pair must be a section pair.

    Errors name the line and the field, never a field's value (the values are
    real note text).
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from pydantic import ValidationError

    from app.relations.contracts import CandidatePair

    pairs: list[Any] = []
    seen: set[str] = set()
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                pair = CandidatePair.model_validate_json(line)
            except ValidationError as exc:
                problems = "; ".join(
                    f"{'.'.join(str(part) for part in error['loc']) or '(整行)'}: {error['type']}"
                    for error in exc.errors(include_url=False, include_context=False, include_input=False)
                )
                raise BundleError(f"{path} 第 {line_no} 行不符合章节对契约：{problems}") from None
            if pair.new_section is None or pair.candidate_section is None:
                raise BundleError(f"{path} 第 {line_no} 行（{pair.pair_id}）不是章节对：new_section 或 candidate_section 缺失")
            if pair.pair_id in seen:
                raise BundleError(f"{path} 里 pair_id 重复：{pair.pair_id}")
            seen.add(pair.pair_id)
            pairs.append(pair)
    if not pairs:
        raise BundleError(f"{path} 里没有章节对")
    return pairs


def read_teacher_labels(path: Path) -> dict[str, dict[str, Any]]:
    """Read ``teacher_labels.jsonl`` into ``{pair_id: record}``, checking every line."""
    labels: dict[str, dict[str, Any]] = {}
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            where = f"{path} 第 {line_no} 行"
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BundleError(f"{where} 不是合法的 JSON（{exc.msg}）") from None
            if not isinstance(record, dict):
                raise BundleError(f"{where} 不是 JSON 对象")
            missing = [key for key in TEACHER_KEYS if key not in record]
            if missing:
                raise BundleError(f"{where} 缺字段：{', '.join(missing)}")
            pair_id = record["pair_id"]
            if not isinstance(pair_id, str) or not pair_id:
                raise BundleError(f"{where} 的 pair_id 不是非空字符串")
            relation, class3 = record["relation"], record["class3"]
            if relation not in RELATION_TO_CLASS3:
                raise BundleError(f"{where}（{pair_id}）的 relation 不是 none/link/merge/supersede 之一")
            if class3 not in LABEL_NAMES:
                raise BundleError(f"{where}（{pair_id}）的 class3 不是 none/link/handover 之一")
            first_pass = record["first_pass_relation"]
            if not class3_matches(relation, first_pass, class3):
                raise BundleError(
                    f"{where}（{pair_id}）的 class3={class3} 和 relation={relation}、"
                    f"first_pass_relation={first_pass} 对不上"
                )
            if pair_id in labels:
                raise BundleError(f"{path} 里 pair_id 重复：{pair_id}")
            labels[pair_id] = record
    return labels


def class3_matches(relation: str, first_pass_relation: object, class3: str) -> bool:
    """Whether ``class3`` is allowed for this final relation and first-pass relation.

    Final merge/supersede: only handover. Final none/link: the relation itself,
    or handover when the first pass was merge or supersede.
    """
    if relation in HANDOVER_RELATIONS:
        return class3 == "handover"
    return class3 == relation or (class3 == "handover" and first_pass_relation in HANDOVER_RELATIONS)


def parse_predict_arg(raw: str) -> tuple[str, Path]:
    name, sep, path = raw.partition("=")
    if not sep or not path:
        raise BundleError(f"--predict 要写成 名字=文件路径，收到的是：{raw}")
    if not _PREDICT_NAME.match(name):
        raise BundleError(f"--predict 的名字只能用字母、数字、- 和 _（且不以 - 或 _ 开头）：{name}")
    if name in RESERVED_PREDICT_NAMES:
        raise BundleError(f"--predict 的名字不能是 {name}（训练脚本用它命名留出验证集的预测）")
    return name, Path(path)


# ---------------------------------------------------------------- building


def build_bundle(
    train_pairs: list[Any],
    teacher: dict[str, dict[str, Any]],
    predict_sets: dict[str, list[Any]],
    *,
    input_hashes: dict[str, str],
    code_version: dict[str, Any],
) -> tuple[dict[str, bytes], dict[str, Any]]:
    """Build the bundle's files in memory. Returns ``({file name: bytes}, manifest)``.

    The files are ``manifest.json`` first, then ``train.jsonl``, then the
    predict files sorted by name (the order they go into the archive).
    """
    pair_ids = {pair.pair_id for pair in train_pairs}
    unknown = sorted(set(teacher) - pair_ids)
    if unknown:
        raise BundleError(
            f"老师的结论里有 {len(unknown)} 对不在章节对文件里（例如 {unknown[0]}）；两个文件可能不是同一批"
        )
    train_rows: list[dict[str, Any]] = []
    skipped = 0
    for pair in train_pairs:
        record = teacher.get(pair.pair_id)
        if record is None:
            skipped += 1
            continue
        text_a, text_b = pair_texts(pair)
        train_rows.append({
            "pair_id": pair.pair_id,
            "group": group_of(pair.new_note.note_key),
            "text_a": text_a,
            "text_b": text_b,
            "label": LABEL_NAMES.index(record["class3"]),
        })
    if not train_rows:
        raise BundleError("没有一对既在章节对文件里、又有老师的结论，训练集是空的")

    train_ids = {row["pair_id"] for row in train_rows}
    predict_files: dict[str, bytes] = {}
    for name in sorted(predict_sets):
        pairs = predict_sets[name]
        overlap = sorted(train_ids & {pair.pair_id for pair in pairs})
        if overlap:
            raise BundleError(
                f"要预测的集合 {name} 和训练集有 {len(overlap)} 对重复（例如 {overlap[0]}）；同一对不能既训练又预测"
            )
        rows = []
        for pair in pairs:
            text_a, text_b = pair_texts(pair)
            rows.append({"pair_id": pair.pair_id, "text_a": text_a, "text_b": text_b})
        predict_files[predict_file_name(name)] = _jsonl(rows)

    train_bytes = _jsonl(train_rows)
    counts = [0] * len(LABEL_NAMES)
    for row in train_rows:
        counts[row["label"]] += 1
    data_files = {TRAIN_NAME: train_bytes, **predict_files}
    manifest = {
        "bundle_format": BUNDLE_FORMAT,
        "text_template": TEXT_TEMPLATE_VERSION,
        "label_names": list(LABEL_NAMES),
        "files": {
            name: {"rows": data.count(b"\n"), "sha256": sha256_bytes(data)} for name, data in data_files.items()
        },
        "train_class_counts": {name: counts[index] for index, name in enumerate(LABEL_NAMES)},
        "train_groups": len({row["group"] for row in train_rows}),
        "skipped_unlabeled_pairs": skipped,
        "inputs": dict(sorted(input_hashes.items())),
        "code_version": code_version,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return {MANIFEST_NAME: manifest_bytes, **data_files}, manifest


def write_bundle(path: Path, files: dict[str, bytes]) -> str:
    """Write ``files`` as a reproducible ``.tar.gz`` (fixed times, owners, modes and order).

    Written to a temporary file next to ``path`` and renamed at the end, so a
    failure never leaves a half-written bundle. Refuses an existing ``path``.
    Returns the bundle's sha256.
    """
    path = Path(path)
    if path.exists():
        raise BundleError(f"输出文件已存在，拒绝覆盖：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    gz_buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buffer, mtime=0, compresslevel=9) as gz:
        gz.write(tar_buffer.getvalue())
    data = gz_buffer.getvalue()
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return sha256_bytes(data)


# ---------------------------------------------------------------- reading a bundle (used on the Mac)


def read_bundle(path: Path) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], str]:
    """Read and check a bundle. Returns ``(manifest, {file name: rows}, manifest sha256)``.

    Checks, in this order: the archive opens; ``manifest.json`` is there; its
    format version is the one this code writes; every listed file is there with
    the listed sha256 and row count; the rows carry exactly the expected keys
    (train rows a label in range, predict rows no label). Files are read into
    memory by name, never extracted to disk.
    """
    path = Path(path)
    if not path.is_file():
        raise BundleError(f"找不到训练包：{path}")
    try:
        with tarfile.open(path, mode="r:gz") as tar:
            members = {member.name: member for member in tar.getmembers() if member.isfile()}

            def read(name: str) -> bytes:
                handle = tar.extractfile(members[name])
                assert handle is not None
                return handle.read()

            if MANIFEST_NAME not in members:
                raise BundleError(f"{path} 里没有 {MANIFEST_NAME}，不是本项目的训练包")
            manifest_bytes = read(MANIFEST_NAME)
            manifest = json.loads(manifest_bytes)
            found = manifest.get("bundle_format")
            if found != BUNDLE_FORMAT:
                raise BundleError(
                    f"训练包的格式版本是 {found}，这份脚本只认 {BUNDLE_FORMAT}。"
                    "请让打包的人和你用同一个提交的代码（在仓库里 git pull 到同一个提交，或用这份代码重新打包）。"
                )
            if list(manifest.get("label_names", [])) != list(LABEL_NAMES):
                raise BundleError(f"训练包的类别是 {manifest.get('label_names')}，脚本要求 {list(LABEL_NAMES)}")
            files: dict[str, list[dict[str, Any]]] = {}
            for name, meta in manifest["files"].items():
                if name not in members:
                    raise BundleError(f"训练包缺文件 {name}（清单里有）；包可能没拷完整，请重新拷一次")
                data = read(name)
                if sha256_bytes(data) != meta["sha256"]:
                    raise BundleError(f"训练包里 {name} 的 sha256 和清单对不上；包可能拷坏了，请重新拷一次")
                # split("\n"), not splitlines(): note text may hold U+2028 or a form feed,
                # which json.dumps leaves unescaped and splitlines() would split on.
                rows = [json.loads(line) for line in data.decode("utf-8").split("\n") if line.strip()]
                if len(rows) != meta["rows"]:
                    raise BundleError(f"训练包里 {name} 有 {len(rows)} 行，清单写的是 {meta['rows']}")
                files[name] = rows
    except (tarfile.TarError, EOFError, OSError, gzip.BadGzipFile) as exc:
        raise BundleError(f"打不开训练包 {path}（{type(exc).__name__}）；包可能没拷完整，请重新拷一次") from None
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError, UnicodeDecodeError) as exc:
        raise BundleError(f"训练包 {path} 的内容格式不对（{type(exc).__name__}）") from None

    if TRAIN_NAME not in files:
        raise BundleError(f"训练包里没有 {TRAIN_NAME}")
    for name, rows in files.items():
        expected = TRAIN_KEYS if name == TRAIN_NAME else PREDICT_KEYS
        for index, row in enumerate(rows, start=1):
            if tuple(row) != expected:
                raise BundleError(f"训练包里 {name} 第 {index} 行的字段是 {sorted(row)}，应为 {list(expected)}")
            if name == TRAIN_NAME and row["label"] not in range(len(LABEL_NAMES)):
                raise BundleError(f"训练包里 {name} 第 {index} 行的 label 不是 0/1/2")
    return manifest, files, sha256_bytes(manifest_bytes)


def predict_sets_of(files: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """``{NAME: rows}`` for every ``predict-<NAME>.jsonl`` in a read bundle."""
    return {
        name[len("predict-"):-len(".jsonl")]: rows
        for name, rows in sorted(files.items())
        if name.startswith("predict-") and name.endswith(".jsonl")
    }


# ---------------------------------------------------------------- CLI


def code_version() -> dict[str, Any]:
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from app.relations.manifest import git_state

    commit, dirty, diff_sha256 = git_state(ROOT_DIR)
    return {"git_commit": commit, "git_dirty": dirty, "git_diff_sha256": diff_sha256}


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把老师的结论和要预测的章节对打成训练包（在开发机上跑）。",
    )
    parser.add_argument("--pairs", type=Path, required=True, help="老师判过的章节对文件（CandidatePair 的 jsonl）")
    parser.add_argument("--teacher-labels", type=Path, required=True, help="teacher_labels.jsonl")
    parser.add_argument(
        "--predict", action="append", default=[], metavar="NAME=PATH",
        help="要预测的章节对文件，可以给多个；NAME 用在输出文件名里（不能叫 val）",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"训练包路径（默认 {DEFAULT_OUT}）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        predict_args = [parse_predict_arg(raw) for raw in args.predict]
        names = [name for name, _ in predict_args]
        duplicated = sorted({name for name in names if names.count(name) > 1})
        if duplicated:
            raise BundleError(f"--predict 的名字重复：{', '.join(duplicated)}")
        for path in [args.pairs, args.teacher_labels, *(path for _, path in predict_args)]:
            if not path.is_file():
                raise BundleError(f"找不到输入文件：{path}")
        if args.out.exists():
            raise BundleError(f"输出文件已存在，拒绝覆盖：{args.out}")
        train_pairs = read_pairs(args.pairs)
        teacher = read_teacher_labels(args.teacher_labels)
        predict_sets = {name: read_pairs(path) for name, path in predict_args}
        input_hashes = {"pairs": sha256_file(args.pairs), "teacher_labels": sha256_file(args.teacher_labels)}
        input_hashes.update({f"predict:{name}": sha256_file(path) for name, path in predict_args})
        files, manifest = build_bundle(
            train_pairs, teacher, predict_sets, input_hashes=input_hashes, code_version=code_version()
        )
        bundle_sha256 = write_bundle(args.out, files)
    except BundleError as exc:
        print(f"打包失败：{exc}", file=sys.stderr)
        return 1
    counts = manifest["train_class_counts"]
    print(f"训练包：{args.out}")
    print(f"  sha256 {bundle_sha256}")
    print(f"  格式版本 {manifest['bundle_format']}，文本模板 {manifest['text_template']}")
    print(
        f"  训练 {manifest['files'][TRAIN_NAME]['rows']} 对（none {counts['none']} / link {counts['link']} / "
        f"handover {counts['handover']}），新笔记 {manifest['train_groups']} 篇；"
        f"没有老师结论、没进训练的 {manifest['skipped_unlabeled_pairs']} 对"
    )
    for name, meta in manifest["files"].items():
        if name != TRAIN_NAME:
            print(f"  {name}：{meta['rows']} 对")
    if manifest["code_version"].get("git_dirty"):
        print("  注意：打包时工作区不干净（清单里记下了），正式的训练包要在干净的工作区上打。")
    print("训练包里有真实笔记的正文：只放在 data/private/ 下，自己拷到 Mac，不要经过 GitHub。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
