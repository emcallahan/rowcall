"""Read the input CSV."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import TextIO


class CsvError(Exception):
    """Raised when the CSV file cannot be used."""


@dataclass
class Row:
    line: int  # line number in the file, so problems can be found in a spreadsheet
    values: dict[str, str]


@dataclass
class CsvData:
    columns: list[str]
    rows: list[Row]


def read_csv(path: str | Path, header: bool = True) -> CsvData:
    """Read a CSV. With header=False the first line is data and columns are column_1, column_2, ..."""
    path = Path(path)
    try:
        # utf-8-sig drops the hidden marker Excel adds to the start of CSV exports.
        handle = path.open(newline="", encoding="utf-8-sig")
    except FileNotFoundError:
        raise CsvError(f"CSV file not found: {path}") from None

    with handle:
        return _parse(handle, header)


def parse_csv(content: bytes, header: bool = True) -> CsvData:
    """Same as read_csv, for a file that is already in memory."""
    return _parse(io.TextIOWrapper(io.BytesIO(content), encoding="utf-8-sig", newline=""), header)


def _parse(handle: TextIO, header: bool) -> CsvData:
    try:
        return _parse_rows(handle, header)
    except UnicodeDecodeError:
        raise CsvError('CSV is not UTF-8 text. In Excel, save it as "CSV UTF-8 (Comma delimited)"') from None
    except csv.Error as exc:
        raise CsvError(f"CSV could not be read: {exc}") from None


def _parse_rows(handle: TextIO, has_header: bool) -> CsvData:
    reader = csv.reader(handle)
    lines = ((reader.line_num, values) for values in reader)
    first = next(lines, None)
    while not has_header and first and not any(v.strip() for v in first[1]):
        first = next(lines, None)  # blank lines before the data
    if first is None:
        raise CsvError("CSV file is empty")

    if has_header:
        columns = [name.strip() for name in first[1]]
    else:
        columns = [f"column_{n}" for n in range(1, len(first[1]) + 1)]
        lines = chain([first], lines)
    if not any(columns):
        raise CsvError("first line of the CSV must be column names")
    blanks = [i + 1 for i, name in enumerate(columns) if name == ""]
    if blanks:
        raise CsvError(f"column(s) {', '.join(map(str, blanks))} have no name in the header")
    duplicates = sorted({name for name in columns if columns.count(name) > 1})
    if duplicates:
        raise CsvError(f"duplicate column name(s): {', '.join(duplicates)}")

    rows: list[Row] = []
    for line, values in lines:
        if not any(v.strip() for v in values):
            continue  # skip blank lines
        if len(values) > len(columns):
            raise CsvError(
                f"line {line} has {len(values)} values but the {'header' if has_header else 'first row'} "
                f"has {len(columns)} columns"
            )
        padded = values + [""] * (len(columns) - len(values))
        rows.append(Row(line=line, values=dict(zip(columns, padded))))

    return CsvData(columns=columns, rows=rows)
