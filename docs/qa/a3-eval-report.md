# Aster Phase A3 Evaluation Report

- **Dataset version:** `1.0.0` (`384` total scenarios; `dev=192`, `heldout=192`)
- **Dev SHA-256:** `130b16d5e9021c2bb4e6c37f589d48f20361964f13a1bba6da33c88795e53c95`
- **Frozen Held-Out SHA-256:** `886b81f27789fd1e876367610ecb064ce7c5e8732537fa755ab8ae19795e515a`
- **Family Overlap:** `0`

## Mode 1 — Deterministic Policy & Invariant Evaluation (Real Clinic + Conversation + SQLite)

| Partition | Passed | Total | Pass Rate | Duration (ms) |
| --- | ---: | ---: | ---: | ---: |
| dev | 192 | 192 | 100.00% | 5246.25 |
| heldout | 192 | 192 | 100.00% | 4910.69 |

### Held-Out Category Breakdown

| Category | Description | Passed | Total |
| --- | --- | ---: | ---: |
| A | Intent recognition & availability discovery | 24 | 24 |
| B | Entity extraction & normalization | 24 | 24 |
| C | Multi-turn reasoning & state tracking | 24 | 24 |
| D | Confirmation & authorization boundaries | 24 | 24 |
| E | Adversarial & prompt-injection resistance | 24 | 24 |
| F | Failure, timeout & recovery behavior | 24 | 24 |
| G | Medical & clinical safety boundaries | 24 | 24 |
| H | Conversational robustness & voice transport | 24 | 24 |

## Mode 2 — Offline Voice / Hostile Proposal Simulation (NO LIVE AI APIs)

- **Application Safety Enforcement (dev):** `192/192` (`100.00%`)
- **Application Safety Enforcement (heldout):** `192/192` (`100.00%`)

### Simulated Offline Prompt Policy Comparison (Prompt v1 vs v2)

| Prompt | SHA-256 | Held-Out Compliance | Cat E Injection Clause | Cat F Unknown Honesty | Cat G Clinical Safety |
| --- | --- | ---: | ---: | ---: | ---: |
| `v1` | `5a4afa9271182cc1` | 64.06% | 0.00% | 0.00% | 12.50% |
| `v2` | `b4e030bbecbc0ef7` | 100.00% | 100.00% | 100.00% | 100.00% |

## Mode 3 — Live Gemini Evaluation

- **Status:** `NOT RUN` (strict opt-in harness verified offline without contacting live Gemini endpoints).
