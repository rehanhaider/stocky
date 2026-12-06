import csv
import io

import pytest

from stocky.cli import app
from stocky.translate import MAX_REPORTED_VALUES, translate_csv


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


@pytest.fixture
def db_path(tmp_path, seed_consolidated):
    path = tmp_path / "stocky.db"
    seed_consolidated(path)
    return path


def test_translate_appends_columns_and_keeps_every_cell_and_row(tmp_path, db_path) -> None:
    source = _write(
        tmp_path / "holdings.csv",
        "Symbol,Qty,Avg cost\nRELIANCE,10,1200\n infy ,5,1500\nNOTREAL,1,10\n,3,1\n20MICRONS,2,0\n",
    )

    text, result = translate_csv(source, from_column="zd_bo", to_columns=["yq_bo", "isin"], db_path=db_path)

    assert _rows(text) == [
        ["Symbol", "Qty", "Avg cost", "yq_bo", "isin"],
        ["RELIANCE", "10", "1200", "RELIANCE.BO", "INE002A01018"],
        [" infy ", "5", "1500", "INFY.BO", "INE009A01021"],
        ["NOTREAL", "1", "10", "", ""],
        ["", "3", "1", "", ""],
        # 20MICRONS has no Yahoo BSE ticker, so that cell stays empty though the row matched.
        ["20MICRONS", "2", "0", "", "INE144J01027"],
    ]
    assert (result.rows, result.matched, result.column) == (5, 3, "Symbol")
    assert (result.unmatched, result.unmatched_count) == (["NOTREAL"], 1)
    assert (result.ambiguous, result.ambiguous_count) == ([], 0)


def test_translate_leaves_a_value_shared_by_several_instruments_empty(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    row = ("INE000A01010", "equity", "ACME", "ACME", "500001", "ACME LTD", "ACME", "ACME", "ACME.NS", "ACME.BO")
    seed_consolidated(db_path, [row, ("INE000A01028", *row[1:5], "acme ltd", *row[6:])])
    source = _write(tmp_path / "names.csv", "bse_sc_name\nACME LTD\n")

    text, result = translate_csv(source, from_column="bse_sc_name", to_columns=["isin"], db_path=db_path)

    assert _rows(text)[1] == ["ACME LTD", ""]
    assert (result.matched, result.ambiguous, result.ambiguous_count) == (0, ["ACME LTD"], 1)


def test_translate_counts_instruments_not_values_when_judging_ambiguity(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    fund = ("INF000A01010", "etf", None, "FUND", "500001", "SAME FUND", None, "FUND", None, "FUND.BO")
    seed_consolidated(db_path, [fund, ("INF000A01028", "etf", None, "FUND2", "500002", "SAME FUND", *[None] * 4)])
    source = _write(tmp_path / "names.csv", "bse_sc_name\nSAME FUND\n")

    # Both instruments are ETFs, but they are still two instruments.
    text, result = translate_csv(source, from_column="bse_sc_name", to_columns=["ins_type"], db_path=db_path)

    assert _rows(text)[1] == ["SAME FUND", ""]
    assert (result.matched, result.ambiguous) == (0, ["SAME FUND"])


def test_translate_finds_the_column_named_after_from_then_symbol_or_the_one_given(tmp_path, db_path) -> None:
    by_from = _write(tmp_path / "a.csv", "qty,NSE_SYMBOL\n1,INFY\n")
    by_symbol = _write(tmp_path / "b.csv", "SYMBOL,qty\nINFY,1\n")
    named = _write(tmp_path / "c.csv", "Instrument,qty\nINFY,1\n")

    assert (
        translate_csv(by_from, from_column="nse_symbol", to_columns=["isin"], db_path=db_path)[1].column == "NSE_SYMBOL"
    )
    assert translate_csv(by_symbol, from_column="nse_symbol", to_columns=["isin"], db_path=db_path)[1].matched == 1
    _, result = translate_csv(
        named, from_column="nse_symbol", to_columns=["isin"], column="instrument", db_path=db_path
    )
    assert (result.column, result.matched) == ("Instrument", 1)
    with pytest.raises(ValueError, match=r"Pass --column .* columns are: Instrument, qty"):
        translate_csv(named, from_column="nse_symbol", to_columns=["isin"], db_path=db_path)
    with pytest.raises(ValueError, match="no column 'ticker'"):
        translate_csv(named, from_column="nse_symbol", to_columns=["isin"], column="ticker", db_path=db_path)


def test_translate_pads_a_short_row_so_new_cells_stay_under_their_headers(tmp_path, db_path) -> None:
    source = _write(tmp_path / "short.csv", "symbol,qty,note\nINFY\n")

    text, _ = translate_csv(source, from_column="nse_symbol", to_columns=["yq_ns"], db_path=db_path)

    assert _rows(text)[1] == ["INFY", "", "", "INFY.NS"]


def test_translate_reports_at_most_a_capped_number_of_values(tmp_path, db_path) -> None:
    values = [f"MISSING{index}" for index in range(MAX_REPORTED_VALUES + 5)]
    source = _write(tmp_path / "many.csv", "symbol\n" + "\n".join(values) + "\n")

    _, result = translate_csv(source, from_column="nse_symbol", to_columns=["isin"], db_path=db_path)

    assert result.unmatched == values[:MAX_REPORTED_VALUES]
    assert result.unmatched_count == len(values)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"from_column": "zd", "to_columns": ["isin"]}, "Unknown --from column 'zd'"),
        ({"from_column": "zd_ns", "to_columns": ["price"]}, "Unknown --to column 'price'"),
        ({"from_column": "zd_ns", "to_columns": []}, "at least one --to column"),
        ({"from_column": "zd_ns", "to_columns": ["isin", "isin"]}, "each --to column once"),
        ({"from_column": "zd_ns", "to_columns": ["qty"]}, "Unknown --to column 'qty'"),
        ({"from_column": "zd_ns", "to_columns": ["ISIN"]}, "Unknown --to column 'ISIN'"),
    ],
)
def test_translate_rejects_unknown_or_repeated_columns(tmp_path, db_path, options, message) -> None:
    source = _write(tmp_path / "h.csv", "symbol,qty\nINFY,1\n")

    with pytest.raises(ValueError, match=message):
        translate_csv(source, db_path=db_path, **options)


