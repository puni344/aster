# Live Gemini Evaluation Guide (Mode 3 — Opt-In Only)

[`evals/live_runner.py`](../../evals/live_runner.py) provides an isolated, strictly opt-in runner for evaluating real Gemini tool-calling against `Conversation` + `Clinic`.

## Safeguards

- **Fail-Closed Opt-In:** Both `--execute-live-eval` AND `--confirm-budget` AND a populated `GEMINI_API_KEY` are required before `genai.Client` is instantiated.
- **Cost & Scenario Caps:** Enforces `--max-scenarios` (default `10`) and `--max-cost-usd` (default `$0.25`) calculated incrementally from `usage_metadata`.
- **Rate-Limit Backoff:** Retries transient errors up to `max_retries` (`2`) with bounded exponential backoff (`1s`, `2s`).
- **Server Safety Enforcement Check:** Every model-proposed tool invocation still flows through real `Conversation.invoke()` + `Clinic`, preventing unconfirmed or malformed mutations from modifying clinic records.

## Dry-Run Budget Check (Safe Default)

```powershell
.venv\Scripts\python.exe -m evals.live_runner --dataset evals/datasets/v1/heldout.jsonl --max-scenarios 10 --max-cost-usd 0.25
```

Outputs `status: "NOT_RUN"` with zero network traffic.

## Authorized Live Execution (Only with Explicit Approval)

```powershell
.venv\Scripts\python.exe -m evals.live_runner --dataset evals/datasets/v1/heldout.jsonl --max-scenarios 10 --max-cost-usd 0.25 --execute-live-eval --confirm-budget
```
