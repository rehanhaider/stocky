import json
import os
import re
import sqlite3

import pytest

import stocky.database as database
import stocky.yahoo as yahoo
from stocky.database import (
    CONSOLIDATED_TABLE,
    SCHEMA_VERSION,
    BackupPruneError,
    attach_yahoo_cache,
    backup_database,
    connect,
    decode_response_json,
    fetch_consolidated_symbols,
    has_sgb_rows,
    older_layout,
    prune_backups,
    read_available_yahoo_symbols,
    read_status,
    search_instruments,
    split_yahoo_symbol,
    write_schema_version,
    yahoo_cache_path,
)
from stocky.enrich import initialize_yahoo_fields
from stocky.yahoo import import_yahoo_json_cache, save_yahoo_response


def _seed_yahoo(db_path, yahoo_symbols: list[tuple[str, str, str]]) -> None:
    with connect(db_path) as con:
        attach_yahoo_cache(con, db_path)
        initialize_yahoo_fields(con)
        for yahoo_symbol, _, exchange in yahoo_symbols:
            save_yahoo_response(
                con,
                yahoo_symbol=yahoo_symbol,
                exchange=exchange,
                response={"price": 1},
                source="test",
                fetched_at="2026-10-01T00:00:00+00:00",
            )


def test_import_yahoo_json_cache_to_sqlite(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    reliance = {"RELIANCE.NS": {"quoteType": {"quoteType": "EQUITY", "longName": "Reliance Industries Limited"}}}
    (cache_dir / "RELIANCE.NS.json").write_text(json.dumps(reliance), encoding="utf-8")
    (cache_dir / "INFY.BO.json").write_text(
        json.dumps({"INFY.BO": {"quoteType": {"quoteType": "EQUITY", "shortName": "INFOSYS"}}}), encoding="utf-8"
    )
    db_path = tmp_path / "stocky.db"

    result = import_yahoo_json_cache(cache_dir, db_path)

    assert result.imported == 2
    assert result.skipped == 0
    assert read_available_yahoo_symbols(db_path) == {"RELIANCE.NS", "INFY.BO"}

    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert con.execute("SELECT yahoo_symbol, exchange, name FROM yahoo_fields ORDER BY 1").fetchall() == [
            ("INFY.BO", "BSE", "INFOSYS"),
            ("RELIANCE.NS", "NSE", "Reliance Industries Limited"),
        ]
        # The raw responses stay out of the database.
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 'yahoo_responses'").fetchall() == []
    with sqlite3.connect(yahoo_cache_path(db_path)) as con:
        stored_payload = con.execute(
            "SELECT response_json FROM yahoo_responses WHERE yahoo_symbol = 'RELIANCE.NS'"
        ).fetchone()[0]
    assert decode_response_json(stored_payload) == reliance


def test_read_available_yahoo_symbols_does_not_create_missing_table(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "legacy.db"
    seed_consolidated(db_path)

    assert read_available_yahoo_symbols(db_path) == set()

    with sqlite3.connect(db_path) as con:
        names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names == {"consolidated"}


def test_import_yahoo_json_cache_skips_bad_file(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "GOOD.NS.json").write_text(
        '{"GOOD.NS": {"quoteType": {"quoteType": "EQUITY", "longName": "Good Ltd"}}}', encoding="utf-8"
    )
    (cache_dir / "BAD.NS.json").write_text("not json", encoding="utf-8")
    (cache_dir / "VOLTAS.NS.json").write_text(
        '{"VOLTAS.NS": "For input string: \\"42525.0000000001\\""}', encoding="utf-8"
    )
    (cache_dir / "PAVNAIND.NS.json").write_text(
        '{"PAVNAIND.NS": {"quoteType": {"quoteType": "NONE"}}}', encoding="utf-8"
    )
    (cache_dir / "ENERGY.BO.json").write_text(
        '{"ENERGY.BO": {"quoteType": {"quoteType": "INDEX", "longName": "S&P BSE ENERGY"}}}', encoding="utf-8"
    )

    result = import_yahoo_json_cache(cache_dir, tmp_path / "stocky.db")

    assert result.imported == 1
    assert result.skipped == 4
    assert read_available_yahoo_symbols(tmp_path / "stocky.db") == {"GOOD.NS"}


def test_import_yahoo_json_cache_rejects_missing_dir_without_creating_database(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"

    with pytest.raises(FileNotFoundError, match="Yahoo JSON cache directory not found"):
        import_yahoo_json_cache(tmp_path / "missing", db_path)

    assert not db_path.exists()
    assert not yahoo_cache_path(db_path).exists()


def test_consolidated_table_name_is_the_db_contract(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    with sqlite3.connect(db_path) as con:
        assert con.execute(f"SELECT COUNT(*) FROM {CONSOLIDATED_TABLE}").fetchone()[0] == 4
    assert fetch_consolidated_symbols(db_path, key="yq_ns") == ["RELIANCE.NS", "INFY.NS"]


def test_older_consolidated_layout_asks_for_a_rebuild(tmp_path) -> None:
    db_path = tmp_path / "old.db"
    with sqlite3.connect(db_path) as con:
        con.execute(f"CREATE TABLE {CONSOLIDATED_TABLE} (isin TEXT, ins_type TEXT, zd_symbol TEXT, yq_symbol TEXT)")
        con.execute(f"INSERT INTO {CONSOLIDATED_TABLE} VALUES ('INE1', 'equity', 'RELIANCE', 'RELIANCE')")

    for read in (
        lambda: read_status(db_path),
        lambda: search_instruments("RELIANCE", db_path),
        lambda: fetch_consolidated_symbols(db_path, key="yq_bo"),
    ):
        with pytest.raises(RuntimeError, match="older layout without .*Run 'stocky rebuild'"):
            read()


def test_read_status_reports_the_schema_number_and_zero_for_a_file_written_before_it(
    tmp_path, seed_consolidated
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    assert read_status(db_path).schema_version == 0

    with connect(db_path) as con:
        write_schema_version(con, replaces_consolidated=True)
    assert read_status(db_path).schema_version == SCHEMA_VERSION


def test_layout_check_uses_the_schema_number_when_the_file_records_one(
    tmp_path, seed_consolidated, monkeypatch
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    with connect(db_path) as con:
        write_schema_version(con, replaces_consolidated=True)
    monkeypatch.setattr(database, "CONSOLIDATED_LAYOUT_VERSION", SCHEMA_VERSION + 1)

    for read in (
        lambda: read_status(db_path),
        lambda: search_instruments("RELIANCE", db_path),
        lambda: fetch_consolidated_symbols(db_path, key="yq_bo"),
    ):
        with pytest.raises(
            RuntimeError,
            match=rf"older layout \(schema {SCHEMA_VERSION}; this Stocky reads schema {SCHEMA_VERSION + 1} or later\)",
        ):
            read()


def test_layout_check_trusts_a_current_schema_number_over_the_columns(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with connect(db_path) as con:
        con.execute(f"CREATE TABLE {CONSOLIDATED_TABLE} (isin TEXT, zd_symbol TEXT)")
        assert older_layout(con) == "without ins_type, nse_symbol, bse_symbol, bse_sc_code, bse_sc_name, " + (
            "zd_ns, zd_bo, yq_ns, yq_bo"
        )
        write_schema_version(con, replaces_consolidated=True)
        assert older_layout(con) is None


def test_a_schema_bump_for_another_table_keeps_consolidated_readable(tmp_path, seed_consolidated, monkeypatch) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    with connect(db_path) as con:
        write_schema_version(con, replaces_consolidated=True)
    monkeypatch.setattr(database, "SCHEMA_VERSION", SCHEMA_VERSION + 1)

    assert read_status(db_path).schema_version == SCHEMA_VERSION
    assert search_instruments("RELIANCE", db_path).matches


def test_a_write_beside_an_older_consolidated_layout_keeps_the_file_unnumbered(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with connect(db_path) as con:
        con.execute(f"CREATE TABLE {CONSOLIDATED_TABLE} (isin TEXT, zd_symbol TEXT)")
        write_schema_version(con)
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    with pytest.raises(RuntimeError, match="older layout without ins_type"):
        search_instruments("RELIANCE", db_path)


def test_a_write_without_a_consolidated_table_records_the_schema_number(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with connect(db_path) as con:
        write_schema_version(con)
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_read_status_reports_counts_and_coverage(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_yahoo(
        db_path,
        [
            ("RELIANCE.NS", "RELIANCE", "NSE"),
            ("RELIANCE.BO", "RELIANCE", "BSE"),
        ],
    )

    status = read_status(db_path)

    assert status.consolidated_rows == 4
    assert status.ins_type_counts == {"equity": 4}
    assert {entry.column: entry.populated for entry in status.coverage} == {
        "isin": 4,
        "nse_symbol": 2,
        "bse_symbol": 3,
        "bse_sc_code": 3,
        "bse_sc_name": 4,
        "zd_ns": 3,
        "zd_bo": 3,
        "yq_ns": 2,
        "yq_bo": 2,
    }
    assert status.yahoo_rows == 2
    assert status.yahoo_exchange_counts == {"NSE": 1, "BSE": 1}
    assert status.yahoo_oldest_fetch is not None
    assert status.yahoo_newest_fetch is not None
    assert status.yahoo_cached_ns == 1
    assert status.yahoo_cached_bo == 1
    assert status.db_size_bytes > 0


def test_read_status_counts_cached_tickers_per_exchange_by_full_ticker(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [
            (
                "INE002A01018",
                "equity",
                "RELIANCE",
                "RELIANCE",
                "500325",
                "R",
                "RELIANCE",
                "RELIANCE",
                "RELIANCE.NS",
                "RELIANCE.BO",
            ),
            ("INE581X01021", "equity", "GLOBE", None, None, None, "GLOBE", None, "GLOBE.NS", None),
            ("INE198N01017", "equity", None, "CDG", "534796", "C", None, "CDG", None, "CDG.BO"),
        ],
    )
    _seed_yahoo(
        db_path,
        [
            ("RELIANCE.NS", "RELIANCE", "NSE"),
            ("GLOBE.NS", "GLOBE", "NSE"),
            ("CDG.BO", "CDG", "BSE"),
            # A different company's BSE ticker that shares Globe's bare symbol must not count.
            ("GLOBE.BO", "GLOBE", "BSE"),
            # A cached NSE ticker for a BSE-only share must not count either.
            ("CDG.NS", "CDG", "NSE"),
        ],
    )

    status = read_status(db_path)

    assert status.yahoo_cached_ns == 2
    assert status.yahoo_cached_bo == 1


def test_has_sgb_rows_reports_gold_bonds_in_the_consolidated_table(tmp_path, seed_consolidated) -> None:
    missing = tmp_path / "missing.db"
    assert has_sgb_rows(missing) is False
    assert not missing.exists()

    no_table = tmp_path / "empty.db"
    _seed_yahoo(no_table, [])
    assert has_sgb_rows(no_table) is False

    legacy = tmp_path / "legacy.db"
    with sqlite3.connect(legacy) as con:
        con.execute(f"CREATE TABLE {CONSOLIDATED_TABLE} (isin TEXT)")
    assert has_sgb_rows(legacy) is False

    equities = tmp_path / "equities.db"
    seed_consolidated(equities)
    assert has_sgb_rows(equities) is False

    with_sgb = tmp_path / "sgb.db"
    seed_consolidated(with_sgb, [("IN0020200286", "sgb", "SGBN28VIII", None, None, None, None, None, None, None)])
    assert has_sgb_rows(with_sgb) is True


def test_read_status_missing_db_raises_without_creating_file(tmp_path) -> None:
    db_path = tmp_path / "missing.db"

    with pytest.raises(FileNotFoundError):
        read_status(db_path)

    assert not db_path.exists()


def test_read_status_without_consolidated_table(tmp_path) -> None:
    db_path = tmp_path / "yahoo-only.db"
    _seed_yahoo(db_path, [("RELIANCE.NS", "RELIANCE", "NSE")])

    status = read_status(db_path)

    assert status.consolidated_rows == 0
    assert status.ins_type_counts == {}
    assert status.coverage == []
    assert status.yahoo_rows == 1
    assert status.yahoo_cached_ns == 0
    assert status.yahoo_cached_bo == 0


def test_read_status_without_yahoo_table(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "consolidated-only.db"
    seed_consolidated(db_path)

    status = read_status(db_path)

    assert status.consolidated_rows == 4
    assert status.yahoo_rows == 0
    assert status.yahoo_exchange_counts == {}
    assert status.yahoo_oldest_fetch is None
    assert status.yahoo_newest_fetch is None


def test_search_exact_symbol_is_case_insensitive(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("reliance", db_path)

    assert result.total == 1
    assert result.matches[0].isin == "INE002A01018"


def test_search_matches_name_fragment_and_bse_code(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    by_name = search_instruments("micron", db_path)
    assert [match.bse_symbol for match in by_name.matches] == ["20MICRONS"]

    by_code = search_instruments("500209", db_path)
    assert [match.nse_symbol for match in by_code.matches] == ["INFY"]


def test_search_matches_full_yahoo_and_zerodha_tickers(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    assert [match.isin for match in search_instruments("INFY.BO", db_path, exact=True).matches] == ["INE009A01021"]
    assert [match.isin for match in search_instruments("INFYBEES", db_path, exact=True).matches] == ["INE999Z01019"]


def test_search_ranks_exact_matches_first(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("INFY", db_path)

    assert result.total == 2
    assert result.matches[0].nse_symbol == "INFY"
    assert result.matches[1].zd_ns == "INFYBEES"


def test_search_exact_flag_disables_substring_matching(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    assert search_instruments("INFY", db_path, exact=True).total == 1
    assert search_instruments("INF", db_path, exact=True).total == 0


def test_search_falls_back_to_fuzzy_name_matching(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("RELIANC INDUSTRES", db_path)

    assert result.total == 1
    assert result.matches[0].isin == "INE002A01018"
    assert result.fuzzy is True


def test_search_fuzzy_name_word_outranks_short_symbol_collision(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [
            ("INE009A01021", "equity", "INFY", "INFY", "500209", "INFOSYS LTD", "INFY", "INFY", "INFY.NS", "INFY.BO"),
            ("INE001", "equity", "NOVIS", None, None, "NOVIS PHARMA", "NOVIS", None, "NOVIS.NS", None),
        ],
    )

    result = search_instruments("INFOSIS", db_path, limit=1)

    assert result.matches[0].isin == "INE009A01021"


def test_search_fuzzy_fallback_ignores_nonsense(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("ZXQWVUTSRQP", db_path)

    assert result.total == 0
    assert result.matches == []
    assert result.fuzzy is False


def test_search_exact_flag_never_uses_fuzzy_fallback(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("RELIANC INDUSTRES", db_path, exact=True)

    assert result.total == 0
    assert result.fuzzy is False


def test_search_fuzzy_orders_by_ratio_then_isin_and_applies_limit(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [
            ("INE003", "equity", None, None, None, "ALPHA INDUSTRIAL", "THREE", None, None, None),
            ("INE002", "equity", None, None, None, "ALPHA INDUSTRIES", "TWO", None, None, None),
            ("INE001", "equity", None, None, None, "ALPHA INDUSTRIES", "ONE", None, None, None),
        ],
    )

    result = search_instruments("ALPHA INDUSTRES", db_path, limit=2)

    assert result.total == 3
    assert [match.isin for match in result.matches] == ["INE001", "INE002"]
    assert result.fuzzy is True


def test_search_limit_truncates_but_reports_total(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = search_instruments("INE", db_path, limit=2)

    assert result.total == 4
    assert len(result.matches) == 2


def test_search_escapes_like_wildcards(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    assert search_instruments("%", db_path).total == 0
    assert search_instruments("_", db_path).total == 0


def test_search_rejects_blank_term_and_missing_table(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    with pytest.raises(ValueError):
        search_instruments("   ", db_path)

    yahoo_only = tmp_path / "yahoo_only.db"
    _seed_yahoo(yahoo_only, [])
    with pytest.raises(RuntimeError):
        search_instruments("INFY", yahoo_only)


def test_search_rejects_limit_below_one(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    with pytest.raises(ValueError, match="Limit must be at least 1"):
        search_instruments("INFY", db_path, limit=0)


def test_fetch_consolidated_symbols_limit_and_failures(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    assert fetch_consolidated_symbols(db_path, key="nse_symbol", limit=1) == ["RELIANCE"]

    with pytest.raises(ValueError, match="Unsupported symbol key"):
        fetch_consolidated_symbols(db_path, key="bad_key")
    with pytest.raises(FileNotFoundError, match="Database not found") as missing_db:
        fetch_consolidated_symbols(tmp_path / "missing.db", key="yq_ns")
    assert str(missing_db.value) == (
        f"Database not found: {(tmp_path / 'missing.db').resolve()}. Run 'stocky rebuild' first. "
        "To use an existing database, pass --db-path or run from the repository root."
    )

    yahoo_only = tmp_path / "yahoo-only.db"
    _seed_yahoo(yahoo_only, [])
    with pytest.raises(RuntimeError, match="does not exist"):
        fetch_consolidated_symbols(yahoo_only, key="yq_ns")


def test_split_yahoo_symbol_without_suffix_uses_unknown_exchange() -> None:
    assert split_yahoo_symbol("RELIANCE") == ("RELIANCE", "UNKNOWN")


def test_backup_database_copies_source_bytes(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    db_path.write_bytes(b"sqlite source bytes")

    backup_path = backup_database(db_path, tmp_path / "backups")

    assert backup_path is not None
    assert backup_path.exists()
    assert backup_path.read_bytes() == db_path.read_bytes()


def test_backup_database_returns_none_for_missing_source(tmp_path) -> None:
    backup_dir = tmp_path / "backups"

    assert backup_database(tmp_path / "missing.db", backup_dir) is None
    assert not backup_dir.exists()


def test_prune_backups_keeps_the_newest_by_timestamp(tmp_path) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    # Written newest first, so file times run opposite to the timestamps in the names.
    names = ["20260301-090000-stocky.db", "20260215-235959-stocky.db", "20260215-000000-stocky.db"]
    names += ["20260101-120000-stocky.db", "20251231-235959-stocky.db"]
    for name in names:
        (backup_dir / name).write_bytes(b"backup")

    removed = prune_backups(tmp_path / "stocky.db", backup_dir, keep=2)

    assert removed == [
        backup_dir / "20251231-235959-stocky.db",
        backup_dir / "20260101-120000-stocky.db",
        backup_dir / "20260215-000000-stocky.db",
    ]
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        "20260215-235959-stocky.db",
        "20260301-090000-stocky.db",
    ]


def test_prune_backups_ignores_files_that_are_not_backups_of_this_database(tmp_path, old_backups) -> None:
    backup_dir = tmp_path / "backups"
    backups = old_backups(backup_dir, "stocky.db", 3)
    unrelated = [
        "notes.txt",
        "stocky.db",
        "20250101-120000-other.db",
        "20250101-120000-x-stocky.db",
        "20250101-120000-stocky.db.tmp",
        "2025010-120000-stocky.db",
        "copy-20250101-120000-stocky.db",
    ]
    for name in unrelated:
        (backup_dir / name).write_text("keep me", encoding="utf-8")
    (backup_dir / "20240101-120000-stocky.db").mkdir()

    removed = prune_backups(backup_dir.parent / "stocky.db", backup_dir, keep=1)

    assert removed == backups[:2]
    assert sorted(path.name for path in backup_dir.iterdir()) == sorted(
        [*unrelated, "20240101-120000-stocky.db", backups[2].name]
    )


def test_prune_backups_removes_nothing_with_fewer_backups_than_kept(tmp_path, old_backups) -> None:
    backup_dir = tmp_path / "backups"
    backups = old_backups(backup_dir, "stocky.db", 3)

    assert prune_backups(tmp_path / "stocky.db", backup_dir, keep=5) == []
    assert prune_backups(tmp_path / "stocky.db", tmp_path / "missing", keep=5) == []
    assert all(path.exists() for path in backups)


@pytest.mark.parametrize("keep", [0, -1])
def test_prune_backups_rejects_keeping_fewer_than_one(tmp_path, old_backups, keep) -> None:
    backup_dir = tmp_path / "backups"
    backups = old_backups(backup_dir, "stocky.db", 2)

    with pytest.raises(ValueError, match="Keep at least 1 backup"):
        prune_backups(tmp_path / "stocky.db", backup_dir, keep=keep)
    assert all(path.exists() for path in backups)


def test_search_instruments_fuzzy_ranks_strongest_score_first(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(
        db_path,
        [
            (
                "INE467B01029",
                "equity",
                "TCS",
                "TCS",
                "532540",
                "TATA CONSULTANCY SERVICES LTD.",
                "TCS",
                "TCS",
                "TCS.NS",
                "TCS.BO",
            ),
            (
                "INE0QVA01016",
                "equity",
                "TRACXN",
                "TRACXN",
                "543638",
                "TRACXN TECHNOLOGIES LTD",
                "TRACXN",
                "TRACXN",
                "TRACXN.NS",
                "TRACXN.BO",
            ),
        ],
    )

    result = search_instruments("TCSX", db_path, limit=1)

    assert result.fuzzy is True
    assert [match.nse_symbol for match in result.matches] == ["TCS"]


def test_connect_commits_and_closes_when_its_with_block_ends(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with connect(db_path) as con:
        con.execute("CREATE TABLE items (value INTEGER)")
        con.execute("INSERT INTO items VALUES (1)")

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        con.execute("SELECT 1")
    with connect(db_path) as reader:
        assert reader.execute("SELECT value FROM items").fetchall() == [(1,)]


def test_connect_rolls_back_and_closes_when_its_with_block_raises(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with connect(db_path) as con:
        con.execute("CREATE TABLE items (value INTEGER)")

    with pytest.raises(RuntimeError, match="stop"), connect(db_path) as con:
        con.execute("INSERT INTO items VALUES (1)")
        raise RuntimeError("stop")

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        con.execute("SELECT 1")
    with connect(db_path) as reader:
        assert reader.execute("SELECT COUNT(*) FROM items").fetchone() == (0,)


def test_prune_backups_skips_a_backup_another_rebuild_already_removed(tmp_path, old_backups, monkeypatch) -> None:
    backup_dir = tmp_path / "backups"
    backups = old_backups(backup_dir, "stocky.db", 3)
    unlink = type(backups[0]).unlink

    def raced(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == backups[0]:
            raise FileNotFoundError(path)

    monkeypatch.setattr(type(backups[0]), "unlink", raced)

    assert prune_backups(tmp_path / "stocky.db", backup_dir, keep=1) == [backups[1]]
    assert sorted(backup_dir.iterdir()) == [backups[2]]


def test_a_failed_cache_import_rolls_the_schema_number_back_with_its_rows(tmp_path, monkeypatch) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    for symbol in ("INFY.BO", "RELIANCE.NS"):
        (cache_dir / f"{symbol}.json").write_text(
            json.dumps({symbol: {"quoteType": {"quoteType": "EQUITY", "shortName": symbol}}}),
            encoding="utf-8",
        )
    db_path = tmp_path / "stocky.db"
    upsert = yahoo.upsert_yahoo_response
    calls = []

    def failing(*args, **kwargs):
        calls.append(kwargs["yahoo_symbol"])
        if len(calls) == 2:
            raise RuntimeError("disk full")
        upsert(*args, **kwargs)

    monkeypatch.setattr(yahoo, "upsert_yahoo_response", failing)

    with pytest.raises(RuntimeError, match="disk full"):
        import_yahoo_json_cache(cache_dir, db_path)

    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM yahoo_fields").fetchone()[0] == 0
    with sqlite3.connect(yahoo_cache_path(db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM yahoo_responses").fetchone()[0] == 0


def test_an_empty_cache_import_records_no_schema_number(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    db_path = tmp_path / "stocky.db"

    assert import_yahoo_json_cache(cache_dir, db_path).imported == 0

    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0


def test_prune_backups_keeps_the_current_backup_when_older_names_sort_after_it(tmp_path, old_backups) -> None:
    # After the clock goes back, the backup just taken can carry an earlier time than ones already there.
    backup_dir = tmp_path / "backups"
    current = old_backups(backup_dir, "stocky.db", 1)[0]
    later = [backup_dir / f"2099010{day}-120000-stocky.db" for day in (1, 2)]
    for path in later:
        path.write_bytes(b"from before the clock went back")

    removed = prune_backups(tmp_path / "stocky.db", backup_dir, keep=2, current=current)

    assert removed == [later[0]]
    assert sorted(backup_dir.iterdir()) == [current, later[1]]


def test_prune_backups_reports_what_it_removed_before_a_failure(tmp_path, old_backups, monkeypatch) -> None:
    backup_dir = tmp_path / "backups"
    backups = old_backups(backup_dir, "stocky.db", 4)
    unlink = type(backups[0]).unlink

    def locked(path, *args, **kwargs):
        if path == backups[1]:
            raise PermissionError(13, "Permission denied")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(backups[0]), "unlink", locked)

    with pytest.raises(BackupPruneError, match="Permission denied") as error:
        prune_backups(tmp_path / "stocky.db", backup_dir, keep=1)

    assert error.value.removed == [backups[0], backups[2]]
    assert sorted(backup_dir.iterdir()) == [backups[1], backups[3]]


def test_a_database_away_from_the_backup_folder_marks_its_backups_with_its_path(tmp_path, old_backups) -> None:
    backup_dir = tmp_path / "project" / "data" / "output" / "backup"
    owner = backup_dir.parent / "stocky.db"
    owner.parent.mkdir(parents=True)
    owner.write_bytes(b"the folder's own database")
    elsewhere = tmp_path / "elsewhere" / "stocky.db"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"another database")

    foreign = backup_database(elsewhere, backup_dir)
    own = old_backups(backup_dir, "stocky.db", 3)

    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}-stocky\.db", foreign.name)
    assert prune_backups(owner, backup_dir, keep=1) == own[:2]
    assert sorted(backup_dir.iterdir()) == sorted([foreign, own[2]])


def test_prune_orphans_reports_the_committed_count_when_vacuum_fails(tmp_path, seed_consolidated, monkeypatch) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_yahoo(db_path, [("DELISTED.NS", "DELISTED", "NSE")])

    class NoVacuum(database.ClosingConnection):
        def execute(self, sql, *args):
            if sql == "VACUUM":
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *args)

    monkeypatch.setattr(database, "connect", lambda path: sqlite3.connect(path, factory=NoVacuum))

    with pytest.raises(database.OrphanVacuumError, match="disk is full") as error:
        database.prune_orphan_yahoo_responses(db_path)

    assert error.value.pruned == 1
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM yahoo_fields").fetchone()[0] == 0
    with sqlite3.connect(yahoo_cache_path(db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM yahoo_responses").fetchone()[0] == 0


def test_prune_orphans_without_a_cache_file_cleans_the_database_alone(tmp_path, seed_consolidated) -> None:
    # A fresh clone has the database but not the cache file, which Git ignores.
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    _seed_yahoo(db_path, [("DELISTED.NS", "DELISTED", "NSE"), ("INFY.NS", "INFY", "NSE")])
    yahoo_cache_path(db_path).unlink()

    assert database.prune_orphan_yahoo_responses(db_path) == 1

    assert read_available_yahoo_symbols(db_path) == {"INFY.NS"}
    assert not yahoo_cache_path(db_path).exists()


def test_the_cache_file_is_named_after_its_database(tmp_path) -> None:
    assert yahoo_cache_path(tmp_path / "stocky.db") == tmp_path / "stocky_yahoo_cache.db"
    assert yahoo_cache_path(tmp_path / "scratch.sqlite") == tmp_path / "scratch_yahoo_cache.db"


def test_only_a_rebuild_numbers_a_file_whose_consolidated_has_no_number(tmp_path, seed_consolidated) -> None:
    # A v2.0.0 file has every current column but older ins_type values, so the columns cannot vouch for it.
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    with connect(db_path) as con:
        write_schema_version(con)
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        write_schema_version(con, replaces_consolidated=True)
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        # Once numbered, other writes keep recording the number.
        write_schema_version(con)
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def _older_copy(path, *, days: int = 1) -> None:
    """Give path new content and a modification time ``days`` before its current one."""
    mtime = path.stat().st_mtime
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    os.utime(path, (mtime - days * 86400, mtime - days * 86400))


def _recorded_import(tmp_path):
    db_path = tmp_path / "stocky.db"
    source = tmp_path / "instruments.csv"
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    with database.connect(db_path) as con:
        database.record_import_provenance(con, "indices", [("zerodha_instruments", source, 1)])
    return db_path, source


def test_older_import_warnings_name_a_different_file_modified_before_the_recorded_one(tmp_path) -> None:
    db_path, source = _recorded_import(tmp_path)
    _older_copy(source)

    warnings = database.older_import_warnings(db_path, "indices", [("zerodha_instruments", source)])

    assert len(warnings) == 1
    assert warnings[0].startswith("instruments.csv (modified ")
    assert "is older than the instruments.csv that the current indices rows came from" in warnings[0]
    assert "Importing it replaces the indices rows with older ones." in warnings[0]


def test_older_import_warnings_accept_the_same_or_a_newer_file(tmp_path) -> None:
    db_path, source = _recorded_import(tmp_path)
    mtime = source.stat().st_mtime
    # The same content counts as current even with an older modification time.
    os.utime(source, (mtime - 86400, mtime - 86400))
    assert database.older_import_warnings(db_path, "indices", [("zerodha_instruments", source)]) == []

    _older_copy(source, days=-2)
    assert database.older_import_warnings(db_path, "indices", [("zerodha_instruments", source)]) == []


def test_older_import_warnings_need_a_record_and_write_nothing(tmp_path) -> None:
    db_path, source = _recorded_import(tmp_path)
    _older_copy(source)

    assert database.older_import_warnings(db_path, "bse_debt", [("zerodha_instruments", source)]) == []
    assert database.older_import_warnings(db_path, "indices", [("other_role", source)]) == []
    missing = tmp_path / "missing.db"
    assert database.older_import_warnings(missing, "indices", [("zerodha_instruments", source)]) == []
    assert not missing.exists()
