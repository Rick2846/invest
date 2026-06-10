"""エージェントループ — GPT-5.5 をトレーダーとして1サイクル実行する。

OpenAI Responses API の manual agentic loop（function calling + 組み込みweb_search）。
reasoning.effort: high。previous_response_id で会話を連結し、推論コンテキストを保持する。
入力プレフィックスのキャッシュはOpenAI側で自動適用（cached input は約1/10価格）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import openai

from agent.prompts import SYSTEM_PROMPT
from agent.tools import OPENAI_TOOLS, ToolContext, dispatch

# 料金（per 1M tokens）。モデルIDのプレフィックスで引く。未知のモデルは gpt-5.5 と同額として概算。
_PRICING = {
    "gpt-5.5":      {"input": 5.00, "cached": 0.50, "output": 30.00},
    "gpt-5.4-nano": {"input": 0.20, "cached": 0.02, "output": 1.25},
    "gpt-5.4-mini": {"input": 0.75, "cached": 0.075, "output": 4.50},
}

_MAX_ITERATIONS = 50  # API呼び出し回数の暴走防止上限


@dataclass
class CycleResult:
    summary: str = ""
    transcript: list = field(default_factory=list)
    token_usage: dict = field(default_factory=dict)
    api_cost: float = 0.0
    tool_calls: int = 0
    stop_reason: str = ""


def run_cycle(
    client: openai.OpenAI,
    model: str,
    context_text: str,
    ctx: ToolContext,
    max_tool_calls: int,
) -> CycleResult:
    """1サイクルを実行し、要約・全トランスクリプト・トークン使用量を返す。"""
    result = CycleResult()
    usage_totals = {"input": 0, "cached_input": 0, "output": 0}

    input_items: list[dict] = [{"role": "user", "content": context_text}]
    result.transcript.append({"role": "user", "content": context_text})
    prev_response_id: str | None = None
    response = None

    for _ in range(_MAX_ITERATIONS):
        try:
            response = client.responses.create(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=input_items,
                previous_response_id=prev_response_id,
                tools=OPENAI_TOOLS,
                reasoning={"effort": "high"},
                max_output_tokens=16000,
            )
        except openai.OpenAIError as exc:
            ctx.guards.record_api_failure("openai", str(exc))
            raise
        ctx.guards.record_api_success()

        prev_response_id = response.id
        _accumulate_usage(usage_totals, response.usage)
        result.transcript.append(
            {"role": "assistant", "output": [item.model_dump() for item in response.output]}
        )
        result.stop_reason = response.status or ""
        if response.status == "incomplete" and response.incomplete_details:
            result.stop_reason = f"incomplete:{response.incomplete_details.reason}"

        function_calls = [item for item in response.output if item.type == "function_call"]
        if not function_calls:
            break  # ツール要求なし → サイクル終了

        input_items = []
        for fc in function_calls:
            if result.tool_calls >= max_tool_calls:
                content = (
                    "ツール呼び出し回数の上限に達しました。これ以上ツールは使えません。"
                    "現状を踏まえて最終サマリーを書いて終了してください。"
                )
                is_error = True
            else:
                result.tool_calls += 1
                try:
                    args = json.loads(fc.arguments) if fc.arguments else {}
                except json.JSONDecodeError as exc:
                    args, content, is_error = None, f"引数のJSONが不正です: {exc}", True
                if args is not None:
                    content, is_error = dispatch(fc.name, args, ctx)
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": fc.call_id,
                    "output": content,
                }
            )
            result.transcript.append(
                {
                    "tool": fc.name,
                    "input": fc.arguments,
                    "result": content[:2000],
                    "is_error": is_error,
                }
            )

    result.summary = (getattr(response, "output_text", "") or "").strip()
    result.token_usage = usage_totals
    result.api_cost = _calc_cost(model, usage_totals)
    return result


def _accumulate_usage(totals: dict, usage) -> None:
    if usage is None:
        return
    totals["input"] += usage.input_tokens or 0
    totals["output"] += usage.output_tokens or 0
    details = getattr(usage, "input_tokens_details", None)
    if details is not None:
        totals["cached_input"] += getattr(details, "cached_tokens", 0) or 0


def _calc_cost(model: str, totals: dict) -> float:
    price = next(
        (p for prefix, p in _PRICING.items() if model.startswith(prefix)),
        _PRICING["gpt-5.5"],
    )
    uncached = max(totals["input"] - totals["cached_input"], 0)
    cost = (
        uncached / 1e6 * price["input"]
        + totals["cached_input"] / 1e6 * price["cached"]
        + totals["output"] / 1e6 * price["output"]
    )
    return round(cost, 4)


def transcript_to_json(transcript: list) -> str:
    return json.dumps(transcript, ensure_ascii=False, default=str)
