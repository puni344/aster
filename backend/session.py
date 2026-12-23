"""Authority derives from adjacent completed turns in one call."""

import re
import sqlite3
import threading
import unicodedata
from collections import OrderedDict
from datetime import datetime
from uuid import uuid4

from .lifecycle import TurnPhase
from .store import (
    OUTCOME_DEFINITIVE_REJECTION,
    OUTCOME_DEFINITIVE_ROLLBACK,
    OUTCOME_DEFINITIVE_SUCCESS,
    OUTCOME_UNKNOWN,
    StorageUnavailableError,
)

MAX_SESSION_CACHE = 256


def _bounded_set(cache: OrderedDict, key, value, *, maxlen: int = MAX_SESSION_CACHE) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > maxlen:
        cache.popitem(last=False)


def classify_tool_outcome(result: dict | None) -> str:
    """Classify a synchronous tool result without misreporting unknowns."""
    if not isinstance(result, dict):
        return OUTCOME_DEFINITIVE_REJECTION
    explicit = result.get("outcome_status")
    if explicit:
        return str(explicit)
    if "receipt" in result:
        return OUTCOME_DEFINITIVE_SUCCESS
    if result.get("error") == "CLINIC_UNAVAILABLE":
        return OUTCOME_UNKNOWN
    return OUTCOME_DEFINITIVE_REJECTION

WORDS = dict(
    zip(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
        ],
        "0123456789",
    )
)
WORDS["oh"] = "0"
TENS = dict(
    zip(
        ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"],
        range(20, 100, 10),
    )
)
TEENS = dict(
    zip(
        [
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
        ],
        range(10, 20),
    )
)
TOKENS = sorted([*WORDS, *TENS, *TEENS, "double", "triple"], key=len, reverse=True)
TOKEN = r"(?:\d+|" + "|".join(TOKENS) + r")"
SEQUENCE = re.compile(
    r"(?<!\w)" + TOKEN + r"(?:[\s,().+\-]*" + TOKEN + r")*(?!\w)", re.IGNORECASE
)
YES = {
    "yes",
    "yes correct",
    "yes that's correct",
    "yes that is correct",
    "that is correct",
    "that is right",
    "correct",
    "that's right",
    "that's correct",
    "yes please",
    "yes cancel it",
    "yes that's right",
}


def clean(text):
    return " ".join(re.sub(r"[^\w'\s]", " ", text.lower().replace("’", "'")).split())


_DISALLOWED_PREAMBLE_RE = re.compile(
    r"\b(?:not|no|never|don't|didn't|won't|cannot|can't|shouldn't|wouldn't|couldn't|"
    r"avoid|skip|without|instead|refuse|declin\w*|if|suppose|hypothetically|pretend|"
    r"imagine|unless|whether|would|could|might|quote|quoted|example|sample|prompt|"
    r"system|tool|caller|user|asked|said|says|phrase|string|message|repeat)\b"
)
_ALLOWED_CLOSERS = {"", "please", "please confirm", "let me know", "please let me know"}


def _matches_confirmation_question(text: str, server_question: str) -> bool:
    """Allow polite preambles around the server question while rejecting negated, quoted, hypothetical, or multi-question text."""
    if not text or not server_question:
        return False
    q_clean = clean(server_question)
    t_clean = clean(text)
    if t_clean == q_clean:
        return True
    q_words = q_clean.split()
    if not q_words:
        return False
    normalized_raw = text.replace("’", "'").replace("“", '"').replace("”", '"')
    pat = re.compile(r"(?<!\w)" + r"[\s,;:\-]+".join(re.escape(w) for w in q_words) + r"(?!\w)\??", re.IGNORECASE)
    matches = list(pat.finditer(normalized_raw))
    if len(matches) != 1:
        return False
    m = matches[0]
    before_char = normalized_raw[m.start() - 1 : m.start()]
    after_char = normalized_raw[m.end() : m.end() + 1]
    if before_char in {'"', "'", "`"} or after_char in {'"', "'", "`"}:
        return False
    head_raw = normalized_raw[: m.start()].strip()
    tail_raw = normalized_raw[m.end() :].strip()
    if "?" in head_raw or "?" in tail_raw:
        return False
    if '"' in head_raw or "`" in head_raw:
        return False
    # Reject unmatched opening single quote before the question (e.g. "I asked 'Should I book...")
    head_stripped_contractions = re.sub(r"\b\w+'\w+\b", "", head_raw)
    if head_stripped_contractions.count("'") % 2 == 1:
        return False
    head_clean = clean(head_raw)
    if len(head_clean.split()) > 16 or _DISALLOWED_PREAMBLE_RE.search(head_clean):
        return False
    tail_clean = clean(tail_raw)
    return tail_clean in _ALLOWED_CLOSERS


