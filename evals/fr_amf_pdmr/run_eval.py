"""Field-level evaluation of the fr_amf_pdmr extractors on the hand-verified gold set.

Usage (from the repository root):
    python evals/fr_amf_pdmr/run_eval.py                    # deterministic parser
    python evals/fr_amf_pdmr/run_eval.py --llm              # also the LLM fallback, if one is configured
    python evals/fr_amf_pdmr/run_eval.py --update-baseline  # accept the deterministic scores as the new floor

It prints a Markdown report (the one in README.md), writes results.json next to this file and exits with
status 1 if any field regressed below baseline.json. See docs/decisions/0003.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from tempfile import mkdtemp

from disclosure_atlas.connectors.fr_amf_pdmr import TemplateError, normalized_view, parse_template
from disclosure_atlas.extraction import ExtractionError, LLMExtractor, provider_from_env
from disclosure_atlas.extraction.evaluation import Report, label_coverage, load_baseline, load_gold, score

HERE = Path(__file__).resolve().parent


def deterministic(text: str):
    try:
        return parse_template(text)
    except TemplateError as exc:
        return exc


def table(report: Report, baseline: dict | None) -> list[str]:
    lines = ["| Field | Precision | Recall | TP | FP | FN | vs baseline |", "|---|---:|---:|---:|---:|---:|---|"]
    for name, s in sorted(report.fields.items()):
        floor = (baseline or {}).get("fields", {}).get(name)
        delta = ""
        if floor:
            if s.precision < floor["precision"] - 1e-9 or s.recall < floor["recall"] - 1e-9:
                delta = "**regressed**"
            elif s.precision > floor["precision"] + 1e-9 or s.recall > floor["recall"] + 1e-9:
                delta = "improved"
            else:
                delta = "="
        lines.append(f"| `{name}` | {s.precision:.3f} | {s.recall:.3f} | {s.tp} | {s.fp} | {s.fn} | {delta} |")
    return lines


def regressions(report: Report, baseline: dict) -> list[str]:
    out = []
    for name, floor in baseline.get("fields", {}).items():
        s = report.fields.get(name)
        if s is None or s.precision < floor["precision"] - 1e-9 or s.recall < floor["recall"] - 1e-9:
            out.append(name)
    return out


class RollbackError(OSError):
    """The report needs manual recovery after a failed baseline update."""


def save_reports(results: dict, updated: dict | None) -> None:
    """Stage complete documents and undo the first replacement if the second fails."""
    results_path = HERE / "results.json"
    baseline_path = HERE / "baseline.json"
    stage = Path(mkdtemp(prefix=".amf-save-", dir=HERE))
    keep_backup = False
    try:
        report = stage / results_path.name
        report.write_text(json.dumps(results, indent=1, default=str) + "\n", encoding="utf-8")
        if updated is None:
            report.replace(results_path)
            return
        floor = stage / baseline_path.name
        floor.write_text(json.dumps(updated, indent=1) + "\n", encoding="utf-8")
        previous = stage / "previous.json"
        had_report = results_path.exists()
        if had_report:
            previous.hardlink_to(results_path)
        report.replace(results_path)
        try:
            floor.replace(baseline_path)
        except OSError:
            if had_report:
                try:
                    previous.replace(results_path)
                except OSError as exc:
                    keep_backup = True
                    raise RollbackError(f"Restore results.json from {previous.relative_to(HERE)} "
                                        "in the evaluation directory.") from exc
            else:
                try:
                    results_path.unlink(missing_ok=True)
                except OSError as exc:
                    raise RollbackError("Remove the unaccepted results.json in the evaluation "
                                        "directory before retrying. There was no previous report.") from exc
            raise
    finally:
        if not keep_backup:
            try:
                shutil.rmtree(stage)
            except OSError:
                # Cleanup must not hide a rollback diagnostic or change a completed score.
                print(f"Warning: Could not remove staging directory {stage.name}.", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gold", type=Path, default=HERE / "gold")
    parser.add_argument("--llm", action="store_true", help="also evaluate the configured LLM provider")
    parser.add_argument("--update-baseline", action="store_true")
    args = parser.parse_args(argv)

    baseline_path = HERE / "baseline.json"
    try:
        baseline = load_baseline(baseline_path)
    except FileNotFoundError:
        if not args.update_baseline:
            parser.error("Missing baseline.json. Restore it or explicitly create it with --update-baseline.")
        baseline = None
    except OSError:
        parser.error("Cannot read baseline.json. Check the file and directory permissions.")
    except ValueError:
        # Duplicate keys and invalid metric names may contain source text.
        parser.error("Cannot read baseline.json. Check JSON syntax, unique keys, coverage and metric ranges.")
    try:
        gold = load_gold(args.gold)
    except (OSError, ValueError):
        # Schema validation errors can include the original filing contents.
        parser.error("Cannot load gold filings. Check the directory, JSON syntax and label schema.")
    filings = sorted(case.id for case in gold)
    if args.update_baseline and baseline and set(baseline.get("filings", [])) - set(filings):
        parser.error("Cannot update baseline.json without all previously evaluated filings.")

    if not args.update_baseline and baseline and "filings" in baseline:
        previous = set(baseline["filings"])
        current = set(filings)
        if previous != current:
            print(f"Warning: Filing coverage differs ({len(previous - current)} missing, "
                  f"{len(current - previous)} added) relative to baseline.json.", file=sys.stderr)
        elif "label_coverage_sha256" in baseline and label_coverage(gold) != baseline["label_coverage_sha256"]:
            print("Warning: Label coverage differs from baseline.json.", file=sys.stderr)

    coverage = None
    if args.update_baseline and baseline and "label_coverage_sha256" in baseline:
        previous = set(baseline["filings"])
        checked = label_coverage(case for case in gold if case.id in previous)
        if checked != baseline["label_coverage_sha256"]:
            parser.error("Cannot update baseline.json after changes to existing gold label coverage.")

        # Only a refresh of the exact filing set can reuse the checked digest.
        if previous == set(filings):
            coverage = checked

    started = time.perf_counter()
    det = score([(case, deterministic(case.text)) for case in gold], normalize=normalized_view)
    elapsed = time.perf_counter() - started
    results = {"deterministic": det.to_json()}
    micro = results["deterministic"]["micro"]
    out = ["## Deterministic parser (`fr_amf_pdmr@1`)", "",
           f"{det.documents} filings, {len(det.unread)} unread, micro precision **{micro['precision']:.4f}**, "
           f"micro recall **{micro['recall']:.4f}**, {1000 * elapsed / max(1, det.documents):.1f} ms per filing.",
           "", *table(det, baseline), ""]
    if det.errors:
        out += ["Errors (gold vs predicted):", ""]
        out += [f"- `{doc}` `{field}`: gold `{g!r}`, predicted `{p!r}`" for doc, field, g, p in det.errors]
        out.append("")

    if args.llm:
        provider = provider_from_env()
        if provider is None:
            out += ["## LLM fallback", "",
                    "Not run: no provider configured (set ANTHROPIC_API_KEY or OLLAMA_HOST).", ""]
        else:
            extractor = LLMExtractor(provider)
            predictions = []
            for case in gold:
                try:
                    predictions.append((case, extractor.extract(case.text).filing))
                except ExtractionError as exc:
                    predictions.append((case, exc))
            llm = score(predictions, normalize=normalized_view)
            results["llm"] = {"parser": extractor.parser_id, **llm.to_json()}
            micro = results["llm"]["micro"]
            out += [f"## LLM fallback (`{extractor.parser_id}`)", "",
                    f"{llm.documents} filings, {len(llm.unread)} unread, micro precision "
                    f"**{micro['precision']:.4f}**, micro recall **{micro['recall']:.4f}**.", "",
                    *table(llm, None), ""]

    updated = None
    if args.update_baseline:
        fields = {k: {"precision": v["precision"], "recall": v["recall"]}
                  for k, v in results["deterministic"]["fields"].items()}
        updated = {"filings": filings, "label_coverage_sha256": coverage or label_coverage(gold), "fields": fields}
    try:
        save_reports(results, updated)
    except RollbackError as exc:
        parser.error(f"Baseline save and rollback failed. {exc}")
    except OSError:
        parser.error("Cannot save evaluation outputs. Check directory permissions and available space.")
    print("\n".join(out))
    if args.update_baseline:
        return 0
    failed = regressions(det, baseline) if baseline else []
    if failed:
        # Only identify fields present in the report. An unmatched baseline
        # key may contain arbitrary text, including newlines.
        scored = [name for name in failed if name in det.fields]
        if scored:
            print(f"Regressed fields: {', '.join(scored)}", file=sys.stderr)
        if len(scored) < len(failed):
            print(f"Baseline fields missing from the report: {len(failed) - len(scored)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
