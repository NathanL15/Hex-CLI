"""training/teacher.py: the model that stands in for the 4B while collecting.

`bedrock:<modelId>` calls the Bedrock Converse API (boto3, default credential
chain, us-east-1 unless AWS_REGION says otherwise). Converse wants the system
prompt apart and the turns strictly alternating, so system messages are
lifted out and consecutive same-role messages are joined.
"""
from __future__ import annotations

import os
import time
from typing import Any

from training.collect import TeacherFn

TEMPERATURE = 0.2
_THROTTLE_RETRIES = 6

# Tokens billed per model id this process, for the cost line a run prints.
USAGE: dict[str, dict[str, int]] = {}


def to_converse(messages: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    system: list[dict[str, str]] = []
    turns: list[dict[str, Any]] = []
    for m in messages:
        role, text = m.get("role", "user"), m.get("content", "")
        if role == "system":
            system.append({"text": text})
            continue
        role = "assistant" if role == "assistant" else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"][0]["text"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": [{"text": text}]})
    if turns and turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": [{"text": "(continue)"}]})
    return system, turns


def bedrock_teacher(model_id: str, client: Any = None) -> TeacherFn:
    if client is None:
        import boto3
        client = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))

    def ask(messages: list[dict[str, str]], max_tokens: int) -> str:
        system, turns = to_converse(messages)
        request: dict[str, Any] = {
            "modelId": model_id, "messages": turns,
            "inferenceConfig": {"maxTokens": min(max_tokens, 4096), "temperature": TEMPERATURE},
        }
        if system:
            request["system"] = system
        for attempt in range(_THROTTLE_RETRIES):
            try:
                reply = client.converse(**request)
                break
            except Exception as exc:  # noqa: BLE001
                if "Throttling" not in type(exc).__name__ and "Throttling" not in str(exc):
                    raise
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError(f"{model_id} kept throttling")
        used = USAGE.setdefault(model_id, {"input": 0, "output": 0, "calls": 0})
        used["input"] += int(reply.get("usage", {}).get("inputTokens", 0))
        used["output"] += int(reply.get("usage", {}).get("outputTokens", 0))
        used["calls"] += 1
        parts = reply["output"]["message"]["content"]
        return "".join(p.get("text", "") for p in parts)
    return ask


def make_teacher(spec: str) -> TeacherFn:
    kind, _, model = spec.partition(":")
    if kind == "bedrock" and model:
        return bedrock_teacher(model)
    raise SystemExit(f"unknown teacher {spec!r}; use bedrock:<modelId>")
