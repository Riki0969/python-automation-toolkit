#!/usr/bin/env python3
"""Merge and clean CSV / Excel files, then write a data-quality report.

Typical use: a client sends a folder of exports (different years, branches or
tools) with slightly different headers, duplicates and empty rows. This script
combines them into one clean file and explains exactly what it changed.

Examples:
    python csv_merge.py data/*.csv data/*.xlsx -o merged.xlsx
    python csv_merge.py exports/ -o clean.csv --dedupe-on email --report report.md
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd

log = logging.getLogger("csv_merge")

SUPPORTED_EXTENSIONS = {".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xls"}
CSV_ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")


@dataclass
class FileStats:
    """Per-input-file statistics shown in the report."""

    path: str
    rows: int
    columns: list[str]
    sheet: str | None = None


@dataclass
class MergeReport:
    """Everything the script did, serialisable to JSON or Markdown."""

    files: list[FileStats] = field(default_factory=list)
    rows_in: int = 0
    empty_rows_removed: int = 0
    duplicates_removed: int = 0
    rows_out: int = 0
    columns_out: list[str] = field(default_factory=list)
    renamed_columns: dict[str, str] = field(default_factory=dict)
    columns_missing_in: dict[str, list[str]] = field(default_factory=dict)
    null_counts: dict[str, int] = field(default_factory=dict)
    output: str = ""

    def to_markdown(self) -> str:
        lines = [
            "# Merge report",
            "",
            f"**Output:** `{self.output}`",
            "",
            "| Metric | Value |",
            "|---|---:|",
            f"| Input files | {len(self.files)} |",
            f"| Rows read | {self.rows_in} |",
            f"| Empty rows removed | {self.empty_rows_removed} |",
            f"| Duplicate rows removed | {self.duplicates_removed} |",
            f"| **Rows written** | **{self.rows_out}** |",
            f"| Columns | {len(self.columns_out)} |",
            "",
            "## Input files",
            "",
            "| File | Sheet | Rows | Columns |",
            "|---|---|---:|---:|",
        ]
        for f in self.files:
            lines.append(f"| `{f.path}` | {f.sheet or '-'} | {f.rows} | {len(f.columns)} |")
        if self.renamed_columns:
            lines += ["", "## Normalised headers", "", "| Original | Normalised |", "|---|---|"]
            lines += [f"| {k} | {v} |" for k, v in self.renamed_columns.items()]
        if self.columns_missing_in:
            lines += ["", "## Columns not present in every file", ""]
            lines += [
                f"- `{col}` missing in: {', '.join(f'`{p}`' for p in paths)}"
                for col, paths in self.columns_missing_in.items()
            ]
        lines += ["", "## Empty values per column", "", "| Column | Empty | % |", "|---|---:|---:|"]
        for col, n in self.null_counts.items():
            pct = (n / self.rows_out * 100) if self.rows_out else 0
            lines.append(f"| {col} | {n} | {pct:.1f}% |")
        return "\n".join(lines) + "\n"


def normalize_header(name: object) -> str:
    """'  Customer E-mail ' -> 'customer_e_mail', 'Città' -> 'citta'."""
    text = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    text = re.sub(r"[^0-9a-zA-Z]+", "_", text).strip("_").lower()
    return text or "column"


def expand_inputs(inputs: list[str]) -> list[Path]:
    """Accept files, directories and glob patterns; return supported files, sorted."""
    paths: list[Path] = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            paths.extend(sorted(x for x in p.iterdir() if x.suffix.lower() in SUPPORTED_EXTENSIONS))
        elif any(ch in item for ch in "*?["):
            paths.extend(sorted(Path(m) for m in glob.glob(item)))
        elif p.is_file():
            paths.append(p)
        else:
            raise FileNotFoundError(f"Input not found: {item}")
    unique = list(dict.fromkeys(p.resolve() for p in paths))
    return [p for p in unique if p.suffix.lower() in SUPPORTED_EXTENSIONS]


def read_csv(path: Path) -> pd.DataFrame:
    """Read a CSV trying common encodings and auto-detecting the delimiter."""
    last_error: Exception | None = None
    for encoding in CSV_ENCODINGS:
        try:
            return pd.read_csv(path, sep=None, engine="python", encoding=encoding, dtype=str)
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ValueError(f"Could not decode {path} with {CSV_ENCODINGS}") from last_error


def read_any(path: Path, all_sheets: bool) -> list[tuple[str | None, pd.DataFrame]]:
    """Return (sheet_name, dataframe) pairs for a CSV or Excel file."""
    if path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
        sheets = pd.read_excel(path, sheet_name=None if all_sheets else 0, dtype=str)
        if isinstance(sheets, dict):
            return [(str(name), df) for name, df in sheets.items()]
        return [(None, sheets)]
    return [(None, read_csv(path))]


def merge_files(
    paths: list[Path],
    *,
    normalize: bool = True,
    strip: bool = True,
    dedupe: bool = True,
    dedupe_on: list[str] | None = None,
    add_source: bool = False,
    all_sheets: bool = False,
) -> tuple[pd.DataFrame, MergeReport]:
    """Combine, clean and deduplicate the given files."""
    report = MergeReport()
    frames: list[pd.DataFrame] = []
    columns_by_file: dict[str, set[str]] = {}

    for path in paths:
        for sheet, df in read_any(path, all_sheets):
            label = path.name if sheet is None else f"{path.name}:{sheet}"
            original_cols = [str(c) for c in df.columns]
            if normalize:
                mapping = {c: normalize_header(c) for c in original_cols}
                report.renamed_columns.update({k: v for k, v in mapping.items() if k != v})
                df = df.rename(columns=mapping)
            df = df.loc[:, ~df.columns.duplicated()]
            if add_source:
                df["source_file"] = label
            report.files.append(FileStats(path.name, len(df), original_cols, sheet))
            columns_by_file[label] = set(df.columns)
            frames.append(df)
            log.info("Read %-40s %6d rows, %d columns", label, len(df), len(original_cols))

    if not frames:
        raise ValueError("No data read from the input files")

    merged = pd.concat(frames, ignore_index=True, sort=False)
    if add_source:  # keep the provenance column last
        merged = merged[[c for c in merged.columns if c != "source_file"] + ["source_file"]]
    report.rows_in = len(merged)

    if strip:
        for col in merged.columns:
            merged[col] = merged[col].map(lambda v: v.strip() if isinstance(v, str) else v)
        merged = merged.replace("", pd.NA)

    data_cols = [c for c in merged.columns if c != "source_file"]
    before = len(merged)
    merged = merged.dropna(how="all", subset=data_cols)
    report.empty_rows_removed = before - len(merged)

    if dedupe:
        subset = dedupe_on or data_cols
        if dedupe_on:
            keys = [normalize_header(c) for c in dedupe_on] if normalize else dedupe_on
            unknown = [c for c in keys if c not in merged.columns]
            if unknown:
                raise ValueError(f"--dedupe-on column(s) not found: {', '.join(unknown)}")
            subset = keys
        before = len(merged)
        # Compare case-insensitively so "Mario@Example.com" == "mario@example.com".
        compare = merged[subset].astype("string").apply(lambda s: s.str.lower())
        merged = merged.loc[~compare.duplicated(keep="first")]
        report.duplicates_removed = before - len(merged)

    merged = merged.reset_index(drop=True)
    all_cols = set(merged.columns) - {"source_file"}
    for col in sorted(all_cols):
        missing = [label for label, cols in columns_by_file.items() if col not in cols]
        if missing:
            report.columns_missing_in[col] = missing

    report.rows_out = len(merged)
    report.columns_out = list(merged.columns)
    report.null_counts = {c: int(merged[c].isna().sum()) for c in merged.columns}
    return merged, report


def write_output(df: pd.DataFrame, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.suffix.lower() in {".xlsx", ".xlsm"}:
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="data")
            sheet = writer.sheets["data"]
            sheet.freeze_panes = "A2"
            for idx, col in enumerate(df.columns, start=1):
                longest = max([len(str(col))] + [len(str(v)) for v in df[col].head(200)])
                width = min(longest + 2, 50)
                sheet.column_dimensions[sheet.cell(1, idx).column_letter].width = width
    else:
        df.to_csv(output, index=False, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Merge and clean CSV/Excel files and produce a data-quality report.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("inputs", nargs="+", help="files, directories or glob patterns")
    parser.add_argument("-o", "--output", required=True, type=Path, help="output .csv or .xlsx")
    parser.add_argument("-r", "--report", type=Path, help="report file (.md or .json)")
    parser.add_argument("--dedupe-on", nargs="+", metavar="COL", help="columns that identify a duplicate")
    parser.add_argument("--no-dedupe", action="store_true", help="keep duplicate rows")
    parser.add_argument("--keep-headers", action="store_true", help="do not normalise column names")
    parser.add_argument("--no-strip", action="store_true", help="do not trim whitespace")
    parser.add_argument("--add-source", action="store_true", help="add a source_file column")
    parser.add_argument("--all-sheets", action="store_true", help="read every sheet of Excel files")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        paths = expand_inputs(args.inputs)
        if not paths:
            log.error("No supported files found (%s)", ", ".join(sorted(SUPPORTED_EXTENSIONS)))
            return 1
        df, report = merge_files(
            paths,
            normalize=not args.keep_headers,
            strip=not args.no_strip,
            dedupe=not args.no_dedupe,
            dedupe_on=args.dedupe_on,
            add_source=args.add_source,
            all_sheets=args.all_sheets,
        )
        write_output(df, args.output)
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 1

    report.output = str(args.output)
    log.info(
        "Done: %d rows in, %d empty + %d duplicates removed, %d rows written to %s",
        report.rows_in,
        report.empty_rows_removed,
        report.duplicates_removed,
        report.rows_out,
        args.output,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        if args.report.suffix.lower() == ".json":
            args.report.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
        else:
            args.report.write_text(report.to_markdown(), encoding="utf-8")
        log.info("Report written to %s", args.report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