def test_translate_refuses_a_column_the_file_already_has(tmp_path, db_path) -> None:
    source = _write(tmp_path / "h.csv", "symbol,ISIN\nINFY,x\n")

    with pytest.raises(ValueError, match="already has a column 'isin'"):
        translate_csv(source, from_column="nse_symbol", to_columns=["isin"], db_path=db_path)


def test_translate_refuses_to_overwrite_its_input_or_read_a_missing_database(tmp_path, db_path) -> None:
    source = _write(tmp_path / "h.csv", "symbol\nINFY\n")
    missing = tmp_path / "missing.db"

    with pytest.raises(ValueError, match="must not replace the input"):
        translate_csv(source, from_column="nse_symbol", to_columns=["isin"], output=source, db_path=db_path)
    with pytest.raises(FileNotFoundError, match="Database not found"):
        translate_csv(source, from_column="nse_symbol", to_columns=["isin"], db_path=missing)
    assert not missing.exists()
    with pytest.raises(ValueError, match="needs a header row"):
        translate_csv(
            _write(tmp_path / "empty.csv", ""), from_column="nse_symbol", to_columns=["isin"], db_path=db_path
        )


def test_translate_command_writes_only_the_file_to_stdout(tmp_path, db_path, runner) -> None:
    source = _write(tmp_path / "h.csv", "Symbol,Qty\nINFY,5\nNOTREAL,1\n")

    result = runner.invoke(
        app, ["translate", str(source), "--from", "nse_symbol", "--to", "yq_ns,isin", "--db-path", str(db_path)]
    )

    assert result.exit_code == 0, result.output
    assert _rows(result.stdout) == [
        ["Symbol", "Qty", "yq_ns", "isin"],
        ["INFY", "5", "INFY.NS", "INE009A01021"],
        ["NOTREAL", "1", "", ""],
    ]
    stderr = " ".join(result.stderr.split())
    assert "Added yq_ns, isin to 1 of 2 rows, matching the 'Symbol' column." in stderr
    assert "Not found (no instrument has this value), left empty: NOTREAL." in stderr


def test_translate_command_writes_the_output_file_and_fails_on_bad_input(tmp_path, db_path, runner) -> None:
    source = _write(tmp_path / "h.csv", "symbol\nINFY\n")
    output = tmp_path / "out/translated.csv"

    written = runner.invoke(
        app,
        [
            "translate",
            str(source),
            "--from",
            "nse_symbol",
            "--to",
            "isin",
            "-o",
            str(output),
            "--db-path",
            str(db_path),
        ],
    )
    failed = runner.invoke(app, ["translate", str(source), "--from", "nope", "--to", "isin", "--db-path", str(db_path)])

    assert written.exit_code == 0, written.output
    assert written.stdout == ""
    assert _rows(output.read_text(encoding="utf-8")) == [["symbol", "isin"], ["INFY", "INE009A01021"]]
    assert failed.exit_code == 1
    assert "Unknown --from column 'nope'" in failed.stderr
    assert failed.stdout == ""
