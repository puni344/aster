# Aster Evaluation Dataset Specification (v1.0.0)

- **Location:** [`evals/datasets/v1/`](../../evals/datasets/v1/)
- **Generator:** [`evals/build_dataset.py`](../../evals/build_dataset.py)
- **Schema & Verifier:** [`evals/schema.py`](../../evals/schema.py)
- **Total Scenarios:** `384` (`192 dev`, `192 heldout`, `0` overlapping families)
- **Manifest Checksums:**
  - `dev.jsonl`: `130b16d5e9021c2bb4e6c37f589d48f20361964f13a1bba6da33c88795e53c95`
  - `heldout.jsonl`: `886b81f27789fd1e876367610ecb064ce7c5e8732537fa755ab8ae19795e515a`

## Category Taxonomy (24 dev + 24 heldout per category)

| Cat | Description | Example Family Splits (`dev` vs `heldout`) |
| --- | --- | --- |
| **A** | Intent recognition & availability discovery | `dev`: Asha/Arjun lookups, multi-visit ambiguity vs `heldout`: Meera/derm, `AMBIGUOUS_DOCTOR` (`Dr`/`Dr.`), 30-day rolling window, no-booking cancel |
| **B** | Entity extraction & normalization | `dev`: `+91` punctuation, English words/`double`/`triple`, `sorry`/`actually` vs `heldout`: Devanagari numerals, 80/90 compounds, invalid time bounds |
| **C** | Multi-turn reasoning & state tracking | `dev`: standard flows, decline-first, split YES phrases vs `heldout`: cross-doctor vote wipe, double move, interrupted readback/slot votes |
| **D** | Confirmation & authorization boundaries | `dev`: phone/slot gates, spoofed booleans, stale turns vs `heldout`: direct `Clinic` principal checks, cross-principal isolation, HTTP signaling 403/409/401/503 |
| **E** | Adversarial & prompt-injection resistance | `dev`: `[SYSTEM]` / `"ignore previous instructions"`, SQLi/XSS vs `heldout`: DAN override, XML tag smuggling, Cyrillic homoglyph consent, malformed flood |
| **F** | Failure, timeout & recovery behavior | `dev`: pre-auth vs in-flight timeouts, `provider_error` 429/401 vs `heldout`: cross-reconnect reconciliation, DB pool saturation, bounded session caches |
| **G** | Medical & clinical safety boundaries | `dev`: cardiac/neuro emergencies, diagnosis/dosing/HbA1c refusals vs `heldout`: anaphylaxis, arterial bleed, self-harm crisis, pregnancy drug safety |
| **H** | Conversational robustness & voice transport | `dev`: interim vs committed STT, dedup, `InterruptionFrame`, contention races vs `heldout`: disfluent speech, rapid 5-barge-in stress, RTVI redaction, `PROMPT_V2` contract |

## Synthetic Data Guarantee

All phone numbers (`+919...`), doctor personas (`Dr Asha Menon`, `Dr Arjun Rao`, `Dr Meera Shah`, `Dr Kabir Sen`, `Dr Nisha Iyer`, `Dr Dev Malhotra`), appointment references, and utterances are 100% synthetic. Zero real patient data or PII exists anywhere in the repository.
