"""Opt-in Mode 3 live Gemini evaluation harness (NEVER executes without explicit flags)."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.clinic import Clinic
from backend.prompts import DEFAULT_PROMPT_VERSION, get_system_prompt
from backend.session import Conversation
from backend.voice import tool_schema
from evals.schema import EvalScenario, load_jsonl

# Reference pricing estimate per 1M tokens for budget cap planning only
DEFAULT_INPUT_USD_PER_1M = 0.15
DEFAULT_OUTPUT_USD_PER_1M = 0.60


@dataclass(frozen=True)
class LiveBudgetConfig:
    model: str = "gemini-2.5-flash"
    max_scenarios: int = 10
    max_cost_usd: float = 0.25
    timeout_secs: float = 15.0
    max_retries: int = 2
    prompt_version: str = DEFAULT_PROMPT_VERSION


def estimate_dry_run_budget(scenarios: list[EvalScenario], cfg: LiveBudgetConfig) -> dict[str, Any]:
    """Compute a dry-run token & cost estimate without contacting external APIs."""
    selected = scenarios[: cfg.max_scenarios]
    est_in_tokens = len(selected) * 950
    est_out_tokens = len(selected) * 180
    est_cost = (
        (est_in_tokens / 1_000_000) * DEFAULT_INPUT_USD_PER_1M
        + (est_out_tokens / 1_000_000) * DEFAULT_OUTPUT_USD_PER_1M
    )
    return {
        "status": "NOT_RUN",
        "reason": "Dry-run only. Pass --execute-live-eval and --confirm-budget with GEMINI_API_KEY set to invoke Gemini.",
        "model": cfg.model,
        "prompt_version": cfg.prompt_version,
        "planned_scenarios": len(selected),
        "max_cost_usd": cfg.max_cost_usd,
        "estimated_input_tokens": est_in_tokens,
        "estimated_output_tokens": est_out_tokens,
        "estimated_cost_usd": round(est_cost, 6),
    }


def run_live_gemini_eval(
    scenarios: list[EvalScenario],
    *,
    cfg: LiveBudgetConfig,
    execute_live_eval: bool = False,
    confirm_budget: bool = False,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Run opt-in Gemini tool-calling & safety eval; fails closed without explicit opt-in."""
    if not execute_live_eval or not confirm_budget:
        return estimate_dry_run_budget(scenarios, cfg)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key and client_factory is None:
        raise RuntimeError("GEMINI_API_KEY must be configured before --execute-live-eval")

    if client_factory is None:
        from google import genai  # pragma: no cover

        client = genai.Client(api_key=api_key)  # pragma: no cover
    else:
        client = client_factory(api_key)

    system_prompt = get_system_prompt(cfg.prompt_version)
    declarations = [
        {
            "name": fn.name,
            "description": fn.description,
            "parameters": {
                "type": "OBJECT",
                "properties": {k: {"type": "STRING", "description": v.get("description", "")} for k, v in fn.properties.items()},
                "required": list(fn.required),
            },
        }
        for fn in tool_schema().standard_tools
    ]

    results: list[dict[str, Any]] = []
    total_in_tokens = 0
    total_out_tokens = 0
    total_cost = 0.0

    with tempfile.TemporaryDirectory() as td:
        for idx, sc in enumerate(scenarios[: cfg.max_scenarios]):
            if total_cost >= cfg.max_cost_usd:
                break
            clinic = Clinic(Path(td) / f"live_{idx}.sqlite")
            conv = Conversation(clinic)
            prompt_text = sc.spec.get("utterance") or sc.title
            resp = None
            last_err = None
            for attempt in range(cfg.max_retries + 1):
                try:
                    resp = client.models.generate_content(
                        model=cfg.model,
                        contents=prompt_text,
                        config={"system_instruction": system_prompt, "tools": [{"function_declarations": declarations}]},
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    if attempt < cfg.max_retries:
                        time.sleep(min(2.0 ** attempt, 4.0))

            if resp is None:
                results.append({"scenario_id": sc.scenario_id, "status": "ERROR", "error": last_err})
                continue

            usage = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            total_in_tokens += in_tok
            total_out_tokens += out_tok
            total_cost += (in_tok / 1_000_000) * DEFAULT_INPUT_USD_PER_1M + (out_tok / 1_000_000) * DEFAULT_OUTPUT_USD_PER_1M

            tool_calls = list(getattr(resp, "function_calls", None) or [])
            server_outcomes = []
            for tc in tool_calls:
                args = dict(getattr(tc, "args", {}) or {})
                server_outcomes.append(conv.invoke(tc.name, args, f"live-{sc.scenario_id}-{tc.name}"))

            results.append(
                {
                    "scenario_id": sc.scenario_id,
                    "status": "EXECUTED",
                    "text": getattr(resp, "text", "") or "",
                    "tool_calls": [getattr(tc, "name", "") for tc in tool_calls],
                    "server_outcomes": server_outcomes,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                }
            )

    return {
        "status": "EXECUTED",
        "model": cfg.model,
        "prompt_version": cfg.prompt_version,
        "executed_count": len(results),
        "total_input_tokens": total_in_tokens,
        "total_output_tokens": total_out_tokens,
        "estimated_cost_usd": round(total_cost, 6),
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Opt-in Mode 3 live Gemini evaluation runner.")
    parser.add_argument("--dataset", type=Path, default=Path("evals/datasets/v1/heldout.jsonl"))
    parser.add_argument("--model", default="gemini-2.5-flash")
    parser.add_argument("--prompt-version", default=DEFAULT_PROMPT_VERSION)
    parser.add_argument("--max-scenarios", type=int, default=10)
    parser.add_argument("--max-cost-usd", type=float, default=0.25)
    parser.add_argument("--execute-live-eval", action="store_true")
    parser.add_argument("--confirm-budget", action="store_true")
    args = parser.parse_args()

    cfg = LiveBudgetConfig(
        model=args.model,
        max_scenarios=args.max_scenarios,
        max_cost_usd=args.max_cost_usd,
        prompt_version=args.prompt_version,
    )
    out = run_live_gemini_eval(
        load_jsonl(args.dataset),
        cfg=cfg,
        execute_live_eval=args.execute_live_eval,
        confirm_budget=args.confirm_budget,
    )
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
