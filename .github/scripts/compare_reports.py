#!/usr/bin/env python3
"""Compare two or three Chromaphore features-report.json files in one Markdown table.

Usage:
    py -3 -I compare_reports.py report1.json report2.json [report3.json] [-o out.md]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PLATFORM_NAMES = {
    "darwin": "macOS",
    "win32": "Windows",
    "linux": "Linux",
}


def _short_evidence(item: dict[str, Any] | None, max_len: int = 90) -> str:
    if item is None:
        return "*(missing)*"
    status = str(item.get("status") or "unknown")
    raw = str(item.get("summary") or item.get("error") or "").replace("|", "\\|").replace("\n", " ").strip()
    if len(raw) > max_len:
        raw = raw[: max_len - 3] + "..."
    if raw:
        return f"**{status}** — {raw}"
    return f"**{status}**"


def _infer_labels(paths: list[Path], reports: list[dict[str, Any]], explicit: list[str] | None) -> list[str]:
    if explicit:
        if len(explicit) != len(paths):
            raise ValueError(f"Expected {len(paths)} labels, got {len(explicit)}")
        return explicit

    base_labels: list[str] = []
    for report in reports:
        meta = report.get("meta") or {}
        plat = str(meta.get("platform") or "unknown")
        base_labels.append(PLATFORM_NAMES.get(plat, plat))

    # Disambiguate duplicate platform labels using run_id or parent folder name.
    if len(set(base_labels)) < len(base_labels):
        out: list[str] = []
        for idx, (base, path, report) in enumerate(zip(base_labels, paths, reports)):
            meta = report.get("meta") or {}
            suffix = str(meta.get("release") or meta.get("run_id") or path.parent.name or f"#{idx + 1}")
            if base_labels.count(base) > 1:
                out.append(f"{base} ({suffix})")
            else:
                out.append(base)
        if len(set(out)) < len(out):
            out = [f"{lbl} [{p.parent.name}]" for lbl, p in zip(out, paths)]
        return out
    return base_labels


def build_comparison_markdown(
    paths: list[Path],
    reports: list[dict[str, Any]],
    labels: list[str],
    *,
    max_evidence_len: int = 90,
) -> str:
    row_order: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    indexed: list[dict[tuple[str, str], dict[str, Any]]] = []

    for report in reports:
        mapping: dict[tuple[str, str], dict[str, Any]] = {}
        for item in report.get("results") or []:
            key = (str(item.get("feature") or "unknown"), str(item.get("mode") or ""))
            if key not in seen:
                seen.add(key)
                row_order.append(key)
            mapping[key] = item
        indexed.append(mapping)

    disagree_count = 0
    table_rows: list[str] = []
    for feature, mode in row_order:
        items = [m.get((feature, mode)) for m in indexed]
        statuses = [str(it.get("status")) if it is not None else "missing" for it in items]
        disagrees = len(set(statuses)) > 1
        if disagrees:
            disagree_count += 1
        diff_cell = "**DIFF**" if disagrees else ""
        cells = [_short_evidence(it, max_len=max_evidence_len) for it in items]
        table_rows.append(f"| {diff_cell} | `{feature}` | {mode} | " + " | ".join(cells) + " |")

    lines: list[str] = [
        "# Chromaphore Feature Report Comparison",
        "",
    ]
    for label, path, report in zip(labels, paths, reports):
        meta = report.get("meta") or {}
        results = report.get("results") or []
        w = sum(1 for r in results if r.get("status") == "works")
        f = sum(1 for r in results if r.get("status") == "fails")
        na = sum(1 for r in results if r.get("status") == "not available")
        artifact = meta.get("artifact_name") or meta.get("release") or ""
        run_id = meta.get("run_id") or ""
        note = meta.get("build_note") or ""
        desc = f"- **{label}:** `{artifact}`" + (f" (run `{run_id}`)" if run_id else "")
        desc += f" — `{w}` works / `{f}` fails / `{na}` not available (total `{len(results)}`)"
        if note:
            desc += f" — *{note}*"
        lines.append(desc)

    lines.extend([
        "",
        f"- **Rows:** `{len(row_order)}` total, `{disagree_count}` disagreements (`DIFF`), `{len(row_order) - disagree_count}` agreements",
        "",
        "| Diff | Feature | Mode | " + " | ".join(labels) + " |",
        "| --- | --- | --- | " + " | ".join("---" for _ in labels) + " |",
        *table_rows,
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare two or three features-report.json files into one Markdown table."
    )
    parser.add_argument(
        "reports",
        nargs="+",
        help="Paths to two or three features-report.json files",
    )
    parser.add_argument(
        "--labels",
        default="",
        help="Optional comma-separated column labels (one per report)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="",
        help="Optional output Markdown path (defaults to stdout)",
    )
    parser.add_argument(
        "--max-evidence",
        type=int,
        default=90,
        help="Maximum evidence characters per cell (default: 90)",
    )
    args = parser.parse_args()

    if len(args.reports) not in (2, 3):
        parser.error("Provide two or three features-report.json paths.")

    paths = [Path(p) for p in args.reports]
    reports: list[dict[str, Any]] = []
    for p in paths:
        if not p.is_file():
            print(f"ERROR: file not found: {p}", file=sys.stderr)
            return 1
        reports.append(json.loads(p.read_text(encoding="utf-8")))

    explicit_labels = [s.strip() for s in args.labels.split(",") if s.strip()] if args.labels else None
    labels = _infer_labels(paths, reports, explicit_labels)
    md = build_comparison_markdown(paths, reports, labels, max_evidence_len=args.max_evidence)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8", newline="\n")
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
