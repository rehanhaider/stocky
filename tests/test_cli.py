import csv
import dataclasses
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import types
from datetime import UTC, date, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
import typer

import stocky.cli as cli
import stocky.pipeline as pipeline
import stocky.yahoo as yahoo
from stocky import __version__
from stocky.cli import app
from stocky.database import SCHEMA_VERSION, attach_yahoo_cache, connect, yahoo_cache_path
from stocky.enrich import initialize_yahoo_fields
from stocky.sources import bse_filename_for_date, nse_filename_for_date
from stocky.yahoo import YahooUpdateResult, save_yahoo_response


class _FakeTicker:
    """Stands in for ``yahooquery.Ticker``: one client per run, its symbol swapped before each request."""

    def __init__(self, symbols: str) -> None:
        self.symbols = symbols

    @property
    def all_modules(self):
        return {
            self.symbols: {
                "quoteType": {"quoteType": "EQUITY", "longName": self.symbols},
                "price": {"regularMarketPrice": 100},
            }
        }


def _use_fake_yahooquery(monkeypatch) -> None:
    fake_module = types.ModuleType("yahooquery")
    fake_module.Ticker = _FakeTicker
    monkeypatch.setitem(sys.modules, "yahooquery", fake_module)


def _save_responses(db_path, responses: dict[str, object]) -> None:
    """Save each ticker's answer as 'yahoo update' does: the response in the cache file, its fields in the database."""
    with connect(db_path) as con:
        attach_yahoo_cache(con, db_path)
        initialize_yahoo_fields(con)
        for ticker, response in responses.items():
            save_yahoo_response(
                con,
                yahoo_symbol=ticker,
                exchange="NSE" if ticker.endswith(".NS") else "BSE",
                response=response,
                source="test",
                fetched_at=datetime.now(UTC).isoformat(),
            )


def _seed_cached_yahoo_responses(db_path, symbols, suffix: str = "BO") -> None:
    _save_responses(db_path, {f"{symbol}.{suffix}": {"price": 1} for symbol in symbols})


def _use_interactive_defaults(monkeypatch, paths, db_path) -> None:
    monkeypatch.setenv("COLUMNS", "400")
    # The menu backs up to, and prunes, the default backup directory, which is relative to the working directory.
    monkeypatch.chdir(db_path.parent)
    monkeypatch.setattr(cli, "DEFAULT_BHAVCOPY_DIR", paths.bse.parent)
    monkeypatch.setattr(cli, "DEFAULT_ZERODHA_INSTRUMENTS", paths.zerodha)
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)


def _rebuild_path_args(paths, db_path) -> list[str]:
    return [
        "--bse-bhavcopy",
        str(paths.bse),
        "--nse-bhavcopy",
        str(paths.nse),
        "--zerodha-instruments",
        str(paths.zerodha),
        "--db-path",
        str(db_path),
    ]


@pytest.fixture
def sgb_cli_paths(tmp_path, market_csv_builder):
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2026, 7, 17))
    paths.bse.write_text(
        "SctySrs,ISIN,FinInstrmId,TckrSymb,FinInstrmNm\n"
        "E,INF204KB14I2,590103,GOLDBEES,GOLD ETF\n"
        "G,IN0020200286,800001,SGBN28VIII,SOVEREIGN GOLD BOND\n"
        "G,IN0020200096,800002,92GS2030,GOVERNMENT SECURITY\n",
        encoding="utf-8",
    )
    with ZipFile(paths.nse, "w") as archive:
        archive.writestr(
            paths.nse.stem,
            "SctySrs,ISIN,FinInstrmId,TckrSymb\nEQ,INF204KB14I2,14428,GOLDBEES\nGB,IN0020200286,1342,SGBN28VIII\n",
        )
    paths.zerodha.write_text(
        "segment,exchange_token,tradingsymbol\nNSE,1342,SGBN28VIII-GB\nBSE,800001,SGBN28VIII\n",
        encoding="utf-8",
    )
    return paths


def test_rebuild_include_sgb_writes_gold_bonds(sgb_cli_paths, tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"

    result = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(sgb_cli_paths, db_path), "--include-sgb", "--no-backup"]
    )

    assert result.exit_code == 0
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin, ins_type, zd_ns FROM consolidated ORDER BY isin").fetchall() == [
            ("IN0020200286", "sgb", "SGBN28VIII-GB"),
            ("INF204KB14I2", "etf", None),
        ]


def test_rebuild_include_sgb_dry_run_reports_diff_without_writing(sgb_cli_paths, tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    initial = runner.invoke(app, ["rebuild", *_rebuild_path_args(sgb_cli_paths, db_path), "--no-backup"])
    assert initial.exit_code == 0
    before = db_path.read_bytes()

    result = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(sgb_cli_paths, db_path), "--include-sgb", "--dry-run", "--json"]
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["dry_run"] is True
    assert payload["rows"] == 2
    assert (payload["diff"]["added"], payload["diff"]["removed"], payload["diff"]["changed"]) == (1, 0, 0)
    assert payload["diff"]["sample_added"][0]["ins_type"] == "sgb"
    assert db_path.read_bytes() == before


def test_rebuild_include_sgb_reports_legacy_file_error(tmp_path, market_csv_builder, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"

    result = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(paths, db_path), "--include-sgb"], env={"COLUMNS": "400"}
    )

    assert result.exit_code == 1
    assert "--include-sgb needs UDiFF bhavcopies" in result.stderr
    assert paths.bse.name in result.stderr
    assert not db_path.exists()


