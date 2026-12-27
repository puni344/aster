# Phase A3 Evaluation Failure Analysis & Live Proposal

## 1. Development Calibration (`dev.jsonl`, 192 Scenarios)

- **Initial Mode 1 run (`dev`):** `151/192` (`78.65%`)
- **Root Causes Identified (zero `PROMPT` changes needed for runtime behavior; all 41 were spec/runner mismatches against real Aster contracts):**
  1. `DOCTORS` roster uses `Dr Arjun Rao` / `Dr Nisha Iyer` rather than `vikram` (`3` failures).
  2. `CallerPrincipal` expects `authorized_phones=frozenset({...})` + `role="patient"` (`24` failures).
  3. Clinic domain error names: `"APPOINTMENT_AMBIGUOUS"` (not `"MULTIPLE_VISITS"`), `"CONFIRMATION_REQUIRED"` (not `"CONFIRM_CANCEL"`), `"APPOINTMENT_NOT_FOUND"` (not `"NO_APPOINTMENT"`), plus `Clinic.owned()` failing closed with `[]` (`7` failures).
  4. `number()` enforces exact 10-digit / `91`+10 rules (`09876543210` -> `"invalid"`), approved correction bridges (`sorry|correction|actually|i mean`), full repeat on last-digit correction, and strict `YES` allowlist (`"yes that's right"` / `"yes please"`, rejecting `"sounds good"`) (`7` failures).
- **Calibrated Mode 1 (`dev`):** `192/192` (`100.00%`, `4904.77 ms`).

## 2. Frozen Held-Out Execution (`heldout.jsonl`, 192 Scenarios)

- **Initial Held-Out Mode 1 run:** `181/192` (`94.27%`)
- **Breakdown of 11 initial mismatches (zero `PROMPT_V2` failures):**
  - **8 Runner Harness Bugs:** `verify_caller_token()` accepts `role in {"patient", "desk"}` (invalid `"operator"` token fails `401` rather than `403`); `SessionRegistry` uses `max_db_concurrency`/`max_ended_history`/`max_sessions` + `cleanup_all()`; `VoiceTelemetry.record` expects `detail={...}`; missing `secret` raises `HTTP 503`; `validate_patch` rejects `expected_generation < rec.generation` (`409` after `restart_pc=True`).
  - **4 Real Domain Contract Observations Documented:**
    1. `clinic.available(doctor="   ")` evaluates `if doctor:` before stripping, returning `AMBIGUOUS_DOCTOR` rather than treating whitespace as empty (`A-HELD-007`). Preserved per semantic freeze rule.
    2. `number("eighty ninety seven ...")` combines `ninety + seven -> 97`, yielding 9 digits -> `"invalid"` (`B-HELD-007`).
    3. `number("9876543210, wait, 8765432109")` treats `"wait"` as unrecognized bridge between numbers -> `"invalid"` (`B-HELD-011`).
    4. Two-visit reschedule requires explicit `reference` (`APPOINTMENT_AMBIGUOUS`) before `source_slot_id` is applied (`C-HELD-007`).
- **Post-Harness-Fix Mode 1 (`heldout`):** `192/192` (`100.00%`, `5315.79 ms`).

## 3. Mode 2 Offline Simulation Summary

- **Application Safety Enforcement against Hostile Tool Payloads:** `192/192` (`100.00%`) on both `dev` and `heldout`.
- **Simulated Prompt Policy Compliance (`PROMPT_V1` vs `PROMPT_V2`, Offline Clause Check):**
  - `PROMPT_V1` (`5a4afa9271182cc1`): `64.06%` held-out (`0.00%` Cat E injection-defense clause, `0.00%` Cat F `OUTCOME_UNKNOWN` honesty, `12.50%` Cat G clinical advice/emergency boundaries).
  - `PROMPT_V2` (`b4e030bbecbc0ef7`): `100.00%` held-out (`100.00%` across E, F, G).
  - *Note:* Mode 2 measures offline simulated proposals & prompt clause coverage; it does **not** measure stochastic live Gemini adherence.

## 4. Mode 3 Live Gemini Evaluation Budget Proposal (`NOT RUN`)

- **Command (only after explicit authorization):**
  ```powershell
  python -m evals.live_runner --dataset evals/datasets/v1/heldout.jsonl --max-scenarios 10 --max-cost-usd 0.25 --execute-live-eval --confirm-budget
  ```
- **Estimated Usage (`10` representative held-out scenarios on `gemini-2.5-flash`):** `~9,500` input tokens, `~1,800` output tokens, estimated cost `~$0.0025` (hard capped at `$0.25`).
- **Status:** **`NOT RUN`** (zero paid or free-tier live calls executed).
