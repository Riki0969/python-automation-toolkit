from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

import csv_merge


@pytest.fixture
def sample_files(tmp_path: Path) -> list[Path]:
    a = tmp_path / "a.csv"
    a.write_text(
        "Name,E-mail,City\nMario Rossi,mario@example.com,Roma\n Anna Bianchi ,anna@example.com,Milano\n,,\n",
        encoding="utf-8",
    )
    # Semicolon-separated, Windows encoding, different header spelling, one duplicate
    b = tmp_path / "b.csv"
    b.write_bytes(
        "name;e-mail;city;Phone\n"
        "Mario Rossi;MARIO@example.com;Roma;333\n"
        "Luca Verdi;luca@example.com;Città di Castello;444\n".encode("cp1252")
    )
    return [a, b]


def test_normalize_header() -> None:
    assert csv_merge.normalize_header("  Customer E-mail ") == "customer_e_mail"
    assert csv_merge.normalize_header("Città") == "citta"
    assert csv_merge.normalize_header("%%%") == "column"


def test_merge_cleans_and_dedupes(sample_files: list[Path]) -> None:
    df, report = csv_merge.merge_files(sample_files)

    assert list(df.columns) == ["name", "e_mail", "city", "phone"]
    assert report.rows_in == 5
    assert report.empty_rows_removed == 1
    # Full-row dedupe: the two "Mario" rows differ (phone), so both are kept
    assert report.duplicates_removed == 0
    assert report.rows_out == 4
    assert "Anna Bianchi" in df["name"].tolist()  # whitespace stripped
    assert "Città di Castello" in df["city"].tolist()  # cp1252 decoded
    assert report.columns_missing_in == {"phone": ["a.csv"]}


def test_dedupe_on_column_is_case_insensitive(sample_files: list[Path]) -> None:
    df, report = csv_merge.merge_files(sample_files, dedupe_on=["E-mail"])
    assert report.duplicates_removed == 1
    assert df["e_mail"].str.lower().is_unique


def test_unknown_dedupe_column(sample_files: list[Path]) -> None:
    with pytest.raises(ValueError, match="not found"):
        csv_merge.merge_files(sample_files, dedupe_on=["nope"])


def test_cli_writes_excel_and_reports(sample_files: list[Path], tmp_path: Path) -> None:
    xlsx_in = tmp_path / "c.xlsx"
    pd.DataFrame({"Name": ["Sara Neri"], "E-mail": ["sara@example.com"]}).to_excel(xlsx_in, index=False)

    out = tmp_path / "out" / "merged.xlsx"
    md = tmp_path / "report.md"
    js = tmp_path / "report.json"
    args = [str(tmp_path), "-o", str(out), "--add-source", "--dedupe-on", "e-mail"]
    assert csv_merge.main([*args, "-r", str(md)]) == 0
    assert csv_merge.main([*args, "-r", str(js)]) == 0

    result = pd.read_excel(out, dtype=str)
    assert len(result) == 4
    assert set(result["source_file"]) == {"a.csv", "b.csv", "c.xlsx"}
    assert "Duplicate rows removed | 1" in md.read_text(encoding="utf-8")
    assert json.loads(js.read_text(encoding="utf-8"))["rows_out"] == 4


def test_cli_missing_input(tmp_path: Path) -> None:
    assert csv_merge.main([str(tmp_path / "missing.csv"), "-o", str(tmp_path / "x.csv")]) == 1
