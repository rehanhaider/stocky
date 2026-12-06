"""Add identifiers from the consolidated table to every row of a CSV file, such as a broker's holdings export."""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from stocky.config import DEFAULT_DB_PATH
from stocky.database import (
    CONSOLIDATED_TABLE,
    SEARCHABLE_COLUMNS,
    connect,
    missing_database_message,
    require_consolidated_table,
)

# A file can be keyed by any identifier column; a name is accepted too, though names are less often unique.
FROM_COLUMNS = SEARCHABLE_COLUMNS
TO_COLUMNS = (*SEARCHABLE_COLUMNS, "ins_type")
# How many unmatched or ambiguous values a result keeps, so a large file cannot flood the report.
MAX_REPORTED_VALUES = 20


@dataclass(frozen=True)
class TranslateResult:
    rows: int
    matched: int
    # Distinct values found in no consolidated row, and how many there were in all.
    unmatched: list[str]
    unmatched_count: int
    # Distinct values that more than one instrument shares, so no single answer exists, and how many in all.
    ambiguous: list[str]
    ambiguous_count: int
    column: str
    added: list[str]
    output: Path | None


def _key(value: str) -> str:
    return value.strip().upper()


def _choose_column(header: list[str], column: str | None, from_column: str) -> int:
    """Find the column holding the identifiers: the one named, else one named after --from, else 'symbol'."""
    folded = [name.strip().lower() for name in header]
    candidates = [column] if column is not None else [from_column, "symbol"]
    for candidate in candidates:
        if candidate.strip().lower() in folded:
            return folded.index(candidate.strip().lower())
    if column is not None:
        raise ValueError(f"The file has no column '{column}'. Its columns are: {', '.join(header)}.")
    raise ValueError(
        f"Pass --column to name the column that holds the {from_column} values. "
        f"The file's columns are: {', '.join(header)}."
    )


def _mapping(db_path: Path, from_column: str, to_columns: Sequence[str]) -> dict[str, dict[str, tuple[str, ...]]]:
    """Map each value of from_column, trimmed and upper-cased, to each instrument holding it, by ISIN, and that
    instrument's to_columns values.

    Keyed by ISIN, so two instruments that share a value stay two even when the requested columns agree.
    """
    with connect(db_path) as con:
        require_consolidated_table(con, db_path)
        selected = ", ".join(f"COALESCE({column}, '')" for column in to_columns)
        rows = con.execute(
            f"SELECT {from_column}, isin, {selected} FROM {CONSOLIDATED_TABLE} "
            f"WHERE {from_column} IS NOT NULL AND TRIM({from_column}) != ''"
        ).fetchall()
    mapping: dict[str, dict[str, tuple[str, ...]]] = {}
    for value, isin, *found in rows:
        mapping.setdefault(_key(str(value)), {})[isin] = tuple(found)
    return mapping


def translate_csv(
    source: Path,
    *,
    from_column: str,
    to_columns: Sequence[str],
    column: str | None = None,
    output: Path | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> tuple[str, TranslateResult]:
    """Return source's CSV text with to_columns appended to every row, and a report of what matched.

    Values match from_column exactly, ignoring case and surrounding spaces. A value no row holds, or one that
    more than one instrument shares, leaves the new cells empty and is reported. The input's own cells, columns,
    and row order are kept as they are. Nothing is written; output is only recorded in the result.
    """
    if from_column not in FROM_COLUMNS:
        raise ValueError(f"Unknown --from column '{from_column}'. Valid columns: {', '.join(FROM_COLUMNS)}.")
    if not to_columns:
        raise ValueError("Name at least one --to column.")
    unknown = [name for name in to_columns if name not in TO_COLUMNS]
    if unknown:
        raise ValueError(f"Unknown --to column '{unknown[0]}'. Valid columns: {', '.join(TO_COLUMNS)}.")
    if len(set(to_columns)) != len(to_columns):
        raise ValueError("Name each --to column once.")
    if not source.is_file():
        raise FileNotFoundError(f"Input file not found: {source}")
    if output is not None and output.resolve() == source.resolve():
        raise ValueError("Write the result to a different file; --output must not replace the input.")
    if not db_path.exists():
        raise FileNotFoundError(missing_database_message(db_path, "stocky rebuild"))

    with source.open(encoding="utf-8-sig", newline="") as handle:
        records = list(csv.reader(handle))
    if not records:
        raise ValueError(f"{source} is empty; it needs a header row.")
    header, rows = records[0], records[1:]
    index = _choose_column(header, column, from_column)
    clashes = [name for name in to_columns if name.strip().lower() in {cell.strip().lower() for cell in header}]
    if clashes:
        raise ValueError(f"The file already has a column '{clashes[0]}'. Remove it or pick other --to columns.")

    mapping = _mapping(db_path, from_column, to_columns)
    unmatched: dict[str, None] = {}
    ambiguous: dict[str, None] = {}
    matched = 0
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([*header, *to_columns])
    for row in rows:
        value = row[index].strip() if index < len(row) else ""
        found = mapping.get(_key(value), {}) if value else {}
        added = [""] * len(to_columns)
        if len(found) == 1:
            added = list(next(iter(found.values())))
            matched += 1
        elif len(found) > 1:
            ambiguous[value] = None
        elif value:
            unmatched[value] = None
        # A short row is padded so the new cells land under their own headers.
        writer.writerow([*row, *[""] * (len(header) - len(row)), *added])

    return buffer.getvalue(), TranslateResult(
        rows=len(rows),
        matched=matched,
        unmatched=list(unmatched)[:MAX_REPORTED_VALUES],
        unmatched_count=len(unmatched),
        ambiguous=list(ambiguous)[:MAX_REPORTED_VALUES],
        ambiguous_count=len(ambiguous),
        column=header[index],
        added=list(to_columns),
        output=output,
    )