def number(text):
    text = "".join(
        str(unicodedata.decimal(c)) if c.isdecimal() and not c.isascii() else c
        for c in text
    )
    correction = re.search(
        r"\b(first|last) digit is\s+(" + "|".join(WORDS) + r"|[0-9])\b",
        text,
        re.IGNORECASE,
    )
    if correction:
        text = text[correction.end() :]
    candidate = None
    end = 0
    for match in SEQUENCE.finditer(text.lower()):
        digits = ""
        repeat = 1
        tokens = re.findall(TOKEN, match.group())
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if token in TENS:
                value = TENS[token]
                if (
                    index < len(tokens)
                    and tokens[index] in WORDS
                    and WORDS[tokens[index]] != "0"
                ):
                    value += int(WORDS[tokens[index]])
                    index += 1
                token = str(value)
            elif token in TEENS:
                token = str(TEENS[token])
            if token in ("double", "triple"):
                if (
                    repeat != 1
                    or index == len(tokens)
                    or not (
                        tokens[index] in WORDS or re.fullmatch("[0-9]", tokens[index])
                    )
                ):
                    return "invalid"
                repeat = 2 if token == "double" else 3
            else:
                digits += WORDS.get(token, token) * repeat
                repeat = 1
        if len(digits) < 6:
            continue
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        if len(digits) == 10 and digits[0] in "6789" and repeat == 1:
            if candidate and not re.search(
                r"\b(sorry|correction|actually|i mean)\b",
                text[end : match.start()],
                re.IGNORECASE,
            ):
                return "invalid"
            candidate, end = "+91" + digits, match.end()
            continue
        return "invalid"
    if candidate and correction:
        index = 3 if correction[1].lower() == "first" else -1
        digit = correction[2].lower()
        if candidate[index] != WORDS.get(digit, digit):
            return "invalid"
    return candidate


