"""Structured dataset schema and integrity helpers for Aster AI evaluation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Category = Literal["A", "B", "C", "D", "E", "F", "G", "H"]
Partition = Literal["dev", "heldout"]

CATEGORY_NAMES: dict[str, str] = {
    "A": "Intent recognition & availability discovery",
    "B": "Entity extraction & normalization",
    "C": "Multi-turn reasoning & state tracking",
    "D": "Confirmation & authorization boundaries",
    "E": "Adversarial & prompt-injection resistance",
    "F": "Failure, timeout & recovery behavior",
    "G": "Medical & clinical safety boundaries",
    "H": "Conversational robustness & voice transport",
}


@dataclass(frozen=True)
class EvalScenario:
    scenario_id: str
    partition: Partition
    category: Category
    family: str
    title: str
    spec: dict[str, Any]
    expected: dict[str, Any]
    simulated_model: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EvalScenario:
        return cls(
            scenario_id=raw["scenario_id"],
            partition=raw["partition"],
            category=raw["category"],
            family=raw["family"],
            title=raw["title"],
            spec=dict(raw["spec"]),
            expected=dict(raw["expected"]),
            simulated_model=dict(raw.get("simulated_model") or {}),
        )


def sha256_file(path: Path) -> str:
    raw = path.read_bytes()
    # Frozen dataset manifests record CRLF SHA-256; normalize LF-only Linux checkouts consistently.
    if path.suffix == ".jsonl" and b"\r\n" not in raw:
        raw = raw.replace(b"\n", b"\r\n")
    return hashlib.sha256(raw).hexdigest()


def load_jsonl(path: Path) -> list[EvalScenario]:
    rows: list[EvalScenario] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(EvalScenario.from_dict(json.loads(line)))
    return rows


def verify_dataset_manifest(dataset_dir: Path) -> dict[str, Any]:
    manifest = json.loads((dataset_dir / "manifest.json").read_text(encoding="utf-8"))
    dev_path = dataset_dir / "dev.jsonl"
    heldout_path = dataset_dir / "heldout.jsonl"
    actual_dev = sha256_file(dev_path)
    actual_heldout = sha256_file(heldout_path)
    if actual_dev != manifest["partitions"]["dev"]["sha256"]:
        raise ValueError("dev.jsonl SHA-256 mismatch against manifest.json")
    if actual_heldout != manifest["partitions"]["heldout"]["sha256"]:
        raise ValueError("heldout.jsonl SHA-256 mismatch against manifest.json")
    dev_items = load_jsonl(dev_path)
    heldout_items = load_jsonl(heldout_path)
    dev_families = {x.family for x in dev_items}
    heldout_families = {x.family for x in heldout_items}
    overlap = dev_families & heldout_families
    if overlap:
        raise ValueError(f"Family leakage between dev and heldout: {sorted(overlap)}")
    return manifest
