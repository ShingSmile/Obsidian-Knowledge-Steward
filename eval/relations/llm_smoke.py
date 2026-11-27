"""T03 smoke test: one short, real HTTP call through
``app.relations.llm.chat()``, to confirm the end-to-end wiring (env config
-> HTTP request -> usage parsing -> cost-ledger row) against the real
provider configured in ``backend/.env``.

This is a manual, network-touching script, not a unit test -- run it at
most once per need:

    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/relations/llm_smoke.py

It never prints the API key (only ``config.model``/status/latency/token
counts). ``json_mode`` is turned off for this one call: ChatModelConfig's
default ``json_mode=True`` adds ``response_format={"type":"json_object"}``,
which (OpenAI-compatible APIs generally enforce) requires the prompt to
mention "json" somewhere -- not worth doing for a one-line connectivity
ping, and the task card explicitly allows turning it off ("response_format
... (可关)").
"""
from __future__ import annotations

from dataclasses import replace
import sys
import time

from app.relations.ledger import Ledger
from app.relations.llm import chat, load_chat_config
from app.relations.manifest import new_run_id
from app.relations.paths import replay_dir


def main() -> int:
    config = load_chat_config()
    if not config.base_url or not config.model:
        print(
            "missing config: set KS_RELATION_BASE_URL and KS_RELATION_MODEL "
            "(or their KS_CLOUD_BASE_URL / KS_CLOUD_CHAT_MODEL fallbacks) "
            "before running this script, e.g. via "
            "`set -a; source backend/.env; set +a`.",
            file=sys.stderr,
        )
        return 1
    smoke_config = replace(config, json_mode=False)

    run_id = new_run_id("B")
    # Each run keeps its own ledger under runs/<run_id>/ so smoke calls never
    # mix into an official run's cost numbers.
    ledger_path = replay_dir() / "runs" / run_id / "ledger.jsonl"
    ledger = Ledger(ledger_path)

    wall_start = time.monotonic()
    result = chat(
        [{"role": "user", "content": "ping"}],
        config=smoke_config,
        ledger=ledger,
        run_id=run_id,
        system="B",
        new_note_key=None,
        prompt_version="t03-smoke",
    )
    wall_elapsed_s = time.monotonic() - wall_start

    print(f"run_id={run_id}")
    print(f"model={config.model}")
    print(f"status={result.usage.status} latency_ms={result.usage.latency_ms} wall_s={wall_elapsed_s:.2f}")
    print(
        "input_tokens="
        f"{result.usage.input_tokens} cached_input_tokens={result.usage.cached_input_tokens} "
        f"output_tokens={result.usage.output_tokens} flags={result.usage.flags}"
    )
    print(f"ledger={ledger_path}")
    if result.usage.status != "ok":
        print(f"error={result.usage.error}", file=sys.stderr)

    return 0 if result.usage.status == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