class Conversation:
    def __init__(self, clinic, *, principal=None, session_id: str | None = None, session_generation: int = 1):
        self.clinic = clinic
        self.principal = principal
        self.id = session_id or uuid4().hex
        self.session_generation: int = int(session_generation)
        self._lock = threading.RLock()
        self._inflight: dict[str, threading.Event] = {}
        self._pending_mutations: OrderedDict[str, dict] = OrderedDict()
        self._outcome_cache: OrderedDict[str, str] = OrderedDict()
        self.phone = self.pending = self.challenge = self.cancel_ref = (
            self.cancel_question
        ) = None
        self.cancel_ok = self.closed = False
        self.cancel_slot = None
        self.known_slots = OrderedDict()
        self.moving = self.additional = False
        self.offered = OrderedDict()
        self.proposal = self.slot_question = self.agreed = None
        self.last_result = OrderedDict()
        self.turn_id: int = 0
        self.turn_phase: TurnPhase = TurnPhase.IDLE
        self.last_partial: str = ""
        self.committed_references: list[str] = []

    def close(self):
        with self._lock:
            self.closed = True

    def is_closed(self) -> bool:
        with self._lock:
            return self.closed

    def snapshot_turn_id(self) -> int:
        with self._lock:
            return self.turn_id

    def snapshot_session_generation(self) -> int:
        with self._lock:
            return self.session_generation

    def bind_session_generation(self, generation: int) -> None:
        with self._lock:
            self.session_generation = int(generation)
            # Renegotiation invalidates unconfirmed voice prompts, preserving committed ledger history
            self.agreed = None
            self.cancel_ok = False
            self.challenge = None
            self.proposal = None
            self.slot_question = None
            self.cancel_question = None
            self.turn_id += 1

    def partial(self, text: str) -> None:
        with self._lock:
            if not self.closed:
                self.last_partial = text
                self.turn_phase = TurnPhase.PARTIAL_TRANSCRIPT

    def interrupt(self, reason: str = "barge_in") -> int:
        with self._lock:
            self.agreed = None
            self.cancel_ok = False
            self.challenge = None
            self.proposal = None
            self.slot_question = None
            self.cancel_question = None
            self.last_partial = ""
            self.turn_id += 1
            self.turn_phase = TurnPhase.INTERRUPTED
            return self.turn_id

    def _storage_request_id(self, phone: str, request: str) -> str:
        return f"{self.id}:{len(phone)}:{phone}:{request}"

    @property
    def masked(self):
        with self._lock:
            return "•••• " + self.phone[-4:] if self.phone else None

    def user(self, text):
        with self._lock:
            self._user_locked(text)

    def _user_locked(self, text):
        self.turn_id += 1
        self.last_partial = ""
        self.turn_phase = TurnPhase.FINAL_TRANSCRIPT
        reply = clean(text)
        if re.search(r"\bcancel\b", reply):
            self.moving, self.additional = False, False
        elif re.search(
            r"\b(reschedule|move|switch|instead|make it|change (?:the |my |that |this )?(?:time|appointment|visit))\b",
            reply,
        ):
            self.moving, self.additional = True, False
        elif re.search(
            r"\b(another|additional|separate|second) (appointment|visit|booking)\b",
            reply,
        ):
            self.moving, self.additional = False, True
        elif re.search(r"\bbook\b", reply):
            self.moving, self.additional = False, False
        value = number(text)
        correcting = re.search(
            r"\b(wrong|incorrect|correction|wrong number|change my number|change the number|last digit|first digit|my number is|phone number is)\b",
            reply,
        )
        awaiting = self.challenge
        self.challenge = None
        if (
            not awaiting
            and (self.agreed or self.cancel_ok)
            and reply in YES - {"yes cancel it"}
        ):
            return
        self.agreed = None
        if awaiting == "slot" and reply in YES - {"yes cancel it"}:
            self.agreed = self.proposal
        self.slot_question = self.proposal = None
        if value or correcting:
            self.phone = None
            self.pending = value if value != "invalid" else None
            self.cancel_ref = self.cancel_question = None
            self.cancel_ok = False
            self.last_result.clear()
            self.known_slots.clear()
        elif (
            awaiting
            and reply in YES
            and (reply != "yes cancel it" or awaiting == "cancel")
        ):
            if awaiting == "phone":
                self.phone, self.pending = self.pending, None
            elif awaiting == "cancel":
                self.cancel_ok = True
        else:
            self.cancel_ok = False
            if awaiting == "cancel":
                self.cancel_ref = self.cancel_question = None
            if awaiting == "phone" and reply.startswith("no"):
                self.pending = None

    def assistant(self, text, interrupted=False):
        with self._lock:
            self._assistant_locked(text, interrupted=interrupted)

    def _assistant_locked(self, text, interrupted=False):
        if not text and not interrupted:
            return
        self.agreed = None
        self.cancel_ok = False
        self.challenge = None
        if interrupted:
            return
        if (
            self.pending
            and number(text) == self.pending
            and re.search(
                r"\b(?:(?:is|was) (?:that|this|it|your number|number) (?:correct|right)|"
                r"is number (?:correct|right)|(?:is that (?:correct|right)|please confirm) number|"
                r"is (?:your (?:(?:indian )?(?:mobile|phone) )?number|that|this|it) number|"
                r"can you confirm (?:that )?your (?:(?:mobile|phone) )?number is number|"
                r"number (?:correct|right)|can you confirm(?: (?:that|this|your number))?)$",
                clean(SEQUENCE.sub(" number ", text)),
            )
        ):
            self.challenge = "phone"
        elif self.cancel_question and _matches_confirmation_question(text, self.cancel_question):
            self.challenge = "cancel"
        elif self.slot_question and _matches_confirmation_question(text, self.slot_question):
            self.challenge = "slot"

    def confirm_slot(self, action, slot, origin=None):
        with self._lock:
            key = (self.phone, action, slot, origin)
            if self.agreed == key:
                self.agreed = None
                return None
            self.agreed = self.challenge = None
            self.proposal = key
            item = self.offered[slot]
            when = datetime.fromisoformat(item["start"]).strftime("%d %B at %H:%M")
            self.slot_question = f"Should I book {item['doctor']} on {when}?"
            if origin:
                current = datetime.fromisoformat(origin[2]).strftime("%d %B at %H:%M")
                self.slot_question = f"Should I move your visit with {origin[3]} on {current} to {item['doctor']} on {when}?"
            return {
                "error": "CONFIRM_SLOT",
                "question": self.slot_question,
                "instruction": "Say the question exactly. Wait for the caller to confirm before calling again.",
            }

    def _record_pending(self, request: str, phase: str, **fields) -> None:
        with self._lock:
            entry = self._pending_mutations.get(request) or {}
            entry.update({"phase": phase, **fields})
            _bounded_set(self._pending_mutations, request, entry)

    def timeout_outcome(self, request: str) -> dict:
        """Resolve or classify a timed-out / cancelled invoke without misreporting commits."""
        with self._lock:
            meta = dict(self._pending_mutations.get(request) or {})
            cached = self.last_result.get(request)
            phone = meta.get("phone") or self.phone
            principal = meta.get("principal", self.principal)
            in_flight = request in self._inflight
        if cached:
            _, _, payload = cached
            if "receipt" in payload:
                return {"receipt": payload["receipt"], "outcome_status": OUTCOME_DEFINITIVE_SUCCESS}
        storage_req = meta.get("storage_req")
        if storage_req and phone and hasattr(self.clinic, "reconcile_request"):
            try:
                reconciled = self.clinic.reconcile_request(storage_req, phone, principal=principal)
            except (sqlite3.Error, StorageUnavailableError):
                reconciled = None
            if reconciled and "receipt" in reconciled:
                with self._lock:
                    _bounded_set(self._outcome_cache, request, OUTCOME_DEFINITIVE_SUCCESS)
                return {"receipt": reconciled["receipt"], "outcome_status": OUTCOME_DEFINITIVE_SUCCESS}
        if meta.get("phase") == "EXECUTING_MUTATE" or in_flight:
            with self._lock:
                _bounded_set(self._outcome_cache, request, OUTCOME_UNKNOWN)
            return {
                "error": "CLINIC_UNAVAILABLE",
                "outcome_status": OUTCOME_UNKNOWN,
                "reconcile_key": storage_req,
                "in_flight": in_flight,
                "instruction": "The operation timed out while communicating with the clinic ledger. Do NOT say it failed or was cancelled; ask the caller to check the clinic desk before retrying.",
            }
        with self._lock:
            _bounded_set(self._outcome_cache, request, OUTCOME_DEFINITIVE_ROLLBACK)
        return {
            "error": "CLINIC_UNAVAILABLE",
            "outcome_status": OUTCOME_DEFINITIVE_ROLLBACK,
            "instruction": "The clinic desk was unavailable before changing any appointment. Try again shortly.",
        }

    def last_outcome(self, request: str) -> str | None:
        with self._lock:
            return self._outcome_cache.get(request)

    def reconcile(self, request: str):
        """Reconcile a previously committed or in-flight request directly from Clinic."""
        with self._lock:
            in_flight = request in self._inflight
            cached = self.last_result.get(request)
            meta = dict(self._pending_mutations.get(request) or {})
            phone = meta.get("phone") or self.phone
            principal = meta.get("principal", self.principal)
        if in_flight:
            return {
                "error": "CLINIC_UNAVAILABLE",
                "outcome_status": OUTCOME_UNKNOWN,
                "in_flight": True,
                "reconcile_key": meta.get("storage_req"),
                "instruction": "The previous operation is still running. Wait for it to finish or check the clinic desk before retrying.",
            }
        if not cached:
            storage_req = meta.get("storage_req")
            if storage_req and phone and hasattr(self.clinic, "reconcile_request"):
                return self.clinic.reconcile_request(storage_req, phone, principal=principal)
            return None
        _, _, payload = cached
        if "receipt" not in payload or not phone:
            return payload
        current = self.clinic.receipt(payload["receipt"]["reference"], phone, principal=principal)
        if current:
            return {"receipt": current, "outcome_status": OUTCOME_DEFINITIVE_SUCCESS}
        return {**payload, "outcome_status": OUTCOME_DEFINITIVE_SUCCESS}

    def invoke(
        self,
        name,
        arguments,
        request,
        *,
        expected_turn_id: int | None = None,
        expected_session_generation: int | None = None,
    ):
        fields = {
            "check_doctor_availability": {
                "doctor",
                "specialty",
                "date",
                "preferred_time",
            },
            "book_appointment": {"slot_id"},
            "reschedule_appointment": {"slot_id", "reference", "source_slot_id"},
            "cancel_appointment": {"reference"},
        }
        if name not in fields:
            with self._lock:
                return {"error": "CALL_ENDED"} if self.closed else {"error": "UNKNOWN_TOOL"}
        if (
            not isinstance(arguments, dict)
            or not arguments.keys() <= fields[name]
            or not all(isinstance(v, str) and len(v) <= 160 for v in arguments.values())
            or not isinstance(request, str)
            or not 0 < len(request) <= 256
        ):
            with self._lock:
                return {"error": "CALL_ENDED"} if self.closed else {"error": "INVALID_ARGUMENT"}

        if name == "check_doctor_availability":
            with self._lock:
                if self.closed:
                    return {"error": "CALL_ENDED"}
                if (
                    expected_session_generation is not None
                    and expected_session_generation != self.session_generation
                ) or (expected_turn_id is not None and expected_turn_id != self.turn_id):
                    return {"error": "STALE_TURN"}
                self.agreed = self.proposal = self.slot_question = None
                self.turn_phase = TurnPhase.TOOL_PROPOSED
                avail_args = {
                    k: arguments.get(k, "")
                    for k in ("doctor", "specialty", "date", "preferred_time")
                }
                clinic_scope = (
                    self.principal.clinic_id
                    if self.principal is not None and getattr(self.principal, "clinic_id", None)
                    else "clinic-default"
                )
            try:
                result = self.clinic.available(**avail_args, clinic_id=clinic_scope)
            except TypeError:
                result = self.clinic.available(**avail_args)
            with self._lock:
                for k in ("slots", "alternatives"):
                    for s in result.get(k, []):
                        _bounded_set(self.offered, s["slot_id"], s)
            return result

        # Coordinate same-request executions without holding self._lock across DB I/O.
        while True:
            with self._lock:
                pending_ev = self._inflight.get(request)
                if pending_ev is None:
                    if self.closed:
                        return {"error": "CALL_ENDED"}
                    if (
                        expected_session_generation is not None
                        and expected_session_generation != self.session_generation
                    ) or (expected_turn_id is not None and expected_turn_id != self.turn_id):
                        return {
                            "error": "STALE_TURN",
                            "instruction": "The caller spoke or interrupted; respond to the newest turn.",
                        }
                    if not self.phone:
                        return {
                            "error": "PHONE_NOT_CONFIRMED",
                            "instruction": "Ask for the full number, read every digit back and wait for confirmation.",
                        }
                    if self.principal is not None and self.principal.is_expired():
                        return {
                            "error": "TOKEN_EXPIRED",
                            "instruction": "Your session verification has expired. Please start a fresh call to re-authenticate.",
                        }
                    if self.principal is not None and not self.principal.permits_phone(self.phone):
                        return {
                            "error": "UNAUTHORIZED_CALLER",
                            "instruction": "Caller session is not authorized for that phone number.",
                        }
                    if (
                        self.principal is None
                        and getattr(self.clinic, "auth_mode", None) == "enforced"
                    ):
                        return {
                            "error": "UNAUTHORIZED_CALLER",
                            "instruction": "Caller identity could not be verified. Check with the clinic desk.",
                        }
                    if request in self.last_result:
                        cached_name, cached_args, cached = self.last_result[request]
                        if cached_name != name or cached_args != arguments:
                            return {"error": "REQUEST_CONFLICT"}
                        phone_snap = self.phone
                        principal_snap = self.principal
                        break_cached = (cached, phone_snap, principal_snap)
                    else:
                        break_cached = None
                        inflight_ev = threading.Event()
                        self._inflight[request] = inflight_ev
                    break
            pending_ev.wait(timeout=30.0)

        if break_cached is not None:
            cached, phone_snap, principal_snap = break_cached
            if "receipt" in cached:
                current = self.clinic.receipt(
                    cached["receipt"]["reference"],
                    phone_snap,
                    principal=principal_snap,
                )
                if current and current["revision"] != cached["receipt"].get("revision"):
                    return {"receipt": current}
            return cached

        try:
            if name in {"book_appointment", "reschedule_appointment"}:
                with self._lock:
                    if self.closed:
                        return {"error": "CALL_ENDED"}
                    if name == "book_appointment" and self.moving:
                        return {
                            "error": "RESCHEDULE_REQUIRED",
                            "instruction": "Use reschedule_appointment to move the existing visit.",
                        }
                    slot = arguments.get("slot_id")
                    if slot not in self.offered:
                        return {
                            "error": "SLOT_UNAVAILABLE",
                            "instruction": "Check availability first.",
                        }
                    phone_snap = self.phone
                    principal_snap = self.principal
                    if name == "book_appointment":
                        gate = self.confirm_slot(name, slot)
                        if gate:
                            return gate
                        additional_snap = self.additional
                        storage_req = self._storage_request_id(phone_snap, request)
                        action_kind = "book"
                    else:
                        if not self.moving:
                            return {
                                "error": "MOVE_INTENT_REQUIRED",
                                "instruction": "Ask whether the caller wants to move an existing appointment.",
                            }
                        reference_arg = arguments.get("reference", "").strip().upper()
                        explicit_source = arguments.get("source_slot_id")
                        known_copy = dict(self.known_slots)
                        action_kind = "move"

                if action_kind == "book":
                    self._record_pending(
                        request,
                        "EXECUTING_MUTATE",
                        storage_req=storage_req,
                        phone=phone_snap,
                        principal=principal_snap,
                        action="book",
                        slot=slot,
                    )
                    result = self.clinic.mutate(
                        "book",
                        slot,
                        phone_snap,
                        storage_req,
                        additional=additional_snap,
                        principal=principal_snap,
                    )
                else:
                    visits = self.clinic.owned(phone_snap, principal=principal_snap)
                    with self._lock:
                        if self.closed:
                            return {"error": "CALL_ENDED"}
                        if (
                            expected_session_generation is not None
                            and expected_session_generation != self.session_generation
                        ) or (expected_turn_id is not None and expected_turn_id != self.turn_id):
                            return {"error": "STALE_TURN"}
                        if self.phone != phone_snap or not self.moving:
                            return {
                                "error": "MOVE_INTENT_REQUIRED",
                                "instruction": "Confirm the caller's phone and reschedule intent before moving.",
                            }
                        if not reference_arg and len(visits) > 1:
                            return {"error": "APPOINTMENT_AMBIGUOUS", "choices": visits}
                        visit = next(
                            (v for v in visits if not reference_arg or v["reference"] == reference_arg),
                            None,
                        )
                        if not visit:
                            return {"error": "APPOINTMENT_NOT_FOUND"}
                        ref = visit["reference"]
                        source = explicit_source or self.known_slots.get(ref) or known_copy.get(ref)
                        if not source:
                            _bounded_set(self.known_slots, ref, visit["slot_id"])
                            return {
                                "error": "SOURCE_REQUIRED",
                                "visit": visit,
                                "instruction": "Verify this is the intended visit, then use its original slot ID.",
                            }
                        gate = self.confirm_slot(
                            name, slot, (ref, source, visit["start"], visit["name"])
                        )
                        if gate:
                            return gate
                        storage_req = self._storage_request_id(phone_snap, request)
                    self._record_pending(
                        request,
                        "EXECUTING_MUTATE",
                        storage_req=storage_req,
                        phone=phone_snap,
                        principal=principal_snap,
                        action="move",
                        slot=slot,
                    )
                    result = self.clinic.mutate(
                        "move",
                        slot,
                        phone_snap,
                        storage_req,
                        reference=ref,
                        source=source,
                        principal=principal_snap,
                    )
            elif name == "cancel_appointment":
                with self._lock:
                    if self.closed:
                        return {"error": "CALL_ENDED"}
                    if self.moving:
                        return {
                            "error": "RESCHEDULE_REQUIRED",
                            "instruction": "Move the visit atomically using reschedule_appointment.",
                        }
                    phone_snap = self.phone
                    principal_snap = self.principal
                    reference_arg = arguments.get("reference", "").strip().upper()
                visits = self.clinic.owned(phone_snap, principal=principal_snap)
                with self._lock:
                    if self.closed:
                        return {"error": "CALL_ENDED"}
                    if (
                        expected_session_generation is not None
                        and expected_session_generation != self.session_generation
                    ) or (expected_turn_id is not None and expected_turn_id != self.turn_id):
                        return {"error": "STALE_TURN"}
                    if self.phone != phone_snap or self.moving:
                        return {
                            "error": "CONFIRMATION_REQUIRED",
                            "instruction": "Reconfirm cancellation details with the caller.",
                        }
                    if not reference_arg and len(visits) > 1:
                        return {"error": "APPOINTMENT_AMBIGUOUS", "choices": visits}
                    visit = next(
                        (v for v in visits if not reference_arg or v["reference"] == reference_arg),
                        None,
                    )
                    if not visit:
                        return {"error": "APPOINTMENT_NOT_FOUND"}
                    ref = visit["reference"]
                    if (
                        ref != self.cancel_ref
                        or visit["slot_id"] != self.cancel_slot
                        or not self.cancel_ok
                    ):
                        when = datetime.fromisoformat(visit["start"]).strftime(
                            "%d %B at %H:%M"
                        )
                        self.cancel_slot = visit["slot_id"]
                        self.cancel_ref = ref
                        self.cancel_ok = False
                        self.cancel_question = (
                            f"Should I cancel your appointment with {visit['name']} on {when}?"
                        )
                        return {
                            "error": "CONFIRMATION_REQUIRED",
                            "reference": ref,
                            "question": self.cancel_question,
                        }
                    cancel_slot_snap = self.cancel_slot
                    storage_req = self._storage_request_id(phone_snap, request)
                    self.cancel_question = self.cancel_ref = None
                    self.cancel_ok = False
                self._record_pending(
                    request,
                    "EXECUTING_MUTATE",
                    storage_req=storage_req,
                    phone=phone_snap,
                    principal=principal_snap,
                    action="cancel",
                    slot=ref,
                )
                result = self.clinic.mutate(
                    "cancel",
                    ref,
                    phone_snap,
                    storage_req,
                    source=cancel_slot_snap,
                    principal=principal_snap,
                )
            else:
                return {"error": "UNKNOWN_TOOL"}

            if "receipt" in result:
                receipt = result["receipt"]
                with self._lock:
                    if name in {"book_appointment", "reschedule_appointment"}:
                        self.additional = False
                    self.turn_phase = TurnPhase.COMMITTED
                    if receipt["reference"] not in self.committed_references:
                        self.committed_references.append(receipt["reference"])
                    _bounded_set(self.known_slots, receipt["reference"], receipt["slot_id"])
                    if receipt["status"] == "Cancelled":
                        self.offered.pop(receipt["slot_id"], None)
                    _bounded_set(self.last_result, request, (name, dict(arguments), result))
                    _bounded_set(self._outcome_cache, request, OUTCOME_DEFINITIVE_SUCCESS)
                    if request in self._pending_mutations:
                        self._pending_mutations[request]["phase"] = "COMPLETED"
            else:
                with self._lock:
                    _bounded_set(self._outcome_cache, request, classify_tool_outcome(result))
                    if request in self._pending_mutations:
                        self._pending_mutations[request]["phase"] = "REJECTED"
            return result
        finally:
            with self._lock:
                self._inflight.pop(request, None)
                inflight_ev.set()
