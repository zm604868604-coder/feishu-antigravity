#!/usr/bin/env python3
"""Fake `agy` CLI implementing headless stream-json and models commands for testing."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def handle_turn(
    prompt: str,
    conv_id: str,
    step_counter: list[int],
    memory: list[str],
    model: str | None,
    effort: str | None,
    skip_perms: bool,
) -> None:
    print(f"[fake_agy stderr] processing prompt={prompt!r}", file=sys.stderr, flush=True)

    step_counter[0] += 1
    emit(
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": step_counter[0],
                "state": "DONE",
                "step_type": "user_input",
            },
        }
    )

    if "slow_turn" in prompt:
        step_counter[0] += 1
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": step_counter[0],
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                },
            }
        )
        time.sleep(10.0)

    if "trigger_error" in prompt:
        emit(
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "ERROR",
                    "response": "",
                    "error": "simulated failure from fake_agy",
                    "duration_seconds": 0.1,
                    "num_turns": len(memory) + 1,
                    "usage": {"total_tokens": 10},
                },
            }
        )
        return

    step_counter[0] += 1
    emit(
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": step_counter[0],
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "view_file",
                "tool_info": {"name": "view_file", "parameters": {}, "output": "ok"},
            },
        }
    )

    if prompt.startswith("remember:"):
        val = prompt.split(":", 1)[1].strip()
        memory.append(val)
        reply = f"remembered:{val}"
    elif prompt == "recall":
        reply = f"memory:{'|'.join(memory)} cwd:{os.getcwd()} model:{model} effort:{effort} skip:{skip_perms}"
    elif prompt == "long_output":
        reply = "中文长输出测试Line\n" * 1500
    else:
        memory.append(prompt)
        reply = f"echo:{prompt} (turns={len(memory)}, cwd={os.getcwd()}, model={model}, effort={effort})"

    mid = max(1, len(reply) // 2)
    for part in (reply[:mid], reply[mid:]):
        if not part:
            continue
        step_counter[0] += 1
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": step_counter[0],
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": part,
                },
            }
        )
        time.sleep(0.02)

    emit(
        {
            "event": "result",
            "result": {
                "conversation_id": conv_id,
                "status": "SUCCESS",
                "response": reply,
                "duration_seconds": 0.15,
                "num_turns": len(memory),
                "usage": {"total_tokens": 123},
            },
        }
    )


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "models":
        print(
            "gemini-pro-orchestrator-neon   Orchestrator (Neon)\n"
            "gemini-4-neon-high             Gemini 4 Neon (High)\n"
            "gemini-4-carbon-high           Gemini 4 Carbon (High)\n"
            "gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)"
        )
        return 0

    parser = argparse.ArgumentParser()
    parser.add_argument("-p", "--prompt", default=None)
    parser.add_argument("--input-format", default="text")
    parser.add_argument("--output-format", default="text")
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--conversation", default=None)
    parser.add_argument("--dangerously-skip-permissions", action="store_true")
    args = parser.parse_args()

    conv_id = args.conversation or f"conv-{uuid.uuid4().hex[:12]}"
    memory: list[str] = []
    step_counter = [0]

    if args.input_format == "stream-json":
        emit(
            {
                "event": "init",
                "conversation_id": conv_id,
                "init": {"cwd": os.getcwd(), "permission_mode": "always-proceed" if args.dangerously_skip_permissions else "request-review"},
            }
        )
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("event") != "user":
                continue
            content = (msg.get("message") or {}).get("content", "")
            if isinstance(content, list):
                content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
            handle_turn(
                str(content),
                conv_id,
                step_counter,
                memory,
                args.model,
                args.effort,
                args.dangerously_skip_permissions,
            )
        return 0

    if args.prompt is not None:
        emit(
            {
                "event": "init",
                "conversation_id": conv_id,
                "init": {"cwd": os.getcwd()},
            }
        )
        handle_turn(
            args.prompt,
            conv_id,
            step_counter,
            memory,
            args.model,
            args.effort,
            args.dangerously_skip_permissions,
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