def test_rebuild_dry_run_prints_summary_without_creating_database(tmp_path, market_csv_builder, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "fresh.db"

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--dry-run"])

    assert result.exit_code == 0
    assert "Rebuild summary" in result.stdout
    assert "Dry run" in result.stdout
    assert "True" in result.stdout
    assert not db_path.exists()


def test_rebuild_json_prints_result(tmp_path, market_csv_builder, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "fresh.db"

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--dry-run", "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["rows"] == 1
    assert payload["db_path"] == str(db_path)
    assert payload["dry_run"] is True


def test_rebuild_dry_run_shows_row_changes_and_samples_against_the_current_database(
    tmp_path, market_csv_builder, seed_consolidated, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--dry-run"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert "Row changes" in result.stdout
    assert "The current database records no source provenance." in result.stdout
    assert "Sample differences" in result.stdout
    assert "BSE symbol: RELIANCE -> -" in result.stdout
    assert "Rebuilt from" in result.stdout
    assert "2021-05-03" in result.stdout


def test_rebuild_json_carries_sources_and_a_sample_limited_diff(
    tmp_path, market_csv_builder, seed_consolidated, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(paths, db_path), "--dry-run", "--json", "--sample", "1"]
    )

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["diff"]["removed"] == 3
    assert len(payload["diff"]["sample_removed"]) == 1
    assert payload["diff"]["sample_changed"][0]["changes"]["yq_bo"] == ["RELIANCE.BO", None]
    assert [source["role"] for source in payload["sources"]] == ["bse_bhavcopy", "nse_bhavcopy", "zerodha_instruments"]
    assert payload["build_id"] is None


def test_status_shows_the_sources_of_the_latest_rebuild(tmp_path, market_csv_builder, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--no-backup"])

    result = runner.invoke(app, ["status", "--db-path", str(db_path)], env={"COLUMNS": "200"})
    payload = json.loads(runner.invoke(app, ["status", "--db-path", str(db_path), "--json"]).stdout)

    lines = {" ".join(line.replace("│", " ").split()) for line in result.stdout.splitlines()}
    assert result.exit_code == 0
    assert f"Schema {SCHEMA_VERSION}" in lines
    assert "by Stocky" in result.stdout
    assert "NSE-cm03MAY2021bhav.csv" in result.stdout
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["provenance"]["consolidated_rows"] == 1
    assert {source["trade_date"] for source in payload["provenance"]["sources"]} == {"2021-05-03", None}


def test_status_says_when_no_provenance_is_recorded(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["status", "--db-path", str(db_path)])

    assert "No source provenance recorded" in result.stdout
    assert "No import provenance recorded" in result.stdout


def test_status_shows_the_source_file_of_each_imported_table(
    tmp_path, seed_consolidated, import_mapping_tables, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    import_mapping_tables(tmp_path / "mapping", db_path)

    result = runner.invoke(app, ["status", "--db-path", str(db_path)], env={"COLUMNS": "200"})
    payload = json.loads(runner.invoke(app, ["status", "--db-path", str(db_path), "--json"]).stdout)

    lines = [" ".join(line.replace("│", " ").split()) for line in result.stdout.splitlines()]
    record = next(entry for entry in payload["imports"] if entry["table_name"] == "bse_debt")
    assert result.exit_code == 0
    assert "Imported tables" in result.stdout
    assert (
        f"bse_debt BSE debt bhavcopy DEBTBHAVCOPY16102026.zip 3 {record['modified_at'][:19].replace('T', ' ')} "
        f"{record['imported_at'][:19].replace('T', ' ')} {record['sha256'][:12]}"
    ) in lines
    assert [(entry["table_name"], entry["role"], entry["rows"]) for entry in payload["imports"]] == [
        ("broker_symbols", "groww", 1),
        ("bse_debt", "bse_debt_bhavcopy", 3),
        ("indices", "zerodha_instruments", 1),
        ("mutual_funds", "amfi_nav", 1),
        ("mutual_funds", "zerodha_mf_instruments", 1),
    ]
    assert record["stocky_version"] == __version__


def test_rebuild_with_explicit_paths_writes_database_without_backup(
    tmp_path, market_csv_builder, seed_consolidated, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--no-backup"])

    assert result.exit_code == 0
    assert "Rows" in result.stdout
    assert "Backup" in result.stdout
    assert "None" in result.stdout
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM consolidated").fetchone()[0] == 1


def test_rebuild_latest_uses_input_directory(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 9, 30))
    db_path = tmp_path / "latest.db"
    calls = []
    real_resolver = cli.resolve_bhavcopy_paths

    def recording_resolver(**options):
        calls.append(options.copy())
        return real_resolver(**options)

    monkeypatch.setattr(cli, "resolve_bhavcopy_paths", recording_resolver)

    result = runner.invoke(
        app,
        [
            "rebuild",
            "--latest",
            "--input-dir",
            str(paths.bse.parent),
            "--zerodha-instruments",
            str(paths.zerodha),
            "--db-path",
            str(db_path),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert calls[0]["latest"] is True
    assert calls[0]["input_dir"] == paths.bse.parent
    assert not db_path.exists()


def test_rebuild_date_resolves_bhavcopy_names(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "dated.db"
    calls = []
    real_resolver = cli.resolve_bhavcopy_paths

    def recording_resolver(**options):
        calls.append(options.copy())
        return real_resolver(**options)

    monkeypatch.setattr(cli, "resolve_bhavcopy_paths", recording_resolver)

    result = runner.invoke(
        app,
        [
            "rebuild",
            "--date",
            "2021-05-03",
            "--input-dir",
            str(paths.bse.parent),
            "--zerodha-instruments",
            str(paths.zerodha),
            "--db-path",
            str(db_path),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert calls[0]["trade_date"] == date(2021, 5, 3)
    assert calls[0]["input_dir"] == paths.bse.parent


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_rebuild_rejects_bhavcopies_from_different_trade_dates(tmp_path, market_csv_builder, dry_run, runner) -> None:
    older = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    newer = market_csv_builder(tmp_path / "inputs", trade_date=date(2026, 7, 17))
    db_path = tmp_path / "stocky.db"
    paths = type(older)(bse=newer.bse, nse=older.nse, zerodha=older.zerodha)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), *dry_run], env={"COLUMNS": "200"})

    error = " ".join(result.stderr.split())
    assert result.exit_code == 1
    assert f"BSE {newer.bse.name} is from 2026-07-17, NSE {older.nse.name} is from 2021-05-03" in error
    assert result.stdout == ""
    assert not db_path.exists()


def test_rebuild_warns_on_stderr_when_inputs_are_older_than_the_current_build(
    tmp_path, market_csv_builder, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    newer = market_csv_builder(tmp_path / "newer", trade_date=date(2021, 9, 30))
    older = market_csv_builder(tmp_path / "older", trade_date=date(2021, 5, 3))
    assert runner.invoke(app, ["rebuild", *_rebuild_path_args(newer, db_path), "--no-backup"]).exit_code == 0

    text = runner.invoke(app, ["rebuild", *_rebuild_path_args(older, db_path), "--dry-run"], env={"COLUMNS": "200"})
    as_json = runner.invoke(app, ["rebuild", *_rebuild_path_args(older, db_path), "--dry-run", "--json"])

    warning = "These bhavcopies are from 2021-05-03, older than the 2021-09-30 bhavcopies that built the current table."
    assert text.exit_code == 0
    assert warning in " ".join(text.stderr.split())
    assert warning not in " ".join(text.stdout.split())
    assert as_json.exit_code == 0
    assert json.loads(as_json.stdout)["warnings"] == [warning + " A rebuild replaces newer listings with older ones."]


def test_rebuild_keep_removes_older_backups_and_prints_them(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch, runner
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    # rebuild backs up to the default directory, relative to the working directory.
    monkeypatch.chdir(tmp_path)
    paths = market_csv_builder(tmp_path / "inputs")
    # The database sits beside the default backup folder, as data/output/stocky.db does.
    db_path = tmp_path / "data" / "output" / "stocky.db"
    db_path.parent.mkdir(parents=True)
    seed_consolidated(db_path)
    backup_dir = tmp_path / "data" / "output" / "backup"
    old = old_backups(backup_dir, db_path.name, 7)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--keep", "2"])

    assert result.exit_code == 0
    assert result.stdout.count("Removed old backup") == 6
    for path in old[:6]:
        assert f"Removed old backup {path.relative_to(tmp_path)}" in result.stdout
    # The newest old backup and the one this rebuild took remain.
    remaining = sorted(backup_dir.iterdir())
    assert len(remaining) == 2
    assert remaining[0] == old[6]


def test_rebuild_json_lists_the_removed_backups(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch, runner
) -> None:
    monkeypatch.chdir(tmp_path)
    paths = market_csv_builder(tmp_path / "inputs")
    # The database sits beside the default backup folder, as data/output/stocky.db does.
    db_path = tmp_path / "data" / "output" / "stocky.db"
    db_path.parent.mkdir(parents=True)
    seed_consolidated(db_path)
    old = old_backups(tmp_path / "data" / "output" / "backup", db_path.name, 7)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["removed_backups"] == [str(path.relative_to(tmp_path)) for path in old[:3]]


@pytest.mark.parametrize("keep", ["0", "-1"])
def test_rebuild_rejects_keep_below_one(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch, runner, keep
) -> None:
    monkeypatch.chdir(tmp_path)
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    before = db_path.read_bytes()
    old = old_backups(tmp_path / "data" / "output" / "backup", db_path.name, 2)

    result = runner.invoke(app, ["rebuild", *_rebuild_path_args(paths, db_path), "--keep", keep])

    assert result.exit_code == 2
    assert "Invalid value for '--keep'" in result.stderr
    assert db_path.read_bytes() == before
    assert sorted(old[0].parent.iterdir()) == old


def test_rebuild_missing_files_reports_failure(tmp_path, runner) -> None:
    missing = tmp_path / "missing.csv"

    result = runner.invoke(
        app,
        [
            "rebuild",
            "--bse-bhavcopy",
            str(missing),
            "--nse-bhavcopy",
            str(missing),
            "--zerodha-instruments",
            str(missing),
            "--db-path",
            str(tmp_path / "stocky.db"),
        ],
    )

    assert result.exit_code == 1
    assert "Required input files are missing" in result.stderr


def test_status_prints_seeded_database(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["status", "--db-path", str(db_path)], env={"COLUMNS": "200"})

    lines = {" ".join(line.replace("│", " ").split()) for line in result.stdout.splitlines()}
    assert result.exit_code == 0
    assert "Schema 0 (written before Stocky recorded a schema number)" in lines
    assert "Database overview" in result.stdout
    assert "Consolidated coverage" in result.stdout
    assert "Yahoo fields" in result.stdout
    assert "4" in result.stdout
    assert "50.0%" in result.stdout
    assert "None" in result.stdout
    assert "Yahoo NSE tickers cached" in result.stdout
    assert "Yahoo BSE tickers cached" in result.stdout


def test_status_json_prints_database_status(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["status", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["db_path"] == str(db_path)
    assert payload["consolidated_rows"] == 4
    assert payload["coverage"][0] == {"column": "isin", "populated": 4}
    assert payload["yahoo_cached_ns"] == 0
    assert payload["yahoo_cached_bo"] == 0
    assert payload["schema_version"] == 0
    assert "yahoo_cached_yq_symbols" not in payload


def test_status_prints_cached_tickers_per_exchange(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_cached_yahoo_responses(db_path, ["RELIANCE", "INFY"], suffix="NS")
    _seed_cached_yahoo_responses(db_path, ["INFY"], suffix="BO")

    result = runner.invoke(app, ["status", "--db-path", str(db_path)], env={"COLUMNS": "200"})

    lines = {" ".join(line.replace("│", " ").split()) for line in result.stdout.splitlines()}
    assert result.exit_code == 0
    assert "Yahoo NSE tickers cached 2/2 (100.0%)" in lines
    assert "Yahoo BSE tickers cached 1/2 (50.0%)" in lines


def test_status_reports_missing_database(tmp_path, runner) -> None:
    result = runner.invoke(app, ["status", "--db-path", str(tmp_path / "missing.db")])

    assert result.exit_code == 1
    assert "Database not found" in result.stderr


@pytest.mark.parametrize("json_output", [False, True])
def test_status_reports_bracketed_error_text_on_stderr(tmp_path, runner, json_output) -> None:
    db_path = tmp_path / "[/]" / "missing.db"

    result = runner.invoke(app, ["status", "--db-path", str(db_path), *(["--json"] if json_output else [])])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "[/]" in "".join(result.stderr.split())
    assert "Database not found" in result.stderr


def test_status_handles_database_without_tables(tmp_path, runner) -> None:
    db_path = tmp_path / "empty.db"
    sqlite3.connect(db_path).close()

    result = runner.invoke(app, ["status", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "Consolidated rows" in result.stdout
    assert "Yahoo tickers" in result.stdout
    assert "0/0 (n/a)" in result.stdout


def test_query_prints_hit_and_truncation(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "INFY", "--limit", "1", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "Matches for 'INFY'" in result.stdout
    assert "INE009A01021" in result.stdout
    assert "Showing 1 of 2 matches" in result.stdout


def test_query_json_prints_term_and_search_result(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "INFY", "--limit", "1", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["term"] == "INFY"
    assert payload["total"] == 2
    assert payload["matches"][0]["isin"] == "INE009A01021"


def test_query_prints_no_hit(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "MISSING", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "No matches for 'MISSING'." in result.stdout


def test_query_prints_bracketed_term_literally(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "[/]", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "No matches for '[/]'." in result.stdout


def test_query_and_lookup_print_bracketed_values_literally(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [("INE000A01010", "equity", "ACME", "ACME", "500001", "ACME [/] LTD", "ACME", "ACME", "ACME.NS", "ACME.BO")],
    )

    query = runner.invoke(app, ["query", "ACME", "--db-path", str(db_path)])
    lookup = runner.invoke(app, ["lookup", "ACME [/] LTD", "--db-path", str(db_path)])

    assert query.exit_code == 0
    assert "ACME [/] LTD" in query.stdout
    assert lookup.exit_code == 0
    assert "Equivalents for 'ACME [/] LTD'" in lookup.stdout
    assert lookup.stdout.count("ACME [/] LTD") == 2  # the title and the name row


def _renamed_database(tmp_path, market_csv_builder) -> Path:
    db_path = tmp_path / "stocky.db"
    for directory, trade_date, symbol in (("first", date(2021, 5, 3), "OLDCO"), ("second", date(2021, 5, 4), "NEWCO")):
        paths = market_csv_builder(tmp_path / directory, trade_date=trade_date, isin="INE123A01011", symbol=symbol)
        pipeline.rebuild_database(paths, db_path=db_path, backup=False)
    return db_path


def test_query_prints_a_renamed_symbol_from_earlier_builds(tmp_path, market_csv_builder, runner) -> None:
    db_path = _renamed_database(tmp_path, market_csv_builder)

    result = runner.invoke(app, ["query", "OLDCO", "--db-path", str(db_path)], terminal_width=120)

    assert result.exit_code == 0
    assert "'OLDCO' in earlier builds" in result.stdout
    assert "2021-05-04" in result.stdout
    assert "NSE symbol" in result.stdout
    assert "NEWCO" in result.stdout
    assert "No current instrument matches 'OLDCO'." in result.stdout
    assert "closest names" not in result.stdout


def test_query_json_lists_earlier_builds(tmp_path, market_csv_builder, runner) -> None:
    db_path = _renamed_database(tmp_path, market_csv_builder)

    result = runner.invoke(app, ["query", "OLDCO", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["total"] == 0
    assert payload["history"][0] == {
        "build_id": 2,
        "trade_date": "2021-05-04",
        "isin": "INE123A01011",
        "column_name": "nse_symbol",
        "old_value": "OLDCO",
        "new_value": "NEWCO",
    }


def test_query_prints_fuzzy_hint(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "RELIANC INDUSTRES", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "No direct matches; showing closest names." in result.stdout
    assert "RELIANCE" in result.stdout
    assert "INDUSTRIES" in result.stdout


def test_lookup_prints_single_match_equivalents(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["lookup", "500325", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "Equivalents for '500325'" in result.stdout
    for value in ("INE002A01018", "equity", "RELIANCE", "500325", "RELIANCE INDUSTRIES"):
        assert value in result.stdout
    for value in ("Zerodha NSE", "Zerodha BSE", "Yahoo NSE", "RELIANCE.NS", "Yahoo BSE", "RELIANCE.BO"):
        assert value in result.stdout


def test_lookup_json_prints_single_match(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["lookup", "500325", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["isin"] == "INE002A01018"
    assert payload["zd_bo"] == "RELIANCE"
    assert payload["yq_ns"] == "RELIANCE.NS"
    assert payload["bse_sc_code"] == "500325"


def test_lookup_reports_no_exact_match(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["lookup", "RELIANC", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert "No instrument matches 'RELIANC' exactly." in result.stderr
    assert "Try 'stocky query RELIANC' for a fuzzy" in result.stderr


@pytest.mark.parametrize("json_output", [False, True])
def test_lookup_reports_bracketed_identifier_on_stderr(tmp_path, seed_consolidated, runner, json_output) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["lookup", "[/]", "--db-path", str(db_path), *(["--json"] if json_output else [])])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "No instrument matches '[/]' exactly." in result.stderr
    assert "Try 'stocky query '[/]'' for a fuzzy search." in result.stderr


def test_lookup_quotes_multi_word_identifier_in_query_hint(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["lookup", "RELIANC INDUSTRIES", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert "stocky query 'RELIANC INDUSTRIES'" in result.stderr


def test_lookup_prints_multiple_match_hint(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [
            ("INE001", "equity", "ONE", None, None, "FIRST LTD", "SHARED", None, None, None),
            ("INE002", "equity", "SHARED", None, None, "SECOND LTD", "TWO", None, None, None),
        ],
    )

    result = runner.invoke(app, ["lookup", "SHARED", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "INE001" in result.stdout
    assert "INE002" in result.stdout
    assert "Multiple instruments match; refine the identifier." in result.stdout


def test_lookup_limit_controls_ambiguous_candidates(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    rows = [
        (
            f"INE{index:06d}01016",
            "equity",
            None,
            None,
            str(500000 + index),
            "MIRAE ASSET MUTUAL FUND",
            f"FUND{index}",
            None,
            None,
            None,
        )
        for index in range(21)
    ]
    seed_consolidated(db_path, rows)

    default = runner.invoke(app, ["lookup", "MIRAE ASSET MUTUAL FUND", "--db-path", str(db_path)])
    raised = runner.invoke(app, ["lookup", "MIRAE ASSET MUTUAL FUND", "--limit", "25", "--db-path", str(db_path)])

    assert default.exit_code == 0
    assert "Showing 20 of 21 matches" in default.stdout
    assert raised.exit_code == 0
    assert "Showing 20 of 21" not in raised.stdout
    assert raised.stdout.count("FUND") >= 21


def test_explore_searches_selects_and_reprompts(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(
        app,
        ["explore", "--db-path", str(db_path)],
        input="INFY\n3\n1\nRELIANC INDUSTRES\n\n\n",
    )

    assert result.exit_code == 0
    assert "#" in result.stdout
    assert "Enter a number between 1 and 2." in result.stdout
    assert "Equivalents for 'INFY'" in result.stdout
    assert "No direct matches; showing closest names." in result.stdout
    assert "RELIANCE" in result.stdout
    assert "Bye." in result.stdout


def test_explore_json_prints_search_and_selection_documents(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(
        app,
        ["explore", "--db-path", str(db_path), "--json"],
        input="INFY\n1\n\n",
    )

    # CliRunner echoes piped input to stdout; a real terminal echoes it itself, so skip to each document start.
    decoder = json.JSONDecoder()
    documents = []
    position = result.stdout.find("{")
    while position != -1:
        document, position = decoder.raw_decode(result.stdout, position)
        documents.append(document)
        position = result.stdout.find("{", position)

    assert result.exit_code == 0
    assert documents[0]["term"] == "INFY"
    assert documents[0]["total"] == 2
    assert documents[1]["isin"] == "INE009A01021"


def test_explore_missing_database_exits(tmp_path, runner) -> None:
    result = runner.invoke(app, ["explore", "--db-path", str(tmp_path / "missing.db")])

    assert result.exit_code == 1
    assert "Database not found" in result.stderr


def test_explore_exits_when_consolidated_table_is_missing(tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    _save_responses(db_path, {})

    result = runner.invoke(app, ["explore", "--db-path", str(db_path)], input="INFY\n")

    assert result.exit_code == 1
    assert "does not exist" in result.stderr
    assert result.stdout.count("Search (blank to quit)") == 1


def test_explore_rejects_invalid_limit_before_prompting(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["explore", "--limit", "0", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert "Limit must be at least 1." in result.stderr
    assert "Search" not in result.stdout


def test_query_rejects_invalid_limit(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = runner.invoke(app, ["query", "INFY", "--limit", "0", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert "Limit must be at least 1" in result.stderr


def test_yahoo_update_passes_options_and_prints_progress(tmp_path, monkeypatch, runner) -> None:
    db_path = tmp_path / "stocky.db"
    calls = []

    class FakeManager:
        def __init__(self, selected_db_path) -> None:
            calls.append(("init", selected_db_path))

        def update_data(self, **options):
            calls.append(("update", options.copy()))
            options["progress"](50, 60, 48, 2)
            return YahooUpdateResult(processed=60, written=58, skipped=2, dry_run=False, pruned=4)

    monkeypatch.setattr(cli, "YahooDataManager", FakeManager)

    result = runner.invoke(
        app,
        [
            "yahoo",
            "update",
            "--exchange",
            "NSE",
            "--db-path",
            str(db_path),
            "--limit",
            "60",
            "--missing-only",
            "--symbols",
            "RELIANCE.NS, INFY",
            "--stale-days",
            "90",
        ],
    )

    assert result.exit_code == 0
    assert calls[0] == ("init", db_path)
    assert calls[1][1] | {"progress": None} == {
        "exchange": "NSE",
        "dry_run": False,
        "limit": 60,
        "missing_only": True,
        "symbols": ["RELIANCE.NS", "INFY"],
        "stale_days": 90.0,
        "progress": None,
    }
    assert callable(calls[1][1]["progress"])
    assert "50/60 processed; 48 written; 2 skipped" in result.stderr
    assert "50/60 processed" not in result.stdout
    assert "Processed 60; wrote 58; skipped 2; pruned 4; dry_run=False." in result.stdout


def test_yahoo_update_no_longer_accepts_key(tmp_path, runner) -> None:
    result = runner.invoke(app, ["yahoo", "update", "--key", "zd_symbol", "--db-path", str(tmp_path / "stocky.db")])

    assert result.exit_code == 2
    assert "No such option" in result.output


def test_yahoo_update_throttles_plain_progress_lines(tmp_path, monkeypatch, runner) -> None:
    db_path = tmp_path / "stocky.db"

    class FakeManager:
        def __init__(self, selected_db_path) -> None:
            assert selected_db_path == db_path

        def update_data(self, **options):
            for index in range(1, 52):
                options["progress"](index, 51, index, 0)
            return YahooUpdateResult(processed=51, written=51, skipped=0, dry_run=False)

    monkeypatch.setattr(cli, "YahooDataManager", FakeManager)

    result = runner.invoke(app, ["yahoo", "update", "--db-path", str(db_path)])

    lines = [line for line in result.stderr.splitlines() if line.strip()]

    assert result.exit_code == 0
    assert lines == [
        "50/51 processed; 50 written; 0 skipped",
        "51/51 processed; 51 written; 0 skipped",
    ]


def test_yahoo_update_json_emits_progress_events_on_stderr(tmp_path, monkeypatch, runner) -> None:
    db_path = tmp_path / "stocky.db"

    class FakeManager:
        def __init__(self, selected_db_path) -> None:
            assert selected_db_path == db_path

        def update_data(self, **options):
            options["progress"](1, 2, 1, 0)
            options["progress"](2, 2, 1, 1)
            return YahooUpdateResult(processed=2, written=1, skipped=1, dry_run=False, pruned=3)

    monkeypatch.setattr(cli, "YahooDataManager", FakeManager)

    result = runner.invoke(app, ["yahoo", "update", "--db-path", str(db_path), "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "processed": 2,
        "written": 1,
        "skipped": 1,
        "dry_run": False,
        "pruned": 3,
        "warnings": [],
    }
    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    assert events == [
        {"event": "progress", "processed": 1, "total": 2, "written": 1, "skipped": 0},
        {"event": "progress", "processed": 2, "total": 2, "written": 1, "skipped": 1},
    ]
    assert "2/2 processed" not in result.stdout


@pytest.mark.parametrize("dry_run", [True, False])
def test_yahoo_update_reports_pruned_orphans_in_text_and_json(
    dry_run, tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_cached_yahoo_responses(db_path, ["INFY", "DELISTED", "MERGED"])
    _use_fake_yahooquery(monkeypatch)
    args = ["yahoo", "update", "--exchange", "NSE", "--symbols", "RELIANCE", "--db-path", str(db_path)]
    if dry_run:
        args.append("--dry-run")

    text = runner.invoke(app, args)

    assert text.exit_code == 0
    if dry_run:
        assert "Processed 1; wrote 0; skipped 0; pruned 2; dry_run=True." in text.stdout
    else:
        assert "Processed 1; wrote 1; skipped 0; pruned 2; dry_run=False." in text.stdout

    # A dry run leaves both orphans for the JSON run to count again; a real run has removed them.
    as_json = runner.invoke(app, [*args, "--json"])

    assert as_json.exit_code == 0
    assert json.loads(as_json.stdout)["pruned"] == (2 if dry_run else 0)


def test_yahoo_update_prints_a_failed_prune_as_a_warning_and_succeeds(
    tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _use_fake_yahooquery(monkeypatch)

    def locked(db_path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("stocky.yahoo.prune_orphan_yahoo_responses", locked)
    args = ["yahoo", "update", "--exchange", "NSE", "--symbols", "RELIANCE", "--db-path", str(db_path)]

    text = runner.invoke(app, args)
    as_json = runner.invoke(app, [*args, "--json"])

    assert text.exit_code == 0 and as_json.exit_code == 0
    assert "Processed 1; wrote 1; skipped 0; pruned 0; dry_run=False." in text.stdout
    warning = "removing the responses of tickers no longer in consolidated failed: database is locked"
    assert warning in " ".join(text.stderr.split())
    assert warning in json.loads(as_json.stdout)["warnings"][0]


def test_yahoo_update_reports_missing_database(tmp_path, runner) -> None:
    result = runner.invoke(app, ["yahoo", "update", "--db-path", str(tmp_path / "missing.db")])

    message = " ".join(result.stderr.split())

    assert result.exit_code == 1
    assert "Database not found" in message
    assert "Run 'stocky rebuild' first." in message
    assert result.stdout == ""


def test_yahoo_update_json_reports_missing_database_as_an_event(tmp_path, runner) -> None:
    result = runner.invoke(app, ["yahoo", "update", "--db-path", str(tmp_path / "missing.db"), "--json"])

    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]

    assert result.exit_code == 1
    assert result.stdout == ""
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "Run 'stocky rebuild' first." in events[0]["message"]


def test_yahoo_import_cache_skips_bad_file(tmp_path, runner) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "GOOD.NS.json").write_text(
        '{"GOOD.NS": {"quoteType": {"quoteType": "EQUITY", "longName": "Good Ltd"}}}', encoding="utf-8"
    )
    (cache_dir / "BAD.NS.json").write_text("not json", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "yahoo",
            "import-cache",
            "--cache-dir",
            str(cache_dir),
            "--db-path",
            str(tmp_path / "stocky.db"),
        ],
    )

    assert result.exit_code == 0
    assert "Imported 1; skipped 1." in result.stdout


@pytest.mark.parametrize("json_output", [False, True])
def test_yahoo_import_cache_fails_when_cache_dir_is_missing(tmp_path, runner, json_output) -> None:
    db_path = tmp_path / "stocky.db"
    cache_dir = tmp_path / "missing"

    result = runner.invoke(
        app,
        [
            "yahoo",
            "import-cache",
            "--cache-dir",
            str(cache_dir),
            "--db-path",
            str(db_path),
            *(["--json"] if json_output else []),
        ],
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Yahoo JSON cache directory not found" in " ".join(result.stderr.split())
    assert not db_path.exists()


def test_yahoo_import_cache_json_prints_result(tmp_path, runner) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "GOOD.NS.json").write_text(
        '{"GOOD.NS": {"quoteType": {"quoteType": "EQUITY", "longName": "Good Ltd"}}}', encoding="utf-8"
    )
    (cache_dir / "BAD.NS.json").write_text("not json", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "yahoo",
            "import-cache",
            "--cache-dir",
            str(cache_dir),
            "--db-path",
            str(tmp_path / "stocky.db"),
            "--json",
        ],
    )

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload == {"imported": 1, "skipped": 1}


def test_interactive_searches_once_then_quits(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="5\nINFY\n\n6\n")

    assert result.exit_code == 0
    assert "Matches for 'INFY'" in result.stdout
    assert "Equivalents" not in result.stdout
    assert result.stdout.count("Choose an option") == 2


def test_interactive_search_shows_tickers_for_a_selected_row(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="5\nINFY\n2\n6\n")

    assert result.exit_code == 0
    assert "Matches for 'INFY'" in result.stdout
    assert "Zerodha NSE" in result.stdout
    assert "INFYBEES" in result.stdout
    assert result.stdout.count("Choose an option") == 2


def test_interactive_search_shows_tickers_for_a_single_match(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="5\n500325\n6\n")

    assert result.exit_code == 0
    assert "Equivalents for '500325'" in result.stdout
    assert "RELIANCE.NS" in result.stdout
    assert "RELIANCE.BO" in result.stdout
    assert result.stdout.count("Choose an option") == 2


def test_interactive_reports_yahoo_update_errors_and_keeps_going(
    tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path, [("INE001", "equity", None, None, None, None, None, None, "", "")])
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nBSE\n\n\nn\n\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "No BSE tickers found in yq_bo" in error
    assert "Run 'stocky rebuild' first." in error
    assert result.stdout.count("Choose an option") == 2


def test_interactive_reports_missing_yahoo_cache_dir_and_keeps_going(tmp_path, monkeypatch, runner) -> None:
    db_path = tmp_path / "stocky.db"
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(cli, "DEFAULT_YAHOO_JSON_CACHE_DIR", tmp_path / "missing")

    result = runner.invoke(app, ["interactive"], input="3\n6\n")

    assert result.exit_code == 0
    assert "Yahoo JSON cache directory not found" in " ".join(result.stderr.split())
    assert "Imported" not in result.stdout
    assert result.stdout.count("Choose an option") == 2
    assert not db_path.exists()


def test_interactive_rebuild_previews_and_writes_database(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "Available bhavcopy pairs" in message
    assert "2021-05-03" in message
    assert paths.bse.name in message
    assert paths.nse.name in message
    assert "Rebuild preview" in message
    assert str(paths.zerodha) in message
    assert "Rebuild summary" in message
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM consolidated").fetchone()[0] == 1
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_prints_a_warning_raised_during_the_write(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "data" / "output" / "stocky.db"
    db_path.parent.mkdir(parents=True)
    seed_consolidated(db_path)
    _use_interactive_defaults(monkeypatch, paths, db_path)
    monkeypatch.chdir(tmp_path)
    old_backups(tmp_path / "data" / "output" / "backup", db_path.name, 7)

    def refuse(*args, **kwargs):
        raise PermissionError("backup folder is read-only")

    monkeypatch.setattr(pipeline, "prune_backups", refuse)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    assert result.exit_code == 0
    message = " ".join(result.stdout.split())
    assert "Rebuild failed" not in message
    assert "Warning: The rebuild was written, but removing old backups in data/output/backup failed:" in message


def test_interactive_rebuild_keeps_five_backups(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    # The database sits beside the default backup folder, as data/output/stocky.db does.
    db_path = tmp_path / "data" / "output" / "stocky.db"
    db_path.parent.mkdir(parents=True)
    seed_consolidated(db_path)
    _use_interactive_defaults(monkeypatch, paths, db_path)
    monkeypatch.chdir(tmp_path)
    backup_dir = tmp_path / "data" / "output" / "backup"
    old = old_backups(backup_dir, db_path.name, 7)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    assert result.exit_code == 0
    message = " ".join(result.stdout.split())
    for path in old[:3]:
        assert f"Removed old backup {path.relative_to(tmp_path)}" in message
    remaining = sorted(backup_dir.iterdir())
    assert len(remaining) == 5
    assert remaining[:4] == old[3:]


def test_interactive_rebuild_keeps_sgb_rows_when_the_current_table_has_them(
    sgb_cli_paths, tmp_path, monkeypatch, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    initial = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(sgb_cli_paths, db_path), "--include-sgb", "--no-backup"]
    )
    assert initial.exit_code == 0
    _use_interactive_defaults(monkeypatch, sgb_cli_paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "Include sovereign gold bonds (needs UDiFF bhavcopies)? [Y/n]" in message
    assert "Rebuild summary" in message
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin, ins_type FROM consolidated ORDER BY isin").fetchall() == [
            ("IN0020200286", "sgb"),
            ("INF204KB14I2", "etf"),
        ]


def test_interactive_rebuild_shows_the_sgb_rows_an_opt_out_would_drop(
    sgb_cli_paths, tmp_path, monkeypatch, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    initial = runner.invoke(
        app, ["rebuild", *_rebuild_path_args(sgb_cli_paths, db_path), "--include-sgb", "--no-backup"]
    )
    assert initial.exit_code == 0
    before = db_path.read_bytes()
    _use_interactive_defaults(monkeypatch, sgb_cli_paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\nn\nn\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "│ Removed │ 1 │" in message
    assert "│ removed │ IN0020200286 │ SGBN28VIII │" in message
    assert db_path.read_bytes() == before


def test_interactive_rebuild_offers_sgb_off_by_default_without_sgb_rows(
    sgb_cli_paths, tmp_path, monkeypatch, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, sgb_cli_paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "Include sovereign gold bonds (needs UDiFF bhavcopies)? [y/N]" in message
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin, ins_type FROM consolidated").fetchall() == [("INF204KB14I2", "etf")]


def test_interactive_rebuild_reports_sgb_on_legacy_files(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\ny\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Cannot rebuild: --include-sgb needs UDiFF bhavcopies" in error
    assert not db_path.exists()
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_reports_an_unreadable_database(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    db_path.write_text("not a database", encoding="utf-8")
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Cannot rebuild: file is not a database" in error
    assert db_path.read_text(encoding="utf-8") == "not a database"
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_reports_empty_input_directory(tmp_path, monkeypatch, runner) -> None:
    empty_dir = tmp_path / "inputs"
    empty_dir.mkdir()
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_BHAVCOPY_DIR", empty_dir)
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "stocky.db")

    result = runner.invoke(app, ["interactive"], input="1\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert f"No BSE/NSE bhavcopy pairs found in {empty_dir}" in error
    assert "Download the bhavcopy files into that directory first." in error
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_reports_malformed_source_file(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    paths.bse.write_text("UNKNOWN,OTHER\nvalue,other\n", encoding="utf-8")
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\n6\n")

    message = " ".join(result.stdout.split())
    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Cannot rebuild: BSE bhavcopy is missing required columns" in error
    assert str(paths.bse) in error
    assert "Rebuild preview" not in message
    assert not db_path.exists()
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_reports_date_without_a_pair(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n2021-05-04\n6\n")

    message = " ".join(result.stdout.split())
    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert f"No BSE/NSE bhavcopy pair for 2021-05-04 in {paths.bse.parent}" in error
    assert "Pick a listed row or download that day's files." in error
    assert "Rebuild preview" not in message
    assert not db_path.exists()
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_rejects_out_of_range_row(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n4\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter a number between 1 and 1." in error
    assert not db_path.exists()


def test_interactive_rebuild_rejects_unparseable_selection(tmp_path, market_csv_builder, monkeypatch, runner) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\nlatest\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter a row number or a date like 2026-09-19." in error
    assert not db_path.exists()


def test_interactive_rebuild_asks_again_before_writing_older_inputs(
    tmp_path, market_csv_builder, monkeypatch, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    newer = market_csv_builder(tmp_path / "newer", trade_date=date(2021, 9, 30))
    assert runner.invoke(app, ["rebuild", *_rebuild_path_args(newer, db_path), "--no-backup"]).exit_code == 0
    before = db_path.read_bytes()
    older = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    _use_interactive_defaults(monkeypatch, older, db_path)

    declined = runner.invoke(app, ["interactive"], input="1\n1\n\n\n6\n")

    message = " ".join(declined.stdout.split())
    assert declined.exit_code == 0
    assert "Warning: These bhavcopies are from 2021-05-03, older than the 2021-09-30 bhavcopies" in message
    assert "Rebuild from these older files anyway? [y/N]" in message
    assert "Rebuild summary" not in message
    assert db_path.read_bytes() == before

    accepted = runner.invoke(app, ["interactive"], input="1\n1\n\ny\n6\n")

    assert accepted.exit_code == 0
    assert "Rebuild summary" in " ".join(accepted.stdout.split())
    with sqlite3.connect(db_path) as con:
        assert con.execute(
            "SELECT trade_date FROM provenance_sources WHERE role = 'bse_bhavcopy' ORDER BY build_id DESC LIMIT 1"
        ).fetchone() == ("2021-05-03",)


def test_interactive_rebuild_declined_leaves_database_untouched(
    tmp_path, market_csv_builder, monkeypatch, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n1\n\nn\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "Rebuild preview" in message
    assert "Rebuild summary" not in message
    assert not db_path.exists()
    assert result.stdout.count("Choose an option") == 2


def test_interactive_rebuild_accepts_a_date_with_an_unzipped_nse_file(
    tmp_path, market_csv_builder, monkeypatch, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2026, 7, 17))
    unzipped_nse = paths.nse.with_suffix("")
    paths.nse.rename(unzipped_nse)
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n2026-07-17\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert str(unzipped_nse) in message
    assert "Rebuild summary" in message
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM consolidated").fetchone()[0] == 1


def test_interactive_rebuild_accepts_a_date_below_the_listed_rows(
    tmp_path, market_csv_builder, monkeypatch, runner
) -> None:
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    for day in range(1, 11):
        newer = date(2021, 6, day)
        (paths.bse.parent / bse_filename_for_date(newer)).write_text("", encoding="utf-8")
        (paths.bse.parent / nse_filename_for_date(newer)).write_text("", encoding="utf-8")
    db_path = tmp_path / "stocky.db"
    _use_interactive_defaults(monkeypatch, paths, db_path)

    result = runner.invoke(app, ["interactive"], input="1\n2021-05-03\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "... and 1 more" in message
    assert str(paths.bse) in message
    assert "Rebuild summary" in message
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM consolidated").fetchone()[0] == 1


def test_interactive_yahoo_update_prompts_and_reports_progress(
    tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)
    _use_fake_yahooquery(monkeypatch)

    result = runner.invoke(app, ["interactive"], input="2\nnse\n\n2\nn\n\ny\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "2 tickers to fetch from Yahoo Finance (NSE, yq_ns)." in message
    assert "Processed 2; wrote 2; skipped 0." in message
    assert "2/2 processed; 2 written; 0 skipped" in result.stderr
    assert result.stdout.count("Choose an option") == 2


def test_interactive_yahoo_update_passes_symbols_and_stale_days(tmp_path, monkeypatch, runner) -> None:
    calls = []

    class FakeManager:
        def __init__(self, selected_db_path) -> None:
            pass

        def update_data(self, **options):
            calls.append({key: value for key, value in options.items() if key != "progress"})
            return YahooUpdateResult(processed=2, written=2, skipped=0, dry_run=bool(options.get("dry_run")))

    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "YahooDataManager", FakeManager)

    result = runner.invoke(app, ["interactive"], input="2\nNSE\nRELIANCE.NS, INFY\n\nn\n30\ny\n6\n")

    assert result.exit_code == 0
    request = {
        "exchange": "NSE",
        "limit": None,
        "missing_only": False,
        "symbols": ["RELIANCE.NS", "INFY"],
        "stale_days": 30.0,
    }
    assert calls == [request | {"dry_run": True}, request]


def test_interactive_yahoo_update_stops_when_no_ticker_is_stale(
    tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_cached_yahoo_responses(db_path, ["RELIANCE", "INFY", "20MICRONS", "INFYBEES"])
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nBSE\n\n\nn\n7\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "0 tickers to fetch from Yahoo Finance (BSE, yq_bo)." in message
    assert "Nothing to fetch; every ticker was fetched in the last 7 days." in message
    assert "Start the update?" not in message


@pytest.mark.parametrize("stale_days", ["-1", "soon", "nan"])
def test_interactive_yahoo_update_rejects_invalid_stale_days(
    stale_days, tmp_path, monkeypatch, seed_consolidated, runner
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input=f"2\nBSE\n\n\nn\n{stale_days}\n6\n")

    message = " ".join(result.stdout.split())
    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter a number of days of 0 or more, or leave blank for any age." in error
    assert "tickers to fetch from Yahoo Finance" not in message
    assert result.stdout.count("Choose an option") == 2


def test_interactive_yahoo_update_rejects_unknown_exchange(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nNYSE\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter one of BSE, NSE." in error
    assert result.stdout.count("Choose an option") == 2


def test_interactive_yahoo_update_rejects_non_numeric_limit(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nBSE\n\nmany\n6\n")

    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter a positive number, or leave blank for all." in error


def test_interactive_yahoo_update_stops_when_nothing_to_fetch(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_cached_yahoo_responses(db_path, ["RELIANCE", "INFY", "20MICRONS", "INFYBEES"])
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nBSE\n\n\ny\n\n6\n")

    message = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "0 tickers to fetch from Yahoo Finance (BSE, yq_bo)." in message
    assert "Nothing to fetch; every ticker already has Yahoo fields stored." in message
    assert "Start the update?" not in message
    assert result.stdout.count("Choose an option") == 2


def test_interactive_yahoo_update_rejects_zero_limit(tmp_path, monkeypatch, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", db_path)

    result = runner.invoke(app, ["interactive"], input="2\nBSE\n\n0\n6\n")

    message = " ".join(result.stdout.split())
    error = " ".join(result.stderr.split())

    assert result.exit_code == 0
    assert "Enter a positive number, or leave blank for all." in error
    assert "tickers to fetch from Yahoo Finance" not in message
    assert result.stdout.count("Choose an option") == 2


@pytest.mark.parametrize("arguments", [["version"], ["--version"]])
def test_version_commands_print_package_version(arguments, runner) -> None:
    result = runner.invoke(app, arguments)

    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_importing_cli_does_not_import_pandas() -> None:
    # A fresh interpreter, so modules other tests imported cannot hide a module-level pandas import.
    result = subprocess.run(
        [sys.executable, "-c", "import sys, stocky.cli; print('pandas' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "False"


def test_main_calls_app(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(cli, "app", lambda: called.append(True))

    cli.main()

    assert called == [True]


def test_parse_date_accepts_none_and_iso_date() -> None:
    assert cli._parse_date(None) is None
    assert cli._parse_date("2026-09-20") == date(2026, 9, 20)


def test_parse_date_rejects_invalid_date() -> None:
    with pytest.raises(typer.BadParameter, match="ISO date format"):
        cli._parse_date("20-09-2026")


@pytest.mark.parametrize(
    ("num_bytes", "expected"),
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KB"), (1024**5, "1024.0 TB")],
)
def test_format_size(num_bytes, expected) -> None:
    assert cli._format_size(num_bytes) == expected


@pytest.mark.parametrize(
    ("part", "whole", "expected"),
    [(0, 0, "n/a"), (0, 4, "0.0%"), (1, 4, "25.0%")],
)
def test_format_percent(part, whole, expected) -> None:
    assert cli._format_percent(part, whole) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "None"), ("", "None"), ("2026-09-20T12:34:56.123+00:00", "2026-09-20 12:34:56")],
)
def test_format_timestamp(value, expected) -> None:
    assert cli._format_timestamp(value) == expected


def _seed_yahoo_payloads(db_path, payloads) -> None:
    _save_responses(
        db_path,
        {
            ticker: {
                ticker: {
                    "quoteType": {"quoteType": "EQUITY", "longName": name},
                    "price": {
                        "currency": "INR",
                        "marketCap": market_cap,
                        "regularMarketPrice": 100.0,
                        "regularMarketTime": "2026-10-21 15:30:00",
                    },
                    "assetProfile": {"sector": sector, "industry": "Testing"},
                }
            }
            for ticker, (name, market_cap, sector) in payloads.items()
        },
    )


def _seed_enrichable_db(tmp_path, seed_consolidated):
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_yahoo_payloads(
        db_path,
        {
            "RELIANCE.NS": ("Reliance Industries Limited", 1_348_695 * 10_000_000, "Energy"),
            "RELIANCE.BO": ("Reliance Industries Limited", 1_182_543 * 10_000_000, "Energy"),
            "INFY.NS": ("Infosys Limited", 574_958 * 10_000_000, "Technology"),
        },
    )
    return db_path


def test_screen_prints_listings_largest_market_cap_first(tmp_path, seed_consolidated, runner, monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(
        app, ["screen", "--market-cap-gt", "500000", "--exchange", "NSE", "--limit", "1", "--db-path", str(db_path)]
    )

    assert result.exit_code == 0
    assert "Screen results" in result.stdout
    assert "RELIANCE.NS" in result.stdout
    assert "1,348,695" in result.stdout
    assert "RELIANCE.BO" not in result.stdout
    assert "Showing 1 of 2 matches" in result.stdout


@pytest.mark.parametrize("columns", ["80", "119"])
def test_screen_keeps_key_fields_whole_below_120_columns(
    tmp_path, seed_consolidated, runner, monkeypatch, columns
) -> None:
    monkeypatch.setenv("COLUMNS", columns)
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["screen", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "…" not in result.stdout
    assert result.stdout.splitlines() == [
        "                    Screen results",
        "Ticker       ISIN          Market cap (Cr)  Quote date",
        "RELIANCE.NS  INE002A01018        1,348,695  2026-10-21",
        "  Reliance Industries Limited · Price 100 · P/E - · Sector Energy",
        "RELIANCE.BO  INE002A01018        1,182,543  2026-10-21",
        "  Reliance Industries Limited · Price 100 · P/E - · Sector Energy",
        "INFY.NS      INE009A01021          574,958  2026-10-21",
        "  Infosys Limited · Price 100 · P/E - · Sector Technology",
    ]


def test_screen_continuation_lines_break_between_fields() -> None:
    fields = ("Bharti Airtel Limited", "Price 1,891.70", "P/E 39.54", "Sector Communication Services")
    long_name = "Nippon Life India Asset Management Ltd. - Nippon India Mutual Fund - Nippon India Nifty Pharma ETF"

    assert cli._pack_fields(fields, 78) == [
        "Bharti Airtel Limited · Price 1,891.70 · P/E 39.54",
        "Sector Communication Services",
    ]
    assert cli._pack_fields((long_name, "Price 26.16"), 78) == [
        "Nippon Life India Asset Management Ltd. - Nippon India Mutual Fund - Nippon",
        "India Nifty Pharma ETF · Price 26.16",
    ]


def test_screen_switches_to_the_wide_table_at_120_columns(tmp_path, seed_consolidated, runner, monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["screen", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "┃ Name" in result.stdout and "┃ Sector" in result.stdout
    assert "…" not in result.stdout


def test_screen_keeps_the_wide_table_at_200_columns(tmp_path, seed_consolidated, runner, monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["screen", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert [line.rstrip() for line in result.stdout.splitlines()] == [
        "                                                    Screen results",
        "┏━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━┓",
        "┃ Ticker      ┃ ISIN         ┃ Name                        ┃ Market cap (Cr) ┃ Price ┃ P/E ┃ Sector     ┃ Quote date ┃",
        "┡━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━┩",
        "│ RELIANCE.NS │ INE002A01018 │ Reliance Industries Limited │       1,348,695 │   100 │   - │ Energy     │ 2026-10-21 │",
        "│ RELIANCE.BO │ INE002A01018 │ Reliance Industries Limited │       1,182,543 │   100 │   - │ Energy     │ 2026-10-21 │",
        "│ INFY.NS     │ INE009A01021 │ Infosys Limited             │         574,958 │   100 │   - │ Technology │ 2026-10-21 │",
        "└─────────────┴──────────────┴─────────────────────────────┴─────────────────┴───────┴─────┴────────────┴────────────┘",
    ]


def test_screen_json_prints_total_and_records(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["screen", "--sector", "tech", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert payload["total"] == 1
    assert payload["rows"][0]["yahoo_ticker"] == "INFY.NS"
    assert payload["rows"][0]["exchange"] == "NSE"
    assert payload["rows"][0]["sector"] == "Technology"


def test_screen_reports_no_match_and_rejects_an_unknown_exchange(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["screen", "--market-cap-lt", "1", "--db-path", str(db_path)])
    assert result.exit_code == 0
    assert "No listings match the screen." in result.stdout

    result = runner.invoke(app, ["screen", "--exchange", "MCX", "--db-path", str(db_path)])
    assert result.exit_code == 1
    assert "Unsupported exchange: MCX" in result.stderr


def test_yahoo_fields_prints_one_table_per_exchange(tmp_path, seed_consolidated, runner, monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["yahoo", "fields", "INFY", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert "INFY.NS (NSE, INE009A01021)" in result.stdout
    assert "574,958 Cr" in result.stdout
    assert "INFY.BO (BSE, INE009A01021)" in result.stdout
    assert "No Yahoo fields are stored for this ticker." in result.stdout


def test_yahoo_fields_json_prints_records(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["yahoo", "fields", "RELIANCE.BO", "--db-path", str(db_path), "--json"])

    payload = json.loads(result.stdout)
    assert result.exit_code == 0
    assert [(record["yahoo_ticker"], record["market_cap"]) for record in payload] == [
        ("RELIANCE.BO", 1_182_543 * 10_000_000),
        ("RELIANCE.NS", 1_348_695 * 10_000_000),
    ]


def test_yahoo_fields_reports_no_exact_match(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["yahoo", "fields", "RELIANC", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert "No instrument with a Yahoo ticker matches 'RELIANC' exactly." in result.stderr


def test_yahoo_enriched_writes_the_view_to_a_file(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)
    output = tmp_path / "out" / "enriched.json"

    result = runner.invoke(
        app, ["yahoo", "enriched", "--output", str(output), "--exchange", "BSE", "--db-path", str(db_path)]
    )

    assert result.exit_code == 0
    assert "Wrote 2 enriched rows" in result.stdout
    records = json.loads(output.read_text(encoding="utf-8"))
    assert [(record["yahoo_ticker"], record["yahoo_status"]) for record in records] == [
        ("RELIANCE.BO", "ok"),
        ("INFY.BO", "missing"),
    ]


def test_yahoo_enriched_writes_csv_to_stdout(tmp_path, seed_consolidated, runner) -> None:
    db_path = _seed_enrichable_db(tmp_path, seed_consolidated)

    result = runner.invoke(app, ["yahoo", "enriched", "--format", "csv", "--db-path", str(db_path)])

    assert result.exit_code == 0
    assert result.stdout.splitlines()[0].startswith("isin,exchange,yahoo_ticker,")
    assert len(result.stdout.splitlines()) == 5


@pytest.mark.parametrize(
    ("rupees", "shown"),
    [(None, "-"), (2_100_635, "0.21"), (25 * 10_000_000 + 5_000_000, "25.50"), (1_348_695 * 10_000_000, "1,348,695")],
)
def test_format_crore_keeps_the_fraction_of_small_market_caps(rupees, shown) -> None:
    assert cli._format_crore(rupees) == shown


def _write_cli_mf_files(directory):
    mf_path = directory / "mf.csv"
    mf_path.write_text(
        "tradingsymbol,name,amc,scheme_type,plan,dividend_type\n"
        "INF179K01KG8,HDFC Liquid Fund - Direct Plan,HDFCMutualFund_MF,Debt,direct,growth\n"
        "INF179K01WT6,HDFC Liquid Fund,HDFCMutualFund_MF,Debt,regular,payout\n"
        "INF209K01YN0,Aditya Birla Sun Life Tax Relief 96,ABSLMutualFund_MF,Equity,regular,growth\n",
        encoding="utf-8",
    )
    amfi_path = directory / "NAVAll.txt"
    amfi_path.write_text(
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date\n"
        "100001;INF179K01KG8;INF179K01WT6;HDFC Liquid Fund;Direct;Growth;100;18-Oct-2026\n"
        "100002;INF179K01WT6;-;Other Fund;Regular;Payout;100;18-Oct-2026\n",
        encoding="utf-8",
    )
    return mf_path, amfi_path


def test_mf_import_reports_amfi_counts_and_ambiguous_isins(tmp_path, runner) -> None:
    mf_path, amfi_path = _write_cli_mf_files(tmp_path)

    result = runner.invoke(
        app,
        [
            "mf",
            "import",
            "--mf-instruments",
            str(mf_path),
            "--amfi",
            str(amfi_path),
            "--db-path",
            str(tmp_path / "x.db"),
        ],
    )

    assert result.exit_code == 0
    assert "Imported 3 mutual funds" in result.stdout
    assert "Rows with an AMFI code: 1" in result.stdout
    assert "Ambiguous ISINs: 1" in result.stdout
    assert "INF179K01WT6" in result.stdout


def test_mf_import_lists_at_most_ten_ambiguous_isins(tmp_path, runner) -> None:
    mf_path, amfi_path = _write_cli_mf_files(tmp_path)
    isins = [f"INF{i:09d}" for i in range(12)]
    mf_path.write_text(
        "tradingsymbol,name,amc,scheme_type,plan,dividend_type\n"
        + "".join(f"{isin},Fund,AMC,Debt,direct,growth\n" for isin in isins),
        encoding="utf-8",
    )
    amfi_path.write_text(
        "".join(f"{code};{isin};;Fund;Direct;Growth;100;18-Oct-2026\n" for isin in isins for code in (100001, 100002)),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "mf",
            "import",
            "--mf-instruments",
            str(mf_path),
            "--amfi",
            str(amfi_path),
            "--db-path",
            str(tmp_path / "x.db"),
        ],
    )

    assert result.exit_code == 0
    assert "Rows with an AMFI code: 0" in result.stdout
    assert "Ambiguous ISINs: 12" in result.stdout
    assert all(isin in result.stdout for isin in isins[:10])
    assert all(isin not in result.stdout for isin in isins[10:])


def test_mf_import_uses_default_amfi_path(tmp_path, monkeypatch, runner) -> None:
    mf_path, amfi_path = _write_cli_mf_files(tmp_path)
    destination = tmp_path / "data/marketData/amfi/NAVAll.txt"
    destination.parent.mkdir(parents=True)
    amfi_path.rename(destination)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["mf", "import", "--mf-instruments", str(mf_path), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["amfi"] == "data/marketData/amfi/NAVAll.txt"
    assert payload["rows"] == 3
    assert payload["coded_rows"] == 1
    assert payload["ambiguous_isins"] == ["INF179K01WT6"]


@pytest.mark.parametrize("json_output", [False, True])
def test_mf_import_requires_amfi_file(tmp_path, monkeypatch, runner, json_output) -> None:
    mf_path, _ = _write_cli_mf_files(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app, ["mf", "import", "--mf-instruments", str(mf_path), *(["--json"] if json_output else [])]
    )

    assert result.exit_code == 1
    message = " ".join(result.stderr.split())
    assert "AMFI NAV file not found: data/marketData/amfi/NAVAll.txt" in message
    assert "https://www.amfiindia.com/spages/NAVAll.txt" in message
    assert not (tmp_path / "data/output/stocky.db").exists()
    assert result.stdout == ""


def test_mf_query_by_amfi_code_keeps_all_values_at_80_columns(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    mf_path, amfi_path = _write_cli_mf_files(tmp_path)
    db_path = tmp_path / "stocky.db"
    imported = runner.invoke(
        app, ["mf", "import", "--mf-instruments", str(mf_path), "--amfi", str(amfi_path), "--db-path", str(db_path)]
    )

    queried = runner.invoke(app, ["mf", "query", "100001", "--exact", "--db-path", str(db_path)])
    partial = runner.invoke(app, ["mf", "query", "10000", "--db-path", str(db_path), "--json"])
    json_result = runner.invoke(app, ["mf", "query", "100001", "--db-path", str(db_path), "--json"])

    assert imported.exit_code == 0
    assert queried.exit_code == 0
    lines = queried.stdout.splitlines()
    assert "AMFI" in queried.stdout
    assert "…" not in queried.stdout
    assert all(len(line) <= 80 for line in lines)
    cells = [line.split("│") for line in lines if "│" in line]
    expected = (
        "INF179K01KG8",
        "INF179K01KG8",
        "100001",
        "HDFC Liquid Fund - Direct Plan",
        "HDFCMutualFund_MF",
        "Debt",
        "direct",
        "growth",
    )
    for index, value in enumerate(expected):
        assert "".join(row[index].strip() for row in cells).replace(" ", "") == value.replace(" ", "")
    assert partial.exit_code == 0
    assert json.loads(partial.stdout)["total"] == 0
    assert json_result.exit_code == 0
    assert json.loads(json_result.stdout)["matches"][0]["amfi_code"] == "100001"


def _write_cli_debt_zip(path):
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "fgroup16102026.csv",
            "Security_cd,sc_name,ISIN No.,FACE VALUE,COUP0N (%),Maturity Date\n"
            "978034,0MCIBPL28,INE0K0Y08060,100000.00,,\n",
        )
        archive.writestr(
            "icdm16102026.csv",
            "Security Code,Issuer Name,Coupon (%),Maturity Date,ISIN No.,Face Value\n"
            "INE0K0Y08060,Industrial Finance,7.4000,18/06/2031,INE0K0Y08060,100000.00\n",
        )
        archive.writestr(
            "wdm16102026.csv",
            "Scrip Code,Security Code,Security Description,Coupon Rate (%),MaturityDate\n"
            "400536,667GOI50,6.67 GOI BOND 2050,6.67,17/12/2050\n",
        )
    return path


def test_debt_import_and_query_commands(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    db_path = tmp_path / "stocky.db"
    debt_path = _write_cli_debt_zip(tmp_path / "debt.zip")

    imported = runner.invoke(app, ["debt", "import", "--file", str(debt_path), "--db", str(db_path)])
    queried = runner.invoke(app, ["debt", "query", "INE", "--limit", "1", "--db", str(db_path)])

    assert imported.exit_code == 0
    assert "Imported 3 BSE debt rows" in imported.stdout
    assert queried.exit_code == 0
    assert "BSE debt matching 'INE'" in queried.stdout
    assert "INE0K0Y08060" in queried.stdout
    assert "Industrial Finance" not in queried.stdout
    assert "Showing 1 of 2 matches" in queried.stdout


@pytest.mark.parametrize("trade_date", ["2026-10-16", "2026-10-15"])
def test_debt_query_keeps_metadata_readable_at_80_columns(tmp_path, monkeypatch, runner, trade_date) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    db_path = tmp_path / "stocky.db"
    debt_path = _write_cli_debt_zip(tmp_path / "debt.zip")
    imported = runner.invoke(app, ["debt", "import", "--file", str(debt_path), "--db", str(db_path)])
    with sqlite3.connect(db_path) as con:
        con.execute(
            "UPDATE bse_debt SET name = 'TAPIR CONSTRUCTIONS LIMITED', trade_date = ? WHERE family = 'icdm'",
            (trade_date,),
        )
        con.execute("UPDATE bse_debt SET symbol = '1250TCL30' WHERE family = 'fgroup'")

    queried = runner.invoke(app, ["debt", "query", "INE0K0Y08060", "--exact", "--db", str(db_path)])

    assert imported.exit_code == 0
    assert queried.exit_code == 0
    lines = queried.stdout.splitlines()
    dates = ", ".join(sorted({"2026-10-16", trade_date}))
    assert lines[-1] == f"Trade date: {dates}"
    assert all("Trade date" not in line for line in lines[:-1])
    assert any(all(value in line for value in ("2031-06-18", "INE0K0Y08060", "100000.00", "7.4000")) for line in lines)
    assert any(all(value in line for value in ("fgroup", "978034", "1250TCL30")) for line in lines)
    name_cells = [line.split("│")[4].strip() for line in lines if "│" in line]
    assert name_cells == ["-", "TAPIR", "CONSTRUCTIONS", "LIMITED"]
    assert all(len(line) <= 80 for line in lines)
    assert "…" not in queried.stdout


def test_debt_commands_print_json(tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    debt_path = _write_cli_debt_zip(tmp_path / "debt.zip")

    imported = runner.invoke(app, ["debt", "import", "--file", str(debt_path), "--db", str(db_path), "--json"])
    queried = runner.invoke(app, ["debt", "query", "INE0K0Y08060", "--exact", "--db", str(db_path), "--json"])

    assert imported.exit_code == 0
    assert json.loads(imported.stdout) == {"rows": 3, "db_path": str(db_path), "file": str(debt_path), "warnings": []}
    assert queried.exit_code == 0
    payload = json.loads(queried.stdout)
    assert payload["term"] == "INE0K0Y08060"
    assert payload["total"] == 2
    assert payload["matches"][0]["symbol"] == "0MCIBPL28"
    assert payload["matches"][1]["coupon_pct"] == "7.4000"
    assert all(match["trade_date"] == "2026-10-16" for match in payload["matches"])


def test_debt_import_defaults_to_newest_archive(tmp_path, monkeypatch, runner) -> None:
    debt_dir = tmp_path / "data/marketData/bhavCopies/bseDebt"
    debt_dir.mkdir(parents=True)
    _write_cli_debt_zip(debt_dir / "DEBTBHAVCOPY31122025.zip")
    newest = _write_cli_debt_zip(debt_dir / "DEBTBHAVCOPY16102026.zip")
    monkeypatch.chdir(tmp_path)

    imported = runner.invoke(app, ["debt", "import", "--json"])

    assert imported.exit_code == 0
    payload = json.loads(imported.stdout)
    assert payload["file"] == str(newest.relative_to(tmp_path))
    assert payload["db_path"] == "data/output/stocky.db"
    assert payload["rows"] == 3


def test_debt_query_reports_no_match_and_missing_table(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    missing_table = runner.invoke(app, ["debt", "query", "GOI", "--db", str(db_path), "--json"])
    runner.invoke(
        app, ["debt", "import", "--file", str(_write_cli_debt_zip(tmp_path / "debt.zip")), "--db", str(db_path)]
    )
    no_match = runner.invoke(app, ["debt", "query", "nothing-like-this", "--db", str(db_path)])

    assert missing_table.exit_code == 1
    assert missing_table.stdout == ""
    assert "stocky debt import" in " ".join(missing_table.stderr.split())
    assert no_match.exit_code == 0
    assert "No BSE debt instruments match 'nothing-like-this'" in no_match.stdout


def test_debt_import_reports_missing_file(tmp_path, runner) -> None:
    result = runner.invoke(
        app, ["debt", "import", "--file", str(tmp_path / "absent.zip"), "--db", str(tmp_path / "x.db")]
    )

    assert result.exit_code == 1
    assert "BSE debt bhavcopy not found" in result.stderr


def test_debt_import_reports_missing_archive_on_stderr_with_json(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["debt", "import", "--json"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "BSE debt bhavcopy archives not found" in result.stderr


def _write_cli_indices_csv(path):
    path.write_text(
        "instrument_token,exchange_token,tradingsymbol,name,segment,exchange\n"
        "256265,1001,NIFTY 50,NIFTY 50,INDICES,NSE\n"
        "260105,1016,NIFTY BANK,NIFTY BANK,INDICES,NSE\n"
        "265,1,SENSEX,SENSEX,INDICES,BSE\n",
        encoding="utf-8",
    )
    return path


def test_indices_import_and_query_commands(tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    path = _write_cli_indices_csv(tmp_path / "instruments.csv")

    imported = runner.invoke(app, ["indices", "import", "--file", str(path), "--db", str(db_path)])
    queried = runner.invoke(app, ["indices", "query", "nifty", "--limit", "1", "--db", str(db_path)])

    assert imported.exit_code == 0
    assert "Imported 3 indices" in imported.stdout
    assert queried.exit_code == 0
    assert "Indices matching 'nifty'" in queried.stdout
    assert "NIFTY 50" in queried.stdout
    assert "NIFTY BANK" not in queried.stdout
    assert "Showing 1 of 2 matches" in queried.stdout


def test_indices_query_keeps_identifiers_and_wraps_long_name_at_80_columns(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    db_path = tmp_path / "stocky.db"
    path = _write_cli_indices_csv(tmp_path / "instruments.csv")
    imported = runner.invoke(app, ["indices", "import", "--file", str(path), "--db", str(db_path)])
    name = "NIFTY BANK LONG BENCHMARK NAME FOR LARGE BANKING COMPANIES"
    with sqlite3.connect(db_path) as con:
        con.execute("UPDATE indices SET name = ? WHERE zd_instrument_token = '260105'", (name,))

    queried = runner.invoke(app, ["indices", "query", "NIFTY BANK", "--exact", "--db", str(db_path)])

    assert imported.exit_code == 0
    assert queried.exit_code == 0
    lines = queried.stdout.splitlines()
    assert all(len(line) <= 80 for line in lines)
    assert any(all(value in line for value in ("NSE", "NIFTY BANK", "260105", "1016")) for line in lines)
    name_cells = [line.split("│")[2].strip() for line in lines if "│" in line]
    assert len(name_cells) > 1
    assert "".join(name_cells).replace(" ", "") == name.replace(" ", "")
    assert "…" not in queried.stdout


def test_indices_commands_print_json_and_filter_exchange(tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    path = _write_cli_indices_csv(tmp_path / "instruments.csv")

    imported = runner.invoke(app, ["indices", "import", "--file", str(path), "--db", str(db_path), "--json"])
    queried = runner.invoke(
        app, ["indices", "query", "1016", "--exact", "--exchange", "nse", "--db", str(db_path), "--json"]
    )
    filtered = runner.invoke(app, ["indices", "query", "NIFTY", "--exchange", "bse", "--db", str(db_path), "--json"])

    assert imported.exit_code == 0
    assert json.loads(imported.stdout) == {"rows": 3, "db_path": str(db_path), "file": str(path), "warnings": []}
    assert queried.exit_code == 0
    assert json.loads(queried.stdout) == {
        "term": "1016",
        "total": 1,
        "matches": [
            {
                "exchange": "NSE",
                "zd_symbol": "NIFTY BANK",
                "name": "NIFTY BANK",
                "zd_instrument_token": "260105",
                "exchange_token": "1016",
            }
        ],
    }
    assert filtered.exit_code == 0
    assert json.loads(filtered.stdout)["total"] == 0


def test_indices_import_defaults_to_zerodha_file(tmp_path, monkeypatch, runner) -> None:
    directory = tmp_path / "data/marketData/zerodha"
    directory.mkdir(parents=True)
    path = _write_cli_indices_csv(directory / "instruments.csv")
    monkeypatch.chdir(tmp_path)

    imported = runner.invoke(app, ["indices", "import", "--json"])

    assert imported.exit_code == 0
    assert json.loads(imported.stdout) == {
        "rows": 3,
        "db_path": "data/output/stocky.db",
        "file": str(path.relative_to(tmp_path)),
        "warnings": [],
    }


def test_indices_query_reports_no_match_and_missing_table(tmp_path, seed_consolidated, runner) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    missing = runner.invoke(app, ["indices", "query", "NIFTY", "--db", str(db_path), "--json"])
    runner.invoke(
        app,
        [
            "indices",
            "import",
            "--file",
            str(_write_cli_indices_csv(tmp_path / "instruments.csv")),
            "--db",
            str(db_path),
        ],
    )
    no_match = runner.invoke(app, ["indices", "query", "nothing-like-this", "--db", str(db_path)])

    assert missing.exit_code == 1
    assert missing.stdout == ""
    assert "stocky indices import" in " ".join(missing.stderr.split())
    assert no_match.exit_code == 0
    assert "No indices match 'nothing-like-this'" in no_match.stdout


def test_indices_query_reports_no_match_when_matches_are_empty(monkeypatch, runner) -> None:
    monkeypatch.setattr(cli, "search_indices", lambda *args, **kwargs: cli.IndicesSearchResult(matches=[], total=131))

    result = runner.invoke(app, ["indices", "query", "NIFTY"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "No indices match 'NIFTY'."


@pytest.mark.parametrize("json_output", [False, True])
def test_indices_import_reports_missing_file(tmp_path, runner, json_output) -> None:
    result = runner.invoke(
        app,
        [
            "indices",
            "import",
            "--file",
            str(tmp_path / "absent.csv"),
            "--db",
            str(tmp_path / "x.db"),
            *(["--json"] if json_output else []),
        ],
    )

    assert result.exit_code == 1
    assert "Zerodha instruments not found" in result.stderr
    assert not (tmp_path / "x.db").exists()
    if json_output:
        assert result.stdout == ""


def _write_cli_broker_sources(directory):
    files = {}
    groww = {
        "exchange": "NSE",
        "exchange_token": "2885",
        "isin": "INE002A01018",
        "trading_symbol": "RELIANCE",
        "groww_symbol": "NSE-RELIANCE",
        "name": "Reliance Industries",
        "segment": "CASH",
        "instrument_type": "EQ",
    }
    upstox = {
        "segment": "NSE_EQ",
        "exchange_token": "2885",
        "isin": "INE002A01018",
        "trading_symbol": "RELIANCE",
        "instrument_key": "NSE_EQ|INE002A01018",
        "name": "Reliance Industries",
        "instrument_type": "EQ",
    }
    nse = {
        "Exch": "NSE",
        "Exchange Segment": "nse_cm",
        "Group Name": "EQ",
        "Symbol": "RELIANCE",
        "Token": "2885",
        "Instrument Type": "0",
        "Instrument Name": "Reliance Industries",
        "Trading Symbol": "RELIANCE-EQ",
    }
    bse = {
        "Exch": "BSE",
        "Exchange Segment": "bse_cm",
        "Symbol": "RELIANCE",
        "Token": "500325",
        "Instrument Type": "E",
        "Instrument Name": "Reliance Industries",
        "Trading Symbol": "RELIANCE",
    }
    for relative, record in [("groww/instrument.csv", groww), ("aliceblue/NSE.csv", nse), ("aliceblue/BSE.csv", bse)]:
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as source:
            writer = csv.DictWriter(source, fieldnames=list(record))
            writer.writeheader()
            writer.writerow(record)
        files[relative] = path
    path = directory / "upstox/complete.json.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as source:
        json.dump([upstox], source)
    files["upstox/complete.json.gz"] = path
    return files


def test_brokers_import_defaults_to_all_three(tmp_path, monkeypatch, seed_consolidated, runner):
    _write_cli_broker_sources(tmp_path / "data/marketData/brokers")
    db = tmp_path / "data/output/stocky.db"
    db.parent.mkdir(parents=True)
    seed_consolidated(db)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["brokers", "import"])
    assert result.exit_code == 0, result.output
    assert all(label in result.stdout for label in ["Broker", "Exchange", "With ISIN", "In consolidated"])
    assert all(broker in result.stdout for broker in ["groww", "upstox", "aliceblue"])
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM broker_symbols").fetchone()[0] == 4


def test_brokers_import_explicit_paths_and_repeated_selection(tmp_path, seed_consolidated, runner):
    files = _write_cli_broker_sources(tmp_path)
    db = tmp_path / "stocky.db"
    seed_consolidated(db)
    result = runner.invoke(
        app,
        [
            "brokers",
            "import",
            "--broker",
            "upstox",
            "--broker",
            "aliceblue",
            "--db",
            str(db),
            "--upstox",
            str(files["upstox/complete.json.gz"]),
            "--aliceblue-nse",
            str(files["aliceblue/NSE.csv"]),
            "--aliceblue-bse",
            str(files["aliceblue/BSE.csv"]),
        ],
    )
    assert result.exit_code == 0, result.output
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT DISTINCT broker FROM broker_symbols ORDER BY broker").fetchall() == [
            ("aliceblue",),
            ("upstox",),
        ]
    query = runner.invoke(
        app,
        [
            "brokers",
            "query",
            "INE002A01018",
            "--exact",
            "--broker",
            "aliceblue",
            "--exchange",
            "bse",
            "--limit",
            "1",
            "--json",
            "--db",
            str(db),
        ],
    )
    assert query.exit_code == 0, query.output
    payload = json.loads(query.stdout)
    assert payload["term"] == "INE002A01018"
    assert payload["total"] == 1
    assert payload["matches"] == [
        {
            "broker": "aliceblue",
            "exchange": "BSE",
            "exchange_token": "500325",
            "isin": "INE002A01018",
            "symbol": "RELIANCE",
            "broker_key": "500325",
            "name": "Reliance Industries",
        }
    ]


def test_brokers_query_keeps_identifiers_and_wraps_name_at_80_columns(tmp_path, seed_consolidated, monkeypatch, runner):
    files = _write_cli_broker_sources(tmp_path)
    db = tmp_path / "stocky.db"
    seed_consolidated(db)
    for broker, path in [("groww", files["groww/instrument.csv"]), ("upstox", files["upstox/complete.json.gz"])]:
        flag = "--groww" if broker == "groww" else "--upstox"
        assert (
            runner.invoke(app, ["brokers", "import", "--broker", broker, flag, str(path), "--db", str(db)]).exit_code
            == 0
        )
    name = "RELIANCE INDUSTRIES LIMITED LONG COMPANY NAME WITH ALL WORDS VISIBLE"
    with sqlite3.connect(db) as con:
        con.execute("UPDATE broker_symbols SET name = ?", (name,))
    monkeypatch.setenv("COLUMNS", "80")
    result = runner.invoke(app, ["brokers", "query", "INE002A01018", "--exact", "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert all(len(line) <= 80 for line in result.stdout.splitlines())
    for key in ["NSE-RELIANCE", "NSE_EQ|INE002A01018"]:
        assert any(
            all(value in line for value in [key, "INE002A01018", "2885", "RELIANCE"])
            for line in result.stdout.splitlines()
        )
    assert "…" not in result.stdout
    cells = [line.split("│")[-1].strip() for line in result.stdout.splitlines() if "│" in line]
    assert "".join(cells).replace(" ", "") == name.replace(" ", "") * 2
    limited = runner.invoke(app, ["brokers", "query", "industr", "--limit", "1", "--db", str(db)])
    assert limited.exit_code == 0
    assert "Showing 1 of 2 matches" in limited.stdout


@pytest.mark.parametrize("total", [0, 131])
def test_brokers_empty_printer_does_not_measure_empty_list(monkeypatch, runner, total):
    monkeypatch.setattr(cli, "search_brokers", lambda *args, **kwargs: cli.BrokerSearchResult(matches=[], total=total))
    result = runner.invoke(app, ["brokers", "query", "nothing"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "No broker instruments match 'nothing'."


@pytest.mark.parametrize("json_output", [False, True])
def test_brokers_query_errors(tmp_path, seed_consolidated, runner, json_output):
    db = tmp_path / "stocky.db"
    seed_consolidated(db)
    result = runner.invoke(app, ["brokers", "query", "test", "--db", str(db), *(["--json"] if json_output else [])])
    assert result.exit_code == 1
    assert "stocky brokers import" in " ".join(result.stderr.split())
    if json_output:
        assert result.stdout == ""


def test_brokers_import_missing_file_and_consolidated(tmp_path, runner):
    files = _write_cli_broker_sources(tmp_path)
    db = tmp_path / "stocky.db"
    missing = runner.invoke(
        app, ["brokers", "import", "--broker", "groww", "--groww", str(tmp_path / "absent"), "--db", str(db)]
    )
    assert missing.exit_code == 1
    assert "Groww instruments not found" in missing.stderr
    no_consolidated = runner.invoke(
        app,
        [
            "brokers",
            "import",
            "--broker",
            "aliceblue",
            "--aliceblue-nse",
            str(files["aliceblue/NSE.csv"]),
            "--aliceblue-bse",
            str(files["aliceblue/BSE.csv"]),
            "--db",
            str(db),
        ],
    )
    assert no_consolidated.exit_code == 1
    assert "stocky rebuild" in no_consolidated.stderr


def test_brokers_import_reports_earlier_commits_when_later_broker_fails(tmp_path, runner):
    files = _write_cli_broker_sources(tmp_path)
    db = tmp_path / "stocky.db"
    result = runner.invoke(
        app,
        [
            "brokers",
            "import",
            "--groww",
            str(files["groww/instrument.csv"]),
            "--upstox",
            str(tmp_path / "absent"),
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 1
    assert "groww" in result.stdout and "Upstox instruments not found" in result.stderr
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT broker FROM broker_symbols").fetchall() == [("groww",)]


def _import_debt_indices_and_brokers(tmp_path, runner, db_flag):
    """Import every table the debt, indices and brokers commands read, naming the database with db_flag."""
    db = tmp_path / "stocky.db"
    files = _write_cli_broker_sources(tmp_path / "brokers")
    imports = [
        ["debt", "import", "--file", str(_write_cli_debt_zip(tmp_path / "debt.zip"))],
        ["indices", "import", "--file", str(_write_cli_indices_csv(tmp_path / "instruments.csv"))],
        ["brokers", "import", "--broker", "groww", "--groww", str(files["groww/instrument.csv"])],
    ]
    return db, [runner.invoke(app, [*args, db_flag, str(db)]) for args in imports]


# Each query, and how many rows the imports above give it: the debt ISIN is in two bhavcopy families.
DB_QUERIES = [
    (["debt", "query", "INE0K0Y08060", "--exact", "--json"], 2),
    (["indices", "query", "NIFTY BANK", "--exact", "--json"], 1),
    (["brokers", "query", "INE002A01018", "--exact", "--json"], 1),
]


@pytest.mark.parametrize("db_flag", ["--db-path", "--db"])
def test_debt_indices_and_brokers_commands_accept_db_path_and_the_db_alias(
    tmp_path, seed_consolidated, runner, db_flag
) -> None:
    seed_consolidated(tmp_path / "stocky.db")

    db, imports = _import_debt_indices_and_brokers(tmp_path, runner, db_flag)

    for imported in imports:
        assert imported.exit_code == 0, imported.output
    for args, total in DB_QUERIES:
        queried = runner.invoke(app, [*args, db_flag, str(db)])
        assert queried.exit_code == 0, queried.output
        assert json.loads(queried.stdout)["total"] == total


@pytest.mark.parametrize(
    "command",
    [
        ["debt", "import"],
        ["debt", "query"],
        ["indices", "import"],
        ["indices", "query"],
        ["brokers", "import"],
        ["brokers", "query"],
    ],
)
def test_db_alias_is_hidden_from_help(runner, command) -> None:
    result = runner.invoke(app, [*command, "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert "--db-path" in result.stdout
    assert "--db " not in result.stdout.replace("--db-path", "")


def test_db_path_and_db_together_are_refused(tmp_path, runner) -> None:
    result = runner.invoke(
        app, ["debt", "query", "GOI", "--db-path", str(tmp_path / "a.db"), "--db", str(tmp_path / "b.db")]
    )

    assert result.exit_code == 1
    assert "Pass --db-path or --db, not both." in result.stderr


@pytest.mark.parametrize(
    ("args", "first_step"),
    [
        (["status"], "stocky rebuild"),
        (["query", "RELIANCE"], "stocky rebuild"),
        (["debt", "query", "GOI"], "stocky debt import"),
        (["debt", "query", "GOI", "--db", "data/output/stocky.db"], "stocky debt import"),
        (["indices", "query", "NIFTY"], "stocky indices import"),
        (["brokers", "query", "RELIANCE"], "stocky brokers import"),
        (["mf", "query", "liquid"], "stocky mf import"),
    ],
)
def test_missing_database_message_names_the_absolute_path(tmp_path, monkeypatch, runner, args, first_step) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, args, env={"COLUMNS": "1000"})

    assert result.exit_code == 1
    absolute = (tmp_path / "data/output/stocky.db").resolve()
    assert result.stderr.strip() == (
        f"Database not found: {absolute}. Run '{first_step}' first. "
        "To use an existing database, pass --db-path or run from the repository root."
    )


REFRESH_DATE = date(2026, 7, 17)
REFRESH_STEPS = [
    "rebuild",
    "indices import",
    "debt import",
    "mf import",
    "brokers import",
    "yahoo update NSE",
    "yahoo update BSE",
    "summary",
]


def _write_refresh_sources(root) -> None:
    """Lay out every refresh input at its default path under ``root``, the working directory of the test."""
    market = root / "data/marketData"
    bhavcopies = market / "bhavCopies"
    bhavcopies.mkdir(parents=True)
    (bhavcopies / bse_filename_for_date(REFRESH_DATE)).write_text(
        "SctySrs,ISIN,FinInstrmId,TckrSymb,FinInstrmNm\n"
        "E,INF204KB14I2,590103,GOLDBEES,GOLD ETF\n"
        "G,IN0020200286,800001,SGBN28VIII,SOVEREIGN GOLD BOND\n",
        encoding="utf-8",
    )
    nse_path = bhavcopies / nse_filename_for_date(REFRESH_DATE)
    with ZipFile(nse_path, "w") as archive:
        archive.writestr(
            nse_path.stem,
            "SctySrs,ISIN,FinInstrmId,TckrSymb\nEQ,INF204KB14I2,14428,GOLDBEES\nGB,IN0020200286,1342,SGBN28VIII\n",
        )
    zerodha = market / "zerodha"
    zerodha.mkdir(parents=True)
    # One instruments file serves the rebuild (NSE and BSE rows) and the indices import (INDICES rows).
    (zerodha / "instruments.csv").write_text(
        "instrument_token,exchange_token,tradingsymbol,name,segment,exchange\n"
        "1,1342,SGBN28VIII-GB,SGB,NSE,NSE\n"
        "2,800001,SGBN28VIII,SGB,BSE,BSE\n"
        "256265,1001,NIFTY 50,NIFTY 50,INDICES,NSE\n"
        "265,1,SENSEX,SENSEX,INDICES,BSE\n",
        encoding="utf-8",
    )
    mf_path, amfi_path = _write_cli_mf_files(root)
    mf_path.rename(zerodha / "mf_instruments.csv")
    (market / "amfi").mkdir()
    amfi_path.rename(market / "amfi/NAVAll.txt")
    (bhavcopies / "bseDebt").mkdir()
    _write_cli_debt_zip(bhavcopies / "bseDebt/DEBTBHAVCOPY16102026.zip")
    _write_cli_broker_sources(market / "brokers")


@pytest.fixture
def refresh_root(tmp_path, monkeypatch):
    _write_refresh_sources(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "200")
    _use_fake_yahooquery(monkeypatch)
    return tmp_path


def _initial_rebuild(runner, *extra: str) -> None:
    result = runner.invoke(app, ["rebuild", "--date", REFRESH_DATE.isoformat(), "--no-backup", *extra])
    assert result.exit_code == 0, result.output


def _refresh(runner, *extra: str):
    return runner.invoke(app, ["refresh", "--date", REFRESH_DATE.isoformat(), *extra])


def _tables(db_path) -> set[str]:
    with sqlite3.connect(db_path) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_refresh_runs_every_step_in_order_through_the_library_functions(refresh_root, monkeypatch, runner) -> None:
    calls = []

    def recording(label, function):
        def wrapper(*args, **kwargs):
            calls.append(label(*args, **kwargs) if callable(label) else label)
            return function(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(cli, "_rebuild_impl", recording("rebuild", cli._rebuild_impl))
    monkeypatch.setattr(cli, "import_indices", recording("indices", cli.import_indices))
    monkeypatch.setattr(cli, "import_bse_debt", recording("debt", cli.import_bse_debt))
    monkeypatch.setattr(cli, "import_mutual_funds", recording("mf", cli.import_mutual_funds))
    monkeypatch.setattr(cli, "import_broker", recording(lambda broker, *a, **k: f"broker {broker}", cli.import_broker))
    monkeypatch.setattr(cli, "build_refresh_summary", recording("summary", cli.build_refresh_summary))

    class RecordingManager(cli.YahooDataManager):
        def update_data(self, **kwargs):
            calls.append(f"yahoo {kwargs['exchange']} stale_days={kwargs['stale_days']}")
            return super().update_data(**kwargs)

    monkeypatch.setattr(cli, "YahooDataManager", RecordingManager)

    result = _refresh(runner, "--stale-days", "90", "--json")

    assert result.exit_code == 0, result.output
    assert calls == [
        "rebuild",
        "indices",
        "debt",
        "mf",
        "broker groww",
        "broker upstox",
        "broker aliceblue",
        "yahoo NSE stale_days=90.0",
        "yahoo BSE stale_days=90.0",
        "summary",
    ]
    payload = json.loads(result.stdout)
    assert [step["name"] for step in payload["steps"]] == REFRESH_STEPS
    assert payload["failure"] is None and payload["not_run"] == [] and payload["dry_run"] is False
    assert payload["steps"][-1]["result"]["passed"] is True
    events = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
    assert [event["step"] for event in events if event["event"] == "step"] == REFRESH_STEPS
    db_path = refresh_root / "data/output/stocky.db"
    assert {"consolidated", "indices", "bse_debt", "mutual_funds", "broker_symbols", "yahoo_fields"} <= _tables(db_path)
    assert "yahoo_responses" not in _tables(db_path)
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM yahoo_fields").fetchone()[0] == 2
    with sqlite3.connect(yahoo_cache_path(db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM yahoo_responses").fetchone()[0] == 2


def test_refresh_prints_each_step_and_the_pruned_orphan_count(refresh_root, runner) -> None:
    _initial_rebuild(runner)
    db_path = refresh_root / "data/output/stocky.db"
    _seed_cached_yahoo_responses(db_path, ["DELISTED"], suffix="NS")

    result = _refresh(runner)

    assert result.exit_code == 0, result.output
    stdout = " ".join(result.stdout.split())
    for index, name in enumerate(REFRESH_STEPS, start=1):
        assert f"Step {index}/8: {name}" in stdout
    assert stdout.index("Step 1/8: rebuild") < stdout.index("Rebuild summary") < stdout.index("Step 2/8")
    assert "Imported 2 indices" in stdout and "Imported 3 BSE debt rows" in stdout
    assert "Imported 3 mutual funds" in stdout and "Broker cash instruments" in stdout
    # The NSE update prunes the orphan; the BSE update finds none left.
    assert "Processed 1; wrote 1; skipped 0; pruned 1; dry_run=False." in stdout
    assert "Processed 1; wrote 1; skipped 0; pruned 0; dry_run=False." in stdout
    assert "# Stocky refresh summary" in result.stdout
    assert stdout.endswith("Refresh complete.")
    for path, table in ((db_path, "yahoo_fields"), (yahoo_cache_path(db_path), "yahoo_responses")):
        with sqlite3.connect(path) as con:
            assert con.execute(f"SELECT yahoo_symbol FROM {table} ORDER BY 1").fetchall() == [
                ("GOLDBEES.BO",),
                ("GOLDBEES.NS",),
            ]


@pytest.mark.parametrize("json_output", [False, True])
def test_refresh_stops_at_the_first_failure_and_names_the_completed_steps(
    refresh_root, monkeypatch, runner, json_output
) -> None:
    (refresh_root / "data/marketData/zerodha/mf_instruments.csv").unlink()
    fetched = []
    monkeypatch.setattr(cli, "YahooDataManager", lambda db_path: fetched.append(db_path))

    result = _refresh(runner, *(["--json"] if json_output else []))

    assert result.exit_code == 1
    stderr = " ".join(result.stderr.split())
    assert (
        "Refresh stopped at step 4 of 8, mf import: Zerodha mutual fund instruments not found: "
        "data/marketData/zerodha/mf_instruments.csv"
    ) in stderr
    assert "Completed: rebuild, indices import, debt import." in stderr
    assert "Not run: brokers import, yahoo update NSE, yahoo update BSE, summary." in stderr
    assert fetched == []
    tables = _tables(refresh_root / "data/output/stocky.db")
    assert {"consolidated", "indices", "bse_debt"} <= tables
    assert not {"mutual_funds", "broker_symbols"} & tables
    if json_output:
        payload = json.loads(result.stdout)
        assert [step["name"] for step in payload["steps"]] == ["rebuild", "indices import", "debt import"]
        assert payload["failure"]["step"] == "mf import"
        assert payload["not_run"] == REFRESH_STEPS[4:]
    else:
        assert "Refresh complete." not in result.stdout


def test_refresh_names_the_command_that_resumes_a_failing_yahoo_update(refresh_root, monkeypatch, runner) -> None:
    class OfflineTicker(_FakeTicker):
        @property
        def all_modules(self):
            raise RuntimeError("offline")

    fake_module = types.ModuleType("yahooquery")
    fake_module.Ticker = OfflineTicker
    monkeypatch.setitem(sys.modules, "yahooquery", fake_module)
    monkeypatch.setattr(yahoo, "CONSECUTIVE_FAILURE_LIMIT", 1)

    result = _refresh(runner)

    assert result.exit_code == 1
    stderr = " ".join(result.stderr.split())
    assert "Refresh stopped at step 6 of 8, yahoo update NSE: Yahoo Finance request failed for" in stderr
    assert "then run 'stocky yahoo update --exchange NSE --stale-days 1' to fetch the tickers" in stderr
    assert "--missing-only" not in stderr


@pytest.mark.parametrize(
    ("stale_days", "db_path", "expected"),
    [
        (None, cli.DEFAULT_DB_PATH, "stocky yahoo update --exchange NSE --stale-days 1"),
        (0.0, cli.DEFAULT_DB_PATH, "stocky yahoo update --exchange NSE --stale-days 1"),
        (90.0, cli.DEFAULT_DB_PATH, "stocky yahoo update --exchange NSE --stale-days 90"),
        (
            0.5,
            Path("my data/other.db"),
            "stocky yahoo update --exchange NSE --stale-days 0.5 --db-path 'my data/other.db'",
        ),
    ],
)
def test_refresh_resume_command_follows_the_refresh_options(stale_days, db_path, expected) -> None:
    assert cli._yahoo_resume_command("NSE", db_path, stale_days) == expected


def test_refresh_reports_the_brokers_that_committed_before_one_failed(refresh_root, runner) -> None:
    (refresh_root / "data/marketData/brokers/aliceblue/BSE.csv").unlink()

    result = _refresh(runner, "--json")

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["failure"]["step"] == "brokers import"
    assert "Alice Blue instruments not found" in payload["failure"]["error"]
    assert [row["broker"] for row in payload["failure"]["result"]] == ["groww", "upstox"]
    with sqlite3.connect(refresh_root / "data/output/stocky.db") as con:
        assert con.execute("SELECT DISTINCT broker FROM broker_symbols ORDER BY 1").fetchall() == [
            ("groww",),
            ("upstox",),
        ]


def test_refresh_dry_run_previews_every_step_and_writes_nothing(refresh_root, monkeypatch, runner) -> None:
    _initial_rebuild(runner)
    db_path = refresh_root / "data/output/stocky.db"
    _seed_cached_yahoo_responses(db_path, ["DELISTED"], suffix="NS")
    before = db_path.read_bytes()
    output_files = sorted((refresh_root / "data/output").rglob("*"))

    class NoFetch:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("A dry run must not call Yahoo Finance.")

    monkeypatch.setattr(sys.modules["yahooquery"], "Ticker", NoFetch)

    text = _refresh(runner, "--dry-run")
    as_json = _refresh(runner, "--dry-run", "--json")

    assert text.exit_code == 0, text.output
    assert as_json.exit_code == 0, as_json.output
    assert db_path.read_bytes() == before
    assert sorted((refresh_root / "data/output").rglob("*")) == output_files
    stdout = " ".join(text.stdout.split())
    assert "Row changes" in stdout and "│ Dry run │ True │" in stdout
    assert "Would import 2 indices rows from data/marketData/zerodha/instruments.csv." in stdout
    assert "Would import 3 BSE debt rows from data/marketData/bhavCopies/bseDebt/DEBTBHAVCOPY16102026.zip." in stdout
    assert (
        "Would import 3 mutual funds rows from data/marketData/zerodha/mf_instruments.csv, "
        "data/marketData/amfi/NAVAll.txt."
    ) in stdout
    for rows, broker in ((1, "groww"), (1, "upstox"), (2, "aliceblue")):
        assert f"Would import {rows} {broker} rows from" in stdout
    assert "Processed 1; wrote 0; skipped 0; pruned 1; dry_run=True." in stdout
    assert "Counted against the current database, before the rebuild." in stdout
    assert "nothing to preview" in stdout
    assert stdout.endswith("Dry run complete; nothing was written.")
    payload = json.loads(as_json.stdout)
    assert payload["dry_run"] is True
    assert [step["name"] for step in payload["steps"]] == REFRESH_STEPS
    assert payload["steps"][5]["result"]["pruned"] == 1


def test_refresh_dry_run_counts_the_orphans_once_like_the_real_run(refresh_root, runner) -> None:
    _initial_rebuild(runner)
    db_path = refresh_root / "data/output/stocky.db"
    _seed_cached_yahoo_responses(db_path, ["DELISTED"], suffix="NS")

    preview = json.loads(_refresh(runner, "--dry-run", "--json").stdout)
    real = json.loads(_refresh(runner, "--json").stdout)

    def pruned(payload):
        return {step["name"]: step["result"]["pruned"] for step in payload["steps"] if step["name"].startswith("yahoo")}

    assert pruned(preview) == pruned(real) == {"yahoo update NSE": 1, "yahoo update BSE": 0}


@pytest.mark.parametrize("current_has_sgb", [True, False])
def test_refresh_keeps_sgb_rows_only_when_the_current_table_has_them(refresh_root, runner, current_has_sgb) -> None:
    _initial_rebuild(runner, *(["--include-sgb"] if current_has_sgb else []))

    result = _refresh(runner)

    assert result.exit_code == 0, result.output
    with sqlite3.connect(refresh_root / "data/output/stocky.db") as con:
        rows = con.execute("SELECT isin, ins_type FROM consolidated ORDER BY isin").fetchall()
    expected = [("INF204KB14I2", "etf")]
    if current_has_sgb:
        expected.insert(0, ("IN0020200286", "sgb"))
    assert rows == expected


def test_refresh_dry_run_names_the_missing_input_files(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "200")

    result = _refresh(runner, "--dry-run")

    assert result.exit_code == 1
    assert result.stdout.count("Step ") == 1
    assert "Refresh stopped at step 1 of 8, rebuild: Required input files are missing:" in result.stderr
    assert f"- data/marketData/bhavCopies/{bse_filename_for_date(REFRESH_DATE)}" in result.stderr
    assert "- data/marketData/zerodha/instruments.csv" in result.stderr
    assert "Completed: none." in result.stderr
    assert not (tmp_path / "data").exists()


def test_refresh_requires_an_iso_date(tmp_path, monkeypatch, runner) -> None:
    monkeypatch.chdir(tmp_path)

    missing = runner.invoke(app, ["refresh"])
    invalid = runner.invoke(app, ["refresh", "--date", "17-07-2026"])

    assert missing.exit_code == 2 and "--date" in missing.stderr
    assert invalid.exit_code == 2 and "YYYY-MM-DD" in invalid.stderr


def test_refresh_fails_at_the_summary_when_a_check_fails_and_still_prints_it(refresh_root, monkeypatch, runner) -> None:
    real_summary = cli.build_refresh_summary

    def failing_summary(*args, **kwargs):
        summary = real_summary(*args, **kwargs)
        checks = [dataclasses.replace(summary.checks[0], passed=False), *summary.checks[1:]]
        return dataclasses.replace(summary, passed=False, checks=checks)

    monkeypatch.setattr(cli, "build_refresh_summary", failing_summary)

    result = _refresh(runner)

    assert result.exit_code == 1
    assert "**Validation: FAILED**" in result.stdout
    stderr = " ".join(result.stderr.split())
    assert "Refresh stopped at step 8 of 8, summary: Validation failed: Consolidated table layout." in stderr
    assert "Completed: rebuild, indices import, debt import, mf import, brokers import, yahoo update NSE, " in stderr
    assert "Not run: none." in stderr
    # The failed summary is still written, as `stocky summary --output` writes it.
    assert "**Validation: FAILED**" in (refresh_root / "data/output/refresh-summary.md").read_text(encoding="utf-8")


def test_refresh_writes_the_summary_file_and_a_dry_run_does_not(refresh_root, runner) -> None:
    summary_path = refresh_root / "data/output/refresh-summary.md"
    # The dry run previews Alice Blue against the current table, so a database must exist.
    _initial_rebuild(runner)

    preview = _refresh(runner, "--dry-run")

    assert preview.exit_code == 0
    assert not summary_path.exists()

    result = _refresh(runner)

    assert result.exit_code == 0
    text = summary_path.read_text(encoding="utf-8")
    assert text.startswith("# Stocky refresh summary")
    assert "**Validation: passed**" in text
    assert "Wrote the refresh summary to data/output/refresh-summary.md." in " ".join(result.stderr.split())


def test_refresh_writes_the_summary_where_summary_output_says(refresh_root, runner) -> None:
    custom = refresh_root / "reports" / "quarter.md"

    result = _refresh(runner, "--summary-output", str(custom), "--json")

    assert result.exit_code == 0
    assert "**Validation: passed**" in custom.read_text(encoding="utf-8")
    assert not (refresh_root / "data/output/refresh-summary.md").exists()
    json.loads(result.stdout)


# End to end: a real refresh from source files, then every read command against the database it wrote.


def _refreshed_database(refresh_root, runner):
    result = _refresh(runner)
    assert result.exit_code == 0, result.output
    return (refresh_root / "data/output/stocky.db").resolve()


def test_refresh_records_every_source_and_the_schema_number(refresh_root, runner) -> None:
    db_path = _refreshed_database(refresh_root, runner)

    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert con.execute("SELECT COUNT(*) FROM provenance_builds").fetchone()[0] == 1
        imports = set(con.execute("SELECT table_name, role FROM provenance_imports").fetchall())
        counts = {
            table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("consolidated", "indices", "bse_debt", "mutual_funds", "broker_symbols")
        }
    assert {table for table, _ in imports} == {"indices", "bse_debt", "mutual_funds", "broker_symbols"}
    assert {role for table, role in imports if table == "broker_symbols"} == {
        "groww",
        "upstox",
        "aliceblue_nse",
        "aliceblue_bse",
    }
    assert {role for table, role in imports if table == "mutual_funds"} == {"zerodha_mf_instruments", "amfi_nav"}
    assert all(counts.values()), counts


def test_refreshed_database_serves_every_read_command_from_another_directory(
    refresh_root, runner, tmp_path_factory, monkeypatch
) -> None:
    db_path = _refreshed_database(refresh_root, runner)
    with sqlite3.connect(db_path) as con:
        fund_isin = con.execute("SELECT isin FROM mutual_funds ORDER BY isin LIMIT 1").fetchone()[0]
        broker_isin = con.execute("SELECT isin FROM broker_symbols WHERE isin IS NOT NULL LIMIT 1").fetchone()[0]
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.chdir(elsewhere)
    before = db_path.read_bytes()

    def run(*args: str):
        result = runner.invoke(app, [*args, "--db-path", str(db_path)])
        assert result.exit_code == 0, (args, result.output)
        return result

    status = json.loads(run("status", "--json").stdout)
    assert status["schema_version"] == SCHEMA_VERSION
    assert {record["table_name"] for record in status["imports"]} == {
        "indices",
        "bse_debt",
        "mutual_funds",
        "broker_symbols",
    }
    assert json.loads(run("summary", "--json").stdout)["passed"] is True
    assert json.loads(run("query", "GOLDBEES", "--json").stdout)["total"] >= 1
    run("lookup", "INF204KB14I2", "--json")
    run("screen", "--exchange", "NSE", "--json")
    for columns in ("80", "200"):
        monkeypatch.setenv("COLUMNS", columns)
        run("screen", "--exchange", "NSE")
    run("yahoo", "fields", "GOLDBEES", "--json")
    assert run("yahoo", "enriched", "--format", "csv").stdout.strip()
    assert json.loads(run("export", "--format", "json").stdout)
    assert "GOLDBEES.NS" in run("export", "--tickers", "yq_ns").stdout.split()
    assert json.loads(run("mf", "query", fund_isin, "--exact", "--json").stdout)["total"] == 1
    assert json.loads(run("debt", "query", "INE0K0Y08060", "--exact", "--json").stdout)["total"] == 2
    assert json.loads(run("indices", "query", "NIFTY 50", "--exact", "--json").stdout)["total"] == 1
    assert json.loads(run("brokers", "query", broker_isin, "--exact", "--json").stdout)["total"] >= 1
    run("snapshot", "--output-dir", str(elsewhere / "snapshots"), "--formats", "csv", "--json")

    # Reads never write: the refreshed file is byte-for-byte the same, and nothing appeared in this directory but
    # the snapshot asked for.
    assert db_path.read_bytes() == before
    assert sorted(path.name for path in elsewhere.iterdir()) == ["snapshots"]


def test_a_second_refresh_reproduces_the_first_row_for_row_and_keeps_the_newest_backups(refresh_root, runner) -> None:
    db_path = _refreshed_database(refresh_root, runner)
    backups = refresh_root / "data/output/backup"
    backups.mkdir(parents=True, exist_ok=True)
    for day in range(1, 8):
        (backups / f"202510{day:02d}-120000-stocky.db").write_bytes(b"old")
    (backups / "notes.txt").write_text("keep me", encoding="utf-8")

    def contents() -> dict[str, object]:
        # Every row of the tables built from the source files; Yahoo fields only by ticker, because a refetch
        # moves fetched_at.
        with sqlite3.connect(db_path) as con:
            tables = {
                table: sorted(con.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
                for table in ("consolidated", "indices", "bse_debt", "mutual_funds", "broker_symbols")
            }
            tables["yahoo_fields"] = sorted(row[0] for row in con.execute("SELECT yahoo_symbol FROM yahoo_fields"))
        return tables

    first = contents()
    assert all(first.values()), first
    assert _refresh(runner).exit_code == 0

    assert contents() == first
    kept = sorted(path.name for path in backups.iterdir() if path.name.endswith("-stocky.db"))
    assert len(kept) == 5
    assert kept[:4] == [f"202510{day:02d}-120000-stocky.db" for day in range(4, 8)]
    assert (backups / "notes.txt").read_text(encoding="utf-8") == "keep me"


def _leaf_commands():
    def walk(command, path):
        if hasattr(command, "commands"):
            for name, sub in command.commands.items():
                yield from walk(sub, [*path, name])
        else:
            yield path, command

    return list(walk(typer.main.get_command(app), []))


@pytest.mark.parametrize("path", [path for path, _ in _leaf_commands()], ids=" ".join)
def test_every_command_prints_its_help(runner, path) -> None:
    result = runner.invoke(app, [*path, "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.stdout


def test_every_command_that_opens_the_database_takes_db_path() -> None:
    without = {" ".join(path) for path, command in _leaf_commands() if "--db-path" not in _option_names(command)}

    # version opens nothing; the interactive menu always uses the default database.
    assert without == {"version", "interactive"}


def _option_names(command) -> set[str]:
    return {name for parameter in command.params for name in getattr(parameter, "opts", [])}


def _append_older(path) -> None:
    """Add a blank line, which no loader reads, and date the file a day before its last import."""
    mtime = path.stat().st_mtime
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    os.utime(path, (mtime - 86400, mtime - 86400))


def test_indices_import_warns_about_an_older_file_on_stderr_and_in_json(tmp_path, runner) -> None:
    db_path = tmp_path / "stocky.db"
    path = _write_cli_indices_csv(tmp_path / "instruments.csv")
    first = runner.invoke(app, ["indices", "import", "--file", str(path), "--db-path", str(db_path)])
    assert first.exit_code == 0, first.output
    assert "Warning" not in first.stderr
    _append_older(path)

    text = runner.invoke(app, ["indices", "import", "--file", str(path), "--db-path", str(db_path)])
    _append_older(path)
    as_json = runner.invoke(app, ["indices", "import", "--file", str(path), "--db-path", str(db_path), "--json"])

    assert text.exit_code == 0, text.output
    assert "Warning: instruments.csv (modified" in " ".join(text.stderr.split())
    assert "Warning" not in text.stdout
    assert len(json.loads(as_json.stdout)["warnings"]) == 1


def test_refresh_dry_run_warns_about_every_input_older_than_the_last_refresh(refresh_root, runner) -> None:
    _refreshed_database(refresh_root, runner)
    market = refresh_root / "data/marketData"
    older = [
        market / "zerodha/instruments.csv",
        market / "zerodha/mf_instruments.csv",
        market / "amfi/NAVAll.txt",
        market / "brokers/groww/instrument.csv",
        market / "brokers/aliceblue/NSE.csv",
        market / "brokers/aliceblue/BSE.csv",
    ]
    for path in older:
        _append_older(path)

    result = _refresh(runner, "--dry-run")
    as_json = json.loads(_refresh(runner, "--dry-run", "--json").stdout)

    assert result.exit_code == 0, result.output
    stderr = " ".join(result.stderr.split())
    assert "built the current table" in stderr  # the rebuild's Zerodha file
    for name in ("instruments.csv", "mf_instruments.csv", "NAVAll.txt", "instrument.csv", "NSE.csv", "BSE.csv"):
        assert f"Warning: {name} (modified" in stderr
    warnings = {step["name"]: step["result"] for step in as_json["steps"]}
    assert len(warnings["rebuild"]["warnings"]) == 1
    assert len(warnings["indices import"]["warnings"]) == 1
    assert len(warnings["mf import"]["warnings"]) == 2
    assert warnings["debt import"]["warnings"] == []
    assert [len(preview["warnings"]) for preview in warnings["brokers import"]] == [1, 0, 2]
