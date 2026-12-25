"""Field-level evaluation of an extractor against a hand-verified gold set (docs/decisions/0003).

Every leaf of an ``ExtractedFiling`` is one field, named by its path without indices
(``transactions.lines.price``). Transactions and price lines are aligned by position, so a missing or extra
transaction counts against every one of its fields. For each field:

- true positive: the extractor returned a value equal to the gold value;
- false positive: it returned a value that is wrong (or where the gold set has none);
- false negative: the gold set has a value that the extractor did not return correctly.

A wrong value is therefore both a false positive and a false negative. Confidence fields are not scored.
A document the extractor could not read counts every gold field as a false negative.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from ..normalize import clean
from .schema import ExtractedFiling

Prediction = ExtractedFiling | BaseException | None
_INDEX = re.compile(r"\[\d+\]")


@dataclass(frozen=True)
class GoldCase:
    id: str
    text: str
    labels: ExtractedFiling
    normalized: dict[str, Any]
    sha256: str | None = None
    notes: str = ""


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate JSON key {key!r}")
        fields[key] = value
    return fields


def _report_name(value: Any) -> bool:
    """Names appear verbatim in Markdown and terminal diagnostics."""
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and "|" not in value and "`" not in value


def _checked_normalized(fields: Any, source: str) -> dict[str, Any]:
    if not isinstance(fields, dict) or any(
        not _report_name(key)
        or (value is not None and not isinstance(value, (str, bool, int, float)))
        or (isinstance(value, float) and not math.isfinite(value))
        for key, value in fields.items()
    ):
        raise ValueError(f"Expected finite scalar normalized labels in {source}")
    return fields


def _check_unicode(value: Any) -> None:
    # JSON escapes can introduce unpaired surrogates even in valid UTF-8 files.
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_unicode(key)
            _check_unicode(item)


def _read_document(path: Path) -> Any:
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
        _check_unicode(document)
        return document
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid Unicode escape in JSON document") from exc
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeds the decoder limit") from exc


def load_baseline(path: Path) -> dict[str, Any]:
    """Require usable precision and recall floors before comparing a run."""
    baseline = _read_document(path)
    fields = baseline.get("fields") if isinstance(baseline, dict) else None
    if not isinstance(fields, dict) or not fields:
        raise ValueError("Expected a nonempty mapping of baseline fields")
    if "filings" in baseline:
        ids = baseline["filings"]
        if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i.strip() for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Expected unique, nonblank baseline filing IDs")
    if "label_coverage_sha256" in baseline:
        digest = baseline["label_coverage_sha256"]
        if "filings" not in baseline or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Expected filing IDs and a SHA-256 digest for label coverage")
    for name, floor in fields.items():
        if not name.strip() or not isinstance(floor, dict):
            raise ValueError("Expected a named field with baseline metrics")
        for metric in ("precision", "recall"):
            value = floor.get(metric)
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError(f"Expected {metric} in [0, 1] for {name}")
    return baseline


def load_gold(folder: Path | str) -> list[GoldCase]:
    cases = []
    seen: set[str] = set()
    for path in sorted(Path(folder).glob("*.json")):
        try:
            raw = _read_document(path)
        except ValueError as exc:
            raise ValueError(f"{exc} in {path.name}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"Expected a filing object in {path.name}")
        case_id = raw.get("id")
        if not _report_name(case_id) or case_id in seen:
            raise ValueError(f"Expected a unique, nonblank filing ID in {path.name}")
        if not isinstance(raw.get("text"), str) or not raw["text"].strip():
            raise ValueError(f"Expected nonblank filing text in {path.name}")
        if not isinstance(raw.get("labels"), dict):
            raise ValueError(f"Expected filing labels in {path.name}")
        normalized = _checked_normalized(raw.get("normalized", {}), path.name)
        seen.add(case_id)
        cases.append(GoldCase(id=case_id, text=raw["text"], labels=ExtractedFiling.model_validate(raw["labels"]),
                              normalized=normalized, sha256=raw.get("sha256"),
                              notes=raw.get("notes", "")))
    if not cases:
        raise ValueError(f"No labelled filings in {folder}")
    return cases


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """{'transactions[0].lines[1].price': 1.5, ...}, without confidence fields."""
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key != "confidence":
                out.update(flatten(item, f"{prefix}.{key}" if prefix else key))
        return out
    if isinstance(value, list):
        out = {}
        for i, item in enumerate(value):
            out.update(flatten(item, f"{prefix}[{i}]"))
        return out
    return {prefix: value}


def _check_filing_id(case_id: str, seen: Container[str]) -> None:
    if not _report_name(case_id):
        raise ValueError("Expected a nonblank filing ID in evaluation")
    if case_id in seen:
        raise ValueError(f"Duplicate filing ID {case_id!r} in evaluation")


def label_coverage(cases: Iterable[GoldCase]) -> str:
    """Fingerprint scored gold paths per filing, retaining transaction and line indices."""
    paths = {}
    for case in cases:
        _check_filing_id(case.id, paths)
        fields = flatten(case.labels)
        normalized = _checked_normalized(case.normalized, f"gold filing {case.id}")
        fields.update({f"normalized.{key}": value for key, value in normalized.items()})
        paths[case.id] = sorted(key for key, value in fields.items() if value is not None)
    if not paths:
        raise ValueError("No labelled filings to evaluate")
    encoded = json.dumps(paths, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def same(gold: Any, predicted: Any) -> bool:
    # A normalized flag must remain boolean even though Python equates True with 1.
    if isinstance(gold, bool) or isinstance(predicted, bool):
        return gold is predicted
    if isinstance(gold, float) or isinstance(predicted, float):
        # Numeric tolerance must not turn a text identifier such as "0007" into 7.
        if not isinstance(gold, (int, float)) or not isinstance(predicted, (int, float)):
            return False
        try:
            return math.isclose(float(gold), float(predicted), rel_tol=1e-9, abs_tol=1e-9)
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(gold, str) and isinstance(predicted, str):
        return clean(gold) == clean(predicted)
    if isinstance(gold, date) and isinstance(predicted, str):
        return gold.isoformat() == predicted
    return gold == predicted


@dataclass
class FieldScore:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 1.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 1.0


@dataclass
class Report:
    fields: dict[str, FieldScore] = field(default_factory=dict)
    documents: int = 0
    unread: list[str] = field(default_factory=list)
    errors: list[tuple[str, str, Any, Any]] = field(default_factory=list)

    def _total(self) -> FieldScore:
        total = FieldScore()
        for s in self.fields.values():
            total.tp, total.fp, total.fn = total.tp + s.tp, total.fp + s.fp, total.fn + s.fn
        return total

    @property
    def micro_precision(self) -> float:
        return self._total().precision

    @property
    def micro_recall(self) -> float:
        return self._total().recall

    def summary(self) -> str:
        total = self._total()
        lines = [f"{self.documents} documents, {len(self.unread)} unread, micro precision "
                 f"{total.precision:.4f}, micro recall {total.recall:.4f}"]
        lines += [f"  {doc} {name}: gold={gold!r} predicted={pred!r}" for doc, name, gold, pred in self.errors[:20]]
        return "\n".join(lines)

    def to_json(self) -> dict[str, Any]:
        total = self._total()
        return {
            "documents": self.documents,
            "unread": self.unread,
            "micro": {"precision": total.precision, "recall": total.recall},
            "fields": {name: {"tp": s.tp, "fp": s.fp, "fn": s.fn, "precision": s.precision, "recall": s.recall}
                       for name, s in sorted(self.fields.items())},
            "errors": [[value.isoformat() if isinstance(value, date) else value for value in error]
                       for error in self.errors],
        }


def score(pairs: Iterable[tuple[GoldCase, Prediction]],
          normalize: Callable[[ExtractedFiling], dict[str, Any]] | None = None) -> Report:
    """Score predictions once per filing ID, including normalized fields when requested."""
    report = Report()
    seen: set[str] = set()
    for case, predicted in pairs:
        _check_filing_id(case.id, seen)
        seen.add(case.id)
        report.documents += 1
        gold = flatten(case.labels)
        if normalize is not None:
            expected = _checked_normalized(case.normalized, f"gold filing {case.id}")
            gold.update({f"normalized.{k}": v for k, v in expected.items()})
        if not isinstance(predicted, ExtractedFiling):
            report.unread.append(case.id)
            got: dict[str, Any] = {}
        else:
            got = flatten(predicted)
            if normalize is not None:
                actual = _checked_normalized(normalize(predicted), f"prediction for {case.id}")
                got.update({f"normalized.{k}": v for k, v in actual.items()})
        for key in sorted(set(gold) | set(got)):
            name = _INDEX.sub("", key)
            s = report.fields.setdefault(name, FieldScore())
            g, p = gold.get(key), got.get(key)
            if p is not None and g is not None and same(g, p):
                s.tp += 1
                continue
            if p is not None:
                s.fp += 1
            if g is not None:
                s.fn += 1
            if p is not None or g is not None:
                report.errors.append((case.id, key, g, p))
    if not report.documents:
        raise ValueError("No labelled filings to evaluate")
    return report
