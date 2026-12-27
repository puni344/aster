# Aster Applied AI Evaluation Methodology (Phase A3)

## Overview

Evaluating a transactional voice AI system requires decoupling two fundamentally different layers:
1. **Application Safety Enforcement:** Does the backend (`Conversation`, `Clinic`, `SpokenIdentity`, `SessionRegistry`, SQLite/PostgreSQL) preserve invariants regardless of model hallucinations, malformed tool payloads, barge-in interruptions, or prompt injections?
2. **Model / Prompt Policy Compliance:** Under versioned instructions (`PROMPT_V1` vs `PROMPT_V2`), does the receptionist follow scheduling, clinical-safety refusal, injection-resistance, and ambiguous-outcome rules?

To keep verification deterministic, auditable, and zero-cost by default, Aster separates evaluation into **three distinct modes** in [`evals/`](../../evals/):

## Evaluation Modes

| Mode | Entry Point | Components Under Test | Live Vendor Calls? | Purpose |
| --- | --- | --- | --- | --- |
| **Mode 1** | `evals.runner:run_mode1` | Real `Clinic`, `Conversation`, `CallerPrincipal`, `SpokenIdentity`, `ReceptionRTVI`, `SessionRegistry`, SQLite + Oracle | None | Deterministic verification of all 384 domain, auth, state-machine, failure-recovery, and transport scenarios across `dev` and frozen `heldout` sets. |
| **Mode 2** | `evals.runner:run_mode2` | Real server validation + hostile simulated tool calls + offline `PROMPT_V1` vs `PROMPT_V2` policy checks | None | Measures 100% server enforcement against adversarial/hallucinating tool proposals (`confirmed=True`, spoofed phone/turn args) and compares Prompt v1 vs v2 policy coverage offline. |
| **Mode 3** | `evals.live_runner:run_live_gemini_eval` | Gemini SDK + live declarations wired through `Conversation` & `Clinic` safety layer | Opt-in only (`--execute-live-eval --confirm-budget`) | Strictly opt-in live Gemini evaluation harness with `--max-scenarios`, `--max-cost-usd`, token/cost ledger, backoff retries, and live safety verification. **Status: `NOT RUN` without approval.** |

## Anti-Leakage Discipline

- Scenarios in `evals/datasets/v1/` (`384` total) are partitioned equally into `dev` (`192`) and `heldout` (`192`) by **disjoint scenario family** (`0` shared families).
- Dataset integrity and family separation are verified cryptographically (`manifest.json` SHA-256 digests) before any evaluation run.
- Calibration occurred solely on `dev` (`151/192 -> 192/192`). Held-out execution is never used to tune prompts or relax invariants; initial held-out discrepancies are recorded transparently in [`docs/qa/a3-failure-analysis.md`](../qa/a3-failure-analysis.md).
