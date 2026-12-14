"""E4b2 假的模型服务：本机起一个 OpenAI 兼容的对话接口和向量接口，回复只由请求内容决定，收到的每个请求都记下来。

    # 单独起一个（前台运行，Ctrl-C 停）：打印端口，然后一直服务
    backend/.venv/bin/python eval/writeback/fake_model_server.py --log <请求记录文件> [--port 0] [--delay-ms 0] \
        [--truncate-select-with-thinking]

`eval/writeback/crash_inject.py` 在自己的进程里用 `FakeModelServer`（一个线程），被它起的分析子进程通过
`KS_RELATION_BASE_URL` / `KS_RELATION_EMBED_BASE_URL`（都是 `FakeModelServer.base_url`）连过来。只用标准库。

接口（路径以这两个结尾就认，所以 base_url 写 `http://127.0.0.1:<端口>/v1`）：

- `POST …/chat/completions`：从系统消息的第一行认出是哪一种请求，按用户消息（查证还看已经走了几步）生成一条合格的回复。
  - 初判（`# 知识库新章节关系判断`，b_v2 / b_v3 / bplus_* 都是这个开头）：每个候选章节一条判断。关系按新章节和候选章节
    正文的相似度（`similarity`：去掉标题行、只留字母数字后，字符二元组集合的 Jaccard）定：不低于 `MERGE_MIN` 判合并、
    不低于 `LINK_MIN` 判互链、其余判不动；把握分别是 0.9 / 0.8 / 0.9（都不低于一半，所以只有合并会被送去查证）。证据是
    两节正文各自第一行非标题文字的前 16 个字（逐字取自材料）。
  - 查证（`# 核实一对章节的关系`）：第 1 步 `section_history`、第 2 步 `read_section`（都指向候选章节），第 3 步起
    `finish`，维持初判的关系，证据从两节正文里逐字截取。
  - 互链取舍（`# 互链取舍`，link_select_v1 / v2 都是这个开头）：每个候选按它和所在新章节的相似度，不低于 `KEEP_MIN`
    的留（缺东西的是新章节），其余不留。v2 多出来的键解析时不看，同一种回复两版都合格。
    开关 `truncate_select_with_thinking`（构造参数，默认关）开着时，带思考的取舍请求（请求体里没有
    `"thinking": {"type": "disabled"}`，即 link_select_v1）回一条写不完的空回复：`finish_reason` 是 `length`、正文是
    空串（`llm.chat` 认出 `truncated`、文字是 None），用量里的输出 token 等于请求的 `max_tokens`、全算作思考。关掉思考
    的（link_select_v2）照常回合格的结果。这样线上“带思考写不完、换成不带思考再问”（E3d，`link_select.select_links`）
    这条路每次都会走到。
  - 认不出的系统消息：回 400（`llm.chat` 不重试 4xx），请求照样记下。
- `POST …/embeddings`：每段文字一个 `EMBED_DIM` 维的单位向量：字符一元组、二元组各按哈希落到一维（带正负号）再归一化，
  所以内容重合多的文字余弦相似度高，同样的文字永远是同一个向量。

确定性：回复只由请求体决定（不看时间、端口、次数），同样的请求体永远得到逐字节相同的回复。`usage` 的数也只由
请求和回复的长度算。

请求记录（`log_path`，JSON Lines，一行一个事件，先到先写，写完就 flush）：

    {"seq": 序号, "event": "received", "endpoint": "chat"|"embeddings"|"other", "kind": 请求的种类,
     "sha256": 请求体字节的 sha256, "key": sha256(请求地址 + "\\n" + 请求体字节), "t": 收到的时刻（time.time()）,
     "subject": 初判请求里新章节正文的 sha256 前 16 位}                      # subject 只有初判请求有
    {"seq": 序号, "event": "replied", "status": HTTP 状态码, "t": 回复写完的时刻}
    {"seq": 序号, "event": "reply_failed", "error": 异常类名, "t": …}      # 写回复时连接已经断了

`kind` 是 `judge` / `verify` / `link_select` / `unknown`（对话）、`embedding`（向量）、`other`（别的路径）。
`key` 的写法照 E4a 判断缓存的键（`judge_cache.request_key`；请求地址是 `http://<Host 头><路径>`，和客户端拼出来的地址
相同），所以它带着端口：不同的假服务实例之间只能比 `sha256`。“replied” 只说明服务这边把回复写完了，不说明客户端读到了
（客户端进程被杀时内核可能已经收下了这些字节）。每个 received 之后一定跟着一行 replied 或 reply_failed；它写在回复
发出去之后，所以客户端拿到回复时这一行可能还没写：要读完整的记录，先等 `wait_idle()`。`delay_ms` 只对对话请求生效：
记下 received 之后睡这么久再回复，用来让几个请求同时在途。`on_received`（属性，可以随时换）是每记下一个 received
就调一次的函数（在记录的锁里、回复之前调，参数是那一行事件），`crash_inject` 用它在第 k 个请求到达时杀掉客户端进程。
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any

HOST = "127.0.0.1"
EMBED_DIM = 256
# 初判的门槛（编造的小库按这几个数设计：大段重合的一对远高于 MERGE_MIN，半数句子相同的互链在 0.4 以上，
# 只共用几句的互链在 0.2 左右，不相干的在 0.1 以下）。
MERGE_MIN = 0.65
LINK_MIN = 0.12
# 互链取舍：相似度不低于它的留。
KEEP_MIN = 0.35
QUOTE_CHARS = 16
JUDGE_CONFIDENCE = {"merge": 0.9, "link": 0.8, "none": 0.9}
RELATION_NAMES = {"merge": "合并", "link": "互链", "none": "不动"}
VERIFY_CONFIDENCE = 0.85

KIND_JUDGE = "judge"
KIND_VERIFY = "verify"
KIND_LINK_SELECT = "link_select"
KIND_EMBEDDING = "embedding"
KIND_UNKNOWN = "unknown"
KIND_OTHER = "other"
# 系统消息的第一行 → 请求的种类。
SYSTEM_HEADINGS = {
    "# 知识库新章节关系判断": KIND_JUDGE,
    "# 核实一对章节的关系": KIND_VERIFY,
    "# 互链取舍": KIND_LINK_SELECT,
}

ENDPOINT_CHAT = "chat"
ENDPOINT_EMBEDDINGS = "embeddings"
ENDPOINT_OTHER = "other"

EVENT_RECEIVED = "received"
EVENT_REPLIED = "replied"
EVENT_REPLY_FAILED = "reply_failed"
# 每个 received 之后跟着的两种收尾事件之一。
TERMINAL_EVENTS = (EVENT_REPLIED, EVENT_REPLY_FAILED)
# 写不完的取舍回复里没有 `max_tokens` 时，输出 token 记这么多。
TRUNCATED_OUTPUT_TOKENS = 8000
SUBJECT_CHARS = 16


# ---------------------------------------------------------------- 相似度、引文


def _grams(text: str) -> set[str]:
    """去掉标题行（`#` 开头）、只留字母数字（汉字算）之后的字符二元组集合。"""
    kept = "".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    chars = [char for char in kept if char.isalnum()]
    return {left + right for left, right in zip(chars, chars[1:])}


def similarity(a: str, b: str) -> float:
    """两段正文的字符二元组集合的 Jaccard，0 到 1。"""
    left, right = _grams(a), _grams(b)
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def quote_of(text: str, width: int = QUOTE_CHARS) -> str:
    """`text` 里第一行非标题文字的前 `width` 个字（逐字取自 `text`）；没有这样的行时取开头。"""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped[:width]
    return text.strip()[:width]


def judge_relation(sim: float) -> str:
    if sim >= MERGE_MIN:
        return "merge"
    if sim >= LINK_MIN:
        return "link"
    return "none"


# ---------------------------------------------------------------- 认请求、拆消息


def endpoint_of(path: str) -> str:
    clean = path.split("?", 1)[0].rstrip("/")
    if clean.endswith("/chat/completions"):
        return ENDPOINT_CHAT
    if clean.endswith("/embeddings"):
        return ENDPOINT_EMBEDDINGS
    return ENDPOINT_OTHER


def chat_kind(payload: Any) -> str:
    """对话请求的种类：看第一条消息（系统消息）的第一行。"""
    try:
        first = payload["messages"][0]
        content = first["content"] if first.get("role") == "system" else ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return KIND_UNKNOWN
    if not isinstance(content, str):
        return KIND_UNKNOWN
    return SYSTEM_HEADINGS.get(content.split("\n", 1)[0].strip(), KIND_UNKNOWN)


def request_kind(endpoint: str, payload: Any) -> str:
    if endpoint == ENDPOINT_CHAT:
        return chat_kind(payload)
    if endpoint == ENDPOINT_EMBEDDINGS:
        return KIND_EMBEDDING
    return KIND_OTHER


def request_key(url: str, body: bytes) -> str:
    """判断缓存的键（E4a 卡第 1 节）：`sha256(请求地址 + "\\n" + 请求体的字节)`。"""
    return hashlib.sha256(url.encode("utf-8") + b"\n" + body).hexdigest()


def thinking_disabled(payload: Any) -> bool:
    """请求体里是不是关掉了思考（`"thinking": {"type": "disabled"}`，`llm.THINKING_DISABLED`）。"""
    thinking = payload.get("thinking") if isinstance(payload, dict) else None
    return isinstance(thinking, dict) and thinking.get("type") == "disabled"


def request_subject(kind: str, payload: Any) -> str | None:
    """初判请求里新章节正文的 sha256 前 `SUBJECT_CHARS` 位（记进请求记录，用来认“重发的是哪一节的初判”）；
    别的请求为 None。"""
    if kind != KIND_JUDGE or not isinstance(payload, dict):
        return None
    new_text, _candidates = parse_judge_message(_user_message(payload))
    return hashlib.sha256(new_text.encode("utf-8")).hexdigest()[:SUBJECT_CHARS]


_NEW_BODY_RE = re.compile(r"^- 新章节正文[^\n]*：\n", re.MULTILINE)
_CANDIDATE_BODY_RE = re.compile(r"^- 候选章节正文[^\n]*：\n", re.MULTILINE)
_HEADING_LINE_RE = re.compile(r"^- 章节位置：(.*)$", re.MULTILINE)
_INITIAL_RELATION_RE = re.compile(r"^- 关系：(\w+)$", re.MULTILINE)
_CANDIDATE_PATH_RE = re.compile(r"候选笔记的路径是 (.+?)。你最多可以走")
_SELECT_MARK_RE = re.compile(r"^(# 新章节|## 候选) (\d+)\n", re.MULTILINE)
_SELECT_BODY_RE = re.compile(r"^- 正文[^\n]*：\n", re.MULTILINE)
_JUDGE_CANDIDATES_HEAD = "\n\n# 候选章节（共 "
_JUDGE_CANDIDATE_SPLIT = "\n\n## 候选章节 "
_JUDGE_TAIL = "\n\n请对以上 "
_VERIFY_CANDIDATE_HEAD = "\n\n# 候选章节（共 1 个）\n\n"
_VERIFY_INITIAL_HEAD = "\n\n# 初判\n"
_NO_HEADING = "（无标题路径）"


def _after(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return text[match.end() :] if match else ""


def _user_message(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    content = messages[1].get("content") if len(messages) > 1 and isinstance(messages[1], dict) else ""
    return content if isinstance(content, str) else ""


def parse_judge_message(user: str) -> tuple[str, list[tuple[int, str]]]:
    """初判的用户消息（`single_call.build_user_message_v2`）→（新章节正文, [(候选编号, 候选章节正文)]）。"""
    head, _sep, rest = user.partition(_JUDGE_CANDIDATES_HEAD)
    new_text = _after(_NEW_BODY_RE, head)
    rest = rest.rsplit(_JUDGE_TAIL, 1)[0]
    candidates: list[tuple[int, str]] = []
    for block in rest.split(_JUDGE_CANDIDATE_SPLIT)[1:]:
        number_text = block.split("\n", 1)[0].strip()
        if number_text.isdigit():
            candidates.append((int(number_text), _after(_CANDIDATE_BODY_RE, block)))
    return new_text, candidates


def parse_verify_task(task: str) -> dict[str, str]:
    """查证的任务消息（`verify.c_task_message`）→ 新章节正文、候选章节正文、候选的路径和标题路径、初判的关系。"""
    head, _sep, rest = task.partition(_VERIFY_CANDIDATE_HEAD)
    candidate_block, _sep, tail = rest.partition(_VERIFY_INITIAL_HEAD)
    heading_match = _HEADING_LINE_RE.search(candidate_block)
    heading = heading_match.group(1) if heading_match else ""
    initial = _INITIAL_RELATION_RE.search(tail)
    path = _CANDIDATE_PATH_RE.search(tail)
    return {
        "new_text": _after(_NEW_BODY_RE, head),
        "candidate_text": _after(_CANDIDATE_BODY_RE, candidate_block),
        "candidate_heading": "" if heading == _NO_HEADING else heading,
        "candidate_path": path.group(1) if path else "",
        "initial": initial.group(1) if initial else "none",
    }


def parse_select_message(user: str) -> list[tuple[int, str, str]]:
    """互链取舍的用户消息（`link_select.build_user_message`）→ [(候选编号, 所在新章节的正文, 候选的正文)]。"""
    body = user.rsplit(_JUDGE_TAIL, 1)[0]
    marks = list(_SELECT_MARK_RE.finditer(body))
    result: list[tuple[int, str, str]] = []
    new_text = ""
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        text = _after(_SELECT_BODY_RE, body[mark.end() : end]).rstrip("\n")
        if mark.group(1) == "# 新章节":
            new_text = text
        else:
            result.append((int(mark.group(2)), new_text, text))
    return result


# ---------------------------------------------------------------- 回复


def judge_content(payload: dict[str, Any]) -> str:
    new_text, candidates = parse_judge_message(_user_message(payload))
    judgments = []
    for number, candidate_text in candidates:
        sim = similarity(new_text, candidate_text)
        relation = judge_relation(sim)
        judgments.append(
            {
                "candidate": number,
                "relation": relation,
                "confidence": JUDGE_CONFIDENCE[relation],
                "evidence": [
                    {"source": "new", "quote": quote_of(new_text)},
                    {"source": "candidate", "quote": quote_of(candidate_text)},
                ],
                "reason": f"两节正文的字符二元组重合度 {sim:.2f}，按假模型的固定门槛判为{RELATION_NAMES[relation]}",
                "rules": [],
            }
        )
    return json.dumps({"judgments": judgments}, ensure_ascii=False)


def verify_content(payload: dict[str, Any]) -> str:
    messages = payload.get("messages") or []
    steps_done = sum(1 for message in messages if isinstance(message, dict) and message.get("role") == "assistant")
    task = parse_verify_task(_user_message(payload))
    target = {"path": task["candidate_path"], "heading_path": task["candidate_heading"]}
    if steps_done == 0:
        reply = {"thought": "先看候选章节的修改历史", "action": "section_history", "args": target}
    elif steps_done == 1:
        reply = {"thought": "再读一遍候选章节的正文", "action": "read_section", "args": target}
    else:
        reply = {
            "thought": "修改历史和正文都不反对初判",
            "action": "finish",
            "args": {
                "relation": task["initial"],
                "confidence": VERIFY_CONFIDENCE,
                "changed": False,
                "evidence": [
                    {"source": task["candidate_path"], "quote": quote_of(task["candidate_text"])},
                    {"source": "新章节", "quote": quote_of(task["new_text"])},
                ],
                "reason": "修改历史里更早的版本不比当前这一版更像新章节，正文也支持初判，维持",
            },
        }
    return json.dumps(reply, ensure_ascii=False)


def select_content(payload: dict[str, Any]) -> str:
    decisions = []
    for number, new_text, old_text in parse_select_message(_user_message(payload)):
        if similarity(new_text, old_text) >= KEEP_MIN:
            decisions.append(
                {"candidate": number, "keep": True, "from": "new", "gain": "新笔记这一节只提了安排，点过去能看到旧笔记里写的来由和具体做法"}
            )
        else:
            decisions.append({"candidate": number, "keep": False})
    return json.dumps({"decisions": decisions}, ensure_ascii=False)


_CONTENT_BUILDERS = {KIND_JUDGE: judge_content, KIND_VERIFY: verify_content, KIND_LINK_SELECT: select_content}


def _completion(payload: dict[str, Any], body: bytes, *, content: str, finish_reason: str,
                completion_tokens: int, reasoning_tokens: int | None = None) -> dict[str, Any]:
    prompt_tokens = len(body) // 3 + 1
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": prompt_tokens,
    }
    if reasoning_tokens is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return {
        "id": "fakecmpl-" + hashlib.sha256(body).hexdigest()[:16],
        "object": "chat.completion",
        "created": 0,
        "model": payload.get("model") if isinstance(payload.get("model"), str) else "fake-chat",
        "system_fingerprint": "fake-model-server-v1",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": usage,
    }


def chat_reply(payload: Any, body: bytes, *, truncate_select_with_thinking: bool = False) -> tuple[int, dict[str, Any]]:
    """对话请求 →（HTTP 状态码, 回复的 JSON）。`truncate_select_with_thinking` 见模块说明。"""
    kind = chat_kind(payload)
    builder = _CONTENT_BUILDERS.get(kind)
    if builder is None:
        return 400, {"error": {"message": "fake model server: unrecognised system prompt", "type": "invalid_request_error"}}
    if kind == KIND_LINK_SELECT and truncate_select_with_thinking and not thinking_disabled(payload):
        max_tokens = payload.get("max_tokens")
        spent = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else TRUNCATED_OUTPUT_TOKENS
        return 200, _completion(
            payload, body, content="", finish_reason="length", completion_tokens=spent, reasoning_tokens=spent
        )
    content = builder(payload)
    return 200, _completion(
        payload, body, content=content, finish_reason="stop", completion_tokens=len(content.encode("utf-8")) // 3 + 1
    )


def _bucket(gram: str) -> tuple[int, float]:
    digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % EMBED_DIM, (1.0 if (value >> 63) & 1 else -1.0)


def embed_vector(text: str) -> list[float]:
    """一段文字的确定的单位向量（见模块说明）。"""
    chars = [char for char in text if not char.isspace()]
    vector = [0.0] * EMBED_DIM
    for weight, grams in ((0.5, chars), (1.0, [a + b for a, b in zip(chars, chars[1:])])):
        for gram in grams:
            index, sign = _bucket(gram)
            vector[index] += sign * weight
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0.0:
        vector[int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16) % EMBED_DIM] = 1.0
        norm = 1.0
    return [round(value / norm, 6) for value in vector]


def embedding_reply(payload: Any) -> tuple[int, dict[str, Any]]:
    texts = payload.get("input") if isinstance(payload, dict) else None
    if isinstance(texts, str):
        texts = [texts]
    if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
        return 400, {"error": {"message": "fake model server: input must be a list of strings", "type": "invalid_request_error"}}
    tokens = sum(len(text) for text in texts) // 2 + 1
    return 200, {
        "object": "list",
        "data": [{"object": "embedding", "index": index, "embedding": embed_vector(text)} for index, text in enumerate(texts)],
        "model": payload.get("model") if isinstance(payload.get("model"), str) else "fake-embed",
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


def build_reply(
    endpoint: str, payload: Any, body: bytes, *, truncate_select_with_thinking: bool = False
) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        return 400, {"error": {"message": "fake model server: body is not a JSON object", "type": "invalid_request_error"}}
    if endpoint == ENDPOINT_CHAT:
        return chat_reply(payload, body, truncate_select_with_thinking=truncate_select_with_thinking)
    if endpoint == ENDPOINT_EMBEDDINGS:
        return embedding_reply(payload)
    return 404, {"error": {"message": "fake model server: unknown path", "type": "not_found"}}


# ---------------------------------------------------------------- 服务


class _Handler(BaseHTTPRequestHandler):
    server: "_HTTPServer"

    def do_POST(self) -> None:  # noqa: N802 - http.server 的命名
        fake = self.server.fake
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        endpoint = endpoint_of(self.path)
        try:
            payload: Any = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = None
        url = f"http://{self.headers.get('Host') or fake.host_port}{self.path}"
        kind = request_kind(endpoint, payload)
        try:
            subject = request_subject(kind, payload)
        except Exception:  # noqa: BLE001 - 只是记录里的一个辅助字段
            subject = None
        seq = fake.log_received(endpoint=endpoint, kind=kind, body=body, url=url, subject=subject)
        # 从这里起，不管怎样都要记一行收尾事件（`wait_idle` 靠它）。
        terminal: tuple[str, dict[str, Any]] = (EVENT_REPLY_FAILED, {"error": "unfinished"})
        try:
            if endpoint == ENDPOINT_CHAT and fake.delay_ms > 0:
                time.sleep(fake.delay_ms / 1000)
            try:
                status, reply = build_reply(
                    endpoint, payload, body, truncate_select_with_thinking=fake.truncate_select_with_thinking
                )
            except Exception as exc:  # noqa: BLE001 - 假服务自己的错：回 500，不让线程死掉
                message = f"fake model server error: {type(exc).__name__}"
                status, reply = 500, {"error": {"message": message, "type": "server_error"}}
            data = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
            except OSError as exc:
                terminal = (EVENT_REPLY_FAILED, {"error": type(exc).__name__})
            else:
                terminal = (EVENT_REPLIED, {"status": status})
        finally:
            fake.log_event(seq, terminal[0], **terminal[1])

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 不往 stderr 打访问日志
        return


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    fake: "FakeModelServer"


class FakeModelServer:
    """线程版的假模型服务。`start()` 之后 `port` / `base_url` 可用；`stop()` 等手上的请求回完（`wait_idle`），
    再关掉服务和请求记录。也可以当 `with` 用。`port=0` 是让系统挑一个空闲端口。`truncate_select_with_thinking`、
    `on_received` 见模块说明。"""

    def __init__(
        self,
        log_path: Path | str,
        *,
        port: int = 0,
        delay_ms: int = 0,
        truncate_select_with_thinking: bool = False,
        on_received: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if delay_ms < 0:
            raise ValueError("delay_ms 不能是负数")
        self.log_path = Path(log_path)
        self.delay_ms = delay_ms
        self.truncate_select_with_thinking = truncate_select_with_thinking
        self.on_received = on_received
        self._requested_port = port
        self._httpd: _HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._seq = 0
        self._in_flight = 0
        self._log_handle: Any = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("fake model server is not running")
        return self._httpd.server_address[1]

    @property
    def host_port(self) -> str:
        return f"{HOST}:{self.port}"

    @property
    def base_url(self) -> str:
        return f"http://{self.host_port}/v1"

    def start(self) -> "FakeModelServer":
        if self._httpd is not None:
            raise RuntimeError("fake model server is already running")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_handle = self.log_path.open("a", encoding="utf-8")
        httpd = _HTTPServer((HOST, self._requested_port), _Handler)
        httpd.fake = self
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="fake-model-server", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        httpd, thread = self._httpd, self._thread
        if httpd is not None:
            # 手上的请求先回完、记下收尾事件（客户端可能早就走了：写回复失败也很快）。
            self.wait_idle(timeout=self.delay_ms / 1000 + 5.0)
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=10)
        self._httpd = self._thread = None
        with self._lock:
            if self._log_handle is not None:
                self._log_handle.close()
                self._log_handle = None

    def __enter__(self) -> "FakeModelServer":
        return self.start()

    def __exit__(self, *_exc_info: object) -> None:
        self.stop()

    # -- 请求记录

    def _write(self, record: dict[str, Any]) -> None:
        # 调用方已经拿着锁。
        if self._log_handle is not None:
            self._log_handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._log_handle.flush()

    def log_received(self, *, endpoint: str, kind: str, body: bytes, url: str, subject: str | None = None) -> int:
        with self._lock:
            self._seq += 1
            self._in_flight += 1
            seq = self._seq
            record = {
                "seq": seq,
                "event": EVENT_RECEIVED,
                "endpoint": endpoint,
                "kind": kind,
                "sha256": hashlib.sha256(body).hexdigest(),
                "key": request_key(url, body),
                "t": round(time.time(), 6),
            }
            if subject is not None:
                record["subject"] = subject
            self._write(record)
            callback = self.on_received
            if callback is not None:
                try:
                    callback(dict(record))
                except Exception:  # noqa: BLE001 - 调用方的回调出错不影响服务
                    pass
        return seq

    def log_event(self, seq: int, event: str, **fields: Any) -> None:
        with self._lock:
            self._write({"seq": seq, "event": event, **fields, "t": round(time.time(), 6)})
            if event in TERMINAL_EVENTS:
                self._in_flight -= 1
                self._idle.notify_all()

    @property
    def last_seq(self) -> int:
        """到现在为止记下的最后一个请求的序号（还没有请求时是 0）。"""
        with self._lock:
            return self._seq

    def wait_idle(self, timeout: float = 10.0, *, settle: float = 0.0) -> bool:
        """等到收到的每个请求都记下了收尾事件（replied / reply_failed）。`settle` 大于 0 时，空下来之后再等这么久、
        期间没有新请求进来才算（客户端进程刚被杀时，内核里可能还有它发出、服务还没读的请求）。到点了还没空下来
        返回 False。"""
        deadline = time.monotonic() + timeout
        with self._idle:
            while True:
                if not self._idle.wait_for(lambda: self._in_flight == 0, timeout=max(0.0, deadline - time.monotonic())):
                    return False
                if settle <= 0:
                    return True
                seen = self._seq
                self._idle.wait(timeout=min(settle, max(0.0, deadline - time.monotonic())))
                if self._seq == seen and self._in_flight == 0:
                    return True
                if time.monotonic() >= deadline:
                    return False


# ---------------------------------------------------------------- 读请求记录


def read_log(path: Path | str) -> list[dict[str, Any]]:
    """请求记录的全部事件（按写入的先后）。文件不在时是空的；读不了的行（比如写到一半）跳过。"""
    path = Path(path)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def received(events: list[dict[str, Any]], *, endpoint: str | None = None) -> list[dict[str, Any]]:
    """收到的请求（`received` 事件），按序号排；给了 `endpoint` 时只要这个接口的。"""
    rows = [event for event in events if event.get("event") == EVENT_RECEIVED]
    if endpoint is not None:
        rows = [event for event in rows if event.get("endpoint") == endpoint]
    return sorted(rows, key=lambda event: event["seq"])


# ---------------------------------------------------------------- 命令行


def _interrupt(*_args: object) -> None:
    """SIGTERM 当成 Ctrl-C：走同一条收尾的路。"""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fake_model_server.py",
        description="E4b2 假的模型服务（OpenAI 兼容的对话和向量接口），回复只由请求内容决定，每个请求记进 --log。",
    )
    parser.add_argument("--log", type=Path, required=True, help="请求记录文件（JSON Lines，往后追加）。")
    parser.add_argument("--port", type=int, default=0, help="监听 127.0.0.1 的哪个端口（默认 0：系统挑一个空闲的）。")
    parser.add_argument("--delay-ms", type=int, default=0, help="每个对话请求回复前睡多少毫秒（默认 0）。")
    parser.add_argument(
        "--truncate-select-with-thinking",
        action="store_true",
        help="带思考的互链取舍请求（link_select_v1）回一条写不完的空回复（finish_reason 为 length）。",
    )
    args = parser.parse_args(argv)
    server = FakeModelServer(
        args.log,
        port=args.port,
        delay_ms=args.delay_ms,
        truncate_select_with_thinking=args.truncate_select_with_thinking,
    ).start()
    signal.signal(signal.SIGTERM, _interrupt)
    print(f"port {server.port}", flush=True)
    print(f"base_url {server.base_url}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
