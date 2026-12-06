import hashlib
import os
import sqlite3
from datetime import date
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd
import pytest

import stocky.database as database
import stocky.pipeline as pipeline
from stocky import __version__
from stocky.database import (
    CONSOLIDATED_CHANGES_TABLE,
    CONSOLIDATED_COLUMNS,
    CONSOLIDATED_TABLE,
    PROVENANCE_BUILDS_TABLE,
    SCHEMA_VERSION,
    HistoryMatch,
    read_latest_provenance,
    search_instruments,
)
from stocky.pipeline import (
    RowChange,
    SourcePreview,
    build_consolidated_dataframe,
    diff_consolidated,
    load_bse_equities,
    load_nse_equities,
    load_zerodha_instruments,
    match_zerodha_symbols,
    match_zerodha_symbols_by_name,
    preview_sources,
    rebuild_database,
)


@pytest.fixture
def sgb_market_paths(tmp_path, market_csv_builder):
    paths = market_csv_builder(tmp_path / "inputs", trade_date=date(2026, 7, 17))
    paths.bse.write_text(
        "SctySrs,ISIN,FinInstrmId,TckrSymb,FinInstrmNm\n"
        "A,INE002A01018,500325,RELIANCE,RELIANCE INDUSTRIES\n"
        "E,INF204KB14I2,590103,GOLDBEES,GOLD ETF\n"
        "G,IN0020200286,800001,SGBN28VIII,SOVEREIGN GOLD BOND\n"
        "G,IN0020220029,800002,SGBMAR30,SOVEREIGN GOLD BOND BSE ONLY\n"
        "G,IN0020200096,800003,92GS2030,GOVERNMENT SECURITY\n"
        "F,IN0000000001,800004,SGBEXCLUDED,EXCLUDED FIXED INCOME\n",
        encoding="utf-8",
    )
    with ZipFile(paths.nse, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(
            paths.nse.stem,
            "SctySrs,ISIN,FinInstrmId,TckrSymb\n"
            "EQ,INE002A01018,2885,RELIANCE\n"
            "EQ,INF204KB14I2,14428,GOLDBEES\n"
            "GB,IN0020200286,1342,SGBN28VIII\n"
            "GB,IN0020210319,2000,SGBJAN29\n"
            "SM,INE000000002,3000,SMESTOCK\n",
        )
    paths.zerodha.write_text(
        "segment,exchange_token,tradingsymbol\n"
        "NSE,2885,RELIANCE\n"
        "BSE,500325,RELIANCE\n"
        "NSE,14428,GOLDBEES\n"
        "BSE,590103,GOLDBEES\n"
        "NSE,1342,SGBN28VIII-GB\n"
        "BSE,800001,SGBN28VIII\n"
        "NSE,2001,SGBJAN29-GB\n"
        "BSE,800002,SGBMAR30\n",
        encoding="utf-8",
    )
    return paths


@pytest.mark.parametrize("include_sgb", [False, True])
def test_build_consolidated_dataframe_labels_inf_as_etf(sgb_market_paths, include_sgb) -> None:
    paths = sgb_market_paths

    result = build_consolidated_dataframe(
        bse_equities=load_bse_equities(paths.bse, include_sgb=include_sgb),
        nse_equities=load_nse_equities(paths.nse, include_sgb=include_sgb),
        zerodha_instruments=load_zerodha_instruments(paths.zerodha),
        include_sgb=include_sgb,
    )

    assert result.loc["INF204KB14I2", "ins_type"] == "etf"
    assert result.loc["INE002A01018", "ins_type"] == "equity"
    assert list(result.columns) == [column for column in CONSOLIDATED_COLUMNS if column != "isin"]


@pytest.mark.parametrize("exchange", ["nse", "bse"])
def test_build_consolidated_dataframe_labels_exchange_only_etfs(sgb_market_paths, exchange) -> None:
    bse = load_bse_equities(sgb_market_paths.bse)
    nse = load_nse_equities(sgb_market_paths.nse)
    if exchange == "nse":
        bse = bse[bse["isin"] != "INF204KB14I2"]
    else:
        nse = nse[nse["isin"] != "INF204KB14I2"]

    result = build_consolidated_dataframe(
        bse_equities=bse, nse_equities=nse, zerodha_instruments=load_zerodha_instruments(sgb_market_paths.zerodha)
    )

    assert result.loc["INF204KB14I2", "ins_type"] == "etf"


def test_rebuild_database_includes_sgbs_and_merges_on_isin(sgb_market_paths, tmp_path) -> None:
    db_path = tmp_path / "stocky.db"

    result = rebuild_database(sgb_market_paths, db_path=db_path, include_sgb=True, backup=False)

    assert result.rows == 5
    with sqlite3.connect(db_path) as con:
        rows = pd.read_sql("SELECT * FROM consolidated", con).set_index("isin")
    assert rows["ins_type"].value_counts().to_dict() == {"sgb": 3, "equity": 1, "etf": 1}
    assert rows.loc["IN0020200286", ["nse_symbol", "bse_symbol", "zd_ns", "zd_bo", "yq_ns", "yq_bo"]].tolist() == [
        "SGBN28VIII",
        "SGBN28VIII",
        "SGBN28VIII-GB",
        "SGBN28VIII",
        "SGBN28VIII.NS",
        "SGBN28VIII.BO",
    ]
    assert rows.loc["IN0020210319", "zd_ns"] == "SGBJAN29-GB"
    assert pd.isna(rows.loc["IN0020210319", "bse_symbol"])
    assert rows.loc["IN0020220029", "zd_bo"] == "SGBMAR30"
    assert pd.isna(rows.loc["IN0020220029", "nse_symbol"])
    assert "IN0020200096" not in rows.index
    assert "IN0000000001" not in rows.index


@pytest.mark.parametrize("existing_sgbs", [False, True])
def test_rebuild_database_excludes_sgbs_by_default(sgb_market_paths, tmp_path, existing_sgbs) -> None:
    db_path = tmp_path / "stocky.db"
    if existing_sgbs:
        rebuild_database(sgb_market_paths, db_path=db_path, include_sgb=True, backup=False)

    rebuild_database(sgb_market_paths, db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin, ins_type FROM consolidated ORDER BY isin").fetchall() == [
            ("INE002A01018", "equity"),
            ("INF204KB14I2", "etf"),
        ]


@pytest.mark.parametrize("exchange", ["bse", "nse"])
def test_rebuild_database_include_sgb_rejects_either_legacy_file(
    sgb_market_paths, market_csv_builder, tmp_path, exchange
) -> None:
    # Legacy columns under the same trade date's name, so the pair passes the trade-date check. The NSE
    # file drops .zip, which the name allows, because it holds plain CSV text.
    legacy = market_csv_builder(tmp_path / "legacy", trade_date=date(2026, 7, 17))
    paths = sgb_market_paths
    legacy_path = getattr(legacy, exchange)
    if exchange == "nse":
        legacy_path = legacy_path.rename(legacy_path.with_suffix(""))
    paths = type(paths)(**{**vars(paths), exchange: legacy_path})
    db_path = tmp_path / "stocky.db"

    with pytest.raises(ValueError, match="--include-sgb needs UDiFF bhavcopies") as error:
        rebuild_database(paths, db_path=db_path, include_sgb=True, backup=False)

    assert str(legacy_path) in str(error.value)
    assert not db_path.exists()


def test_rebuild_database_dry_run_with_sgbs_reports_additions_and_etf_relabels(sgb_market_paths, tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    rebuild_database(sgb_market_paths, db_path=db_path, backup=False)
    with sqlite3.connect(db_path) as con:
        con.execute("UPDATE consolidated SET ins_type = 'equity'")
    before = db_path.read_bytes()

    result = rebuild_database(
        sgb_market_paths, db_path=db_path, include_sgb=True, dry_run=True, backup_dir=tmp_path / "backups"
    )

    assert result.diff is not None
    assert (result.diff.added, result.diff.changed, result.diff.removed, result.diff.unchanged) == (3, 1, 0, 1)
    assert result.diff.column_changes == {"ins_type": 1}
    assert result.diff.sample_changed == [RowChange(isin="INF204KB14I2", changes={"ins_type": ("equity", "etf")})]
    assert {row["ins_type"] for row in result.diff.sample_added} == {"sgb"}
    assert db_path.read_bytes() == before
    assert not (tmp_path / "backups").exists()


def test_match_zerodha_symbols_by_name_uses_gb_suffix_after_equity_suffixes() -> None:
    zerodha = pd.DataFrame(
        [
            {"segment": "NSE", "exchange_token": str(index), "tradingsymbol": symbol}
            for index, symbol in enumerate(
                ["SGBN28VIII-GB", "FIRST", "FIRST-GB", "SECOND-BE", "SECOND-GB", "THIRD-BZ", "THIRD-GB"]
            )
        ]
        + [{"segment": "BSE", "exchange_token": "99", "tradingsymbol": "BSEONLY-GB"}]
    )

    result = match_zerodha_symbols_by_name(
        pd.Series(["SGBN28VIII", "FIRST", "SECOND", "THIRD", "BSEONLY", None, ""]), zerodha, "NSE"
    )

    assert result[:4].tolist() == ["SGBN28VIII-GB", "FIRST", "SECOND-BE", "THIRD-BZ"]
    assert result[4:].isna().all()


def test_build_consolidated_dataframe_fills_each_exchange_only_where_it_lists_the_isin() -> None:
    bse = pd.DataFrame(
        [
            {"isin": "INE002A01018", "bse_sc_code": "500325", "bse_symbol": "RELIANCE", "bse_sc_name": "RELIANCE"},
            {"isin": "INE198N01017", "bse_sc_code": "534796", "bse_symbol": "CDG", "bse_sc_name": "CDG PETCHEM"},
        ]
    )
    nse = pd.DataFrame(
        [
            {"isin": "INE002A01018", "nse_symbol": "RELIANCE", "nse_token": "2885"},
            {"isin": "INE581X01021", "nse_symbol": "GLOBE", "nse_token": "1111"},
            {"isin": "INE593W01028", "nse_symbol": "FOCUS", "nse_token": "2222"},
        ]
    )
    zerodha = pd.DataFrame(
        [
            {"segment": "NSE", "exchange_token": "2885", "tradingsymbol": "RELIANCE"},
            {"segment": "BSE", "exchange_token": "500325", "tradingsymbol": "RELIANCE"},
            {"segment": "NSE", "exchange_token": "1111", "tradingsymbol": "GLOBE"},
            {"segment": "BSE", "exchange_token": "534796", "tradingsymbol": "CDG"},
            {"segment": "NSE", "exchange_token": "2222", "tradingsymbol": "FOCUS-BE"},
            # A different company that BSE lists under the NSE share's symbol.
            {"segment": "BSE", "exchange_token": "999999", "tradingsymbol": "FOCUS"},
        ]
    )

    result = build_consolidated_dataframe(bse_equities=bse, nse_equities=nse, zerodha_instruments=zerodha)

    columns = ["nse_symbol", "bse_symbol", "zd_ns", "zd_bo", "yq_ns", "yq_bo"]
    rows = result[columns].astype(object).where(result[columns].notna(), None).to_dict("index")
    assert rows == {
        "INE002A01018": {
            "nse_symbol": "RELIANCE",
            "bse_symbol": "RELIANCE",
            "zd_ns": "RELIANCE",
            "zd_bo": "RELIANCE",
            "yq_ns": "RELIANCE.NS",
            "yq_bo": "RELIANCE.BO",
        },
        "INE581X01021": {
            "nse_symbol": "GLOBE",
            "bse_symbol": None,
            "zd_ns": "GLOBE",
            "zd_bo": None,
            "yq_ns": "GLOBE.NS",
            "yq_bo": None,
        },
        "INE198N01017": {
            "nse_symbol": None,
            "bse_symbol": "CDG",
            "zd_ns": None,
            "zd_bo": "CDG",
            "yq_ns": None,
            "yq_bo": "CDG.BO",
        },
        "INE593W01028": {
            "nse_symbol": "FOCUS",
            "bse_symbol": None,
            "zd_ns": "FOCUS-BE",
            "zd_bo": None,
            "yq_ns": "FOCUS.NS",
            "yq_bo": None,
        },
    }
    assert list(result.columns) == [
        "ins_type",
        "nse_symbol",
        "bse_symbol",
        "bse_sc_code",
        "bse_sc_name",
        "zd_ns",
        "zd_bo",
        "yq_ns",
        "yq_bo",
    ]


def test_load_nse_equities_supports_udiff_zip(tmp_path) -> None:
    zip_path = tmp_path / "BhavCopy_NSE_CM_0_0_0_20260522_F_0000.csv.zip"
    csv_name = "BhavCopy_NSE_CM_0_0_0_20260522_F_0000.csv"
    csv_content = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,ClsPric\n"
        "2026-05-22,2026-05-22,CM,NSE,STK,1,INE002A01018,RELIANCE,EQ,100.00\n"
        "2026-05-22,2026-05-22,CM,NSE,STK,2,INE111B01023,63MOONS,BE,250.00\n"
        "2026-05-22,2026-05-22,CM,NSE,STK,3,IN0020200104,SGBJUN28,GB,15783.00\n"
    )
    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as zip_file:
        zip_file.writestr(csv_name, csv_content)

    result = load_nse_equities(zip_path)

    assert result.to_dict("records") == [
        {"isin": "INE002A01018", "nse_symbol": "RELIANCE", "nse_token": "1"},
        {"isin": "INE111B01023", "nse_symbol": "63MOONS", "nse_token": "2"},
    ]


def test_load_bse_equities_udiff_excludes_fixed_income_and_gilts(tmp_path) -> None:
    csv_path = tmp_path / "BhavCopy_BSE_CM_0_0_0_20260717_F_0000.CSV"
    csv_path.write_text(
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,FinInstrmNm,ClsPric\n"
        "2026-07-17,2026-07-17,CM,BSE,STK,500002,INE117A01022,ABB,A,ABB INDIA LIMITED,7509.85\n"
        "2026-07-17,2026-07-17,CM,BSE,STK,538565,INE111B01023,63MOONS,T,63 MOONS TECHNOLOGIES,250.00\n"
        "2026-07-17,2026-07-17,CM,BSE,STK,975840,INE528G08394,915YESBANK28,F,YES BANK PERPETUAL BOND,100.00\n"
        "2026-07-17,2026-07-17,CM,BSE,STK,800403,IN0020200104,SGBJUN28,G,SOVEREIGN GOLD BOND,15783.00\n",
        encoding="utf-8",
    )

    result = load_bse_equities(csv_path)

    assert result.to_dict("records") == [
        {"isin": "INE117A01022", "bse_sc_code": "500002", "bse_symbol": "ABB", "bse_sc_name": "ABB INDIA LIMITED"},
        {
            "isin": "INE111B01023",
            "bse_sc_code": "538565",
            "bse_symbol": "63MOONS",
            "bse_sc_name": "63 MOONS TECHNOLOGIES",
        },
    ]


def test_load_nse_equities_legacy_includes_trade_for_trade_series(tmp_path) -> None:
    csv_path = tmp_path / "NSE-cm03MAY2021bhav.csv"
    csv_path.write_text(
        "SYMBOL,SERIES,OPEN,CLOSE,ISIN\n"
        "RELIANCE,EQ,1900.00,1994.45,INE002A01018\n"
        "63MOONS,BE,90.00,94.50,INE111B01023\n"
        "ARCOTECH,BZ,2.10,2.15,INE574I01035\n"
        "SMESTOCK,SM,50.00,51.00,INE999A01010\n"
        "SGBJUN28,GB,4700.00,4710.00,IN0020200104\n",
        encoding="utf-8",
    )

    result = load_nse_equities(csv_path)

    assert result.to_dict("records") == [
        {"isin": "INE002A01018", "nse_symbol": "RELIANCE", "nse_token": None},
        {"isin": "INE111B01023", "nse_symbol": "63MOONS", "nse_token": None},
        {"isin": "INE574I01035", "nse_symbol": "ARCOTECH", "nse_token": None},
    ]


def test_load_nse_equities_rejects_unknown_columns(tmp_path) -> None:
    csv_path = tmp_path / "nse.csv"
    csv_path.write_text("UNKNOWN,OTHER\nvalue,other\n", encoding="utf-8")

    with pytest.raises(ValueError, match="NSE bhavcopy is missing required columns"):
        load_nse_equities(csv_path)


def test_load_bse_equities_legacy_filters_sc_type_q(tmp_path) -> None:
    csv_path = tmp_path / "bse.csv"
    csv_path.write_text(
        "SC_TYPE,ISIN_CODE,SC_CODE,SC_NAME\n"
        "Q,INE002A01018,500325,RELIANCE INDUSTRIES\n"
        "F,INE000F01000,900000,EXCLUDED BOND\n",
        encoding="utf-8",
    )

    result = load_bse_equities(csv_path)

    assert result.to_dict("records") == [
        {"isin": "INE002A01018", "bse_sc_code": "500325", "bse_sc_name": "RELIANCE INDUSTRIES", "bse_symbol": None}
    ]


def test_load_bse_equities_rejects_unknown_columns(tmp_path) -> None:
    csv_path = tmp_path / "bse.csv"
    csv_path.write_text("UNKNOWN,OTHER\nvalue,other\n", encoding="utf-8")

    with pytest.raises(ValueError, match="BSE bhavcopy is missing required columns"):
        load_bse_equities(csv_path)


def test_build_consolidated_dataframe_keeps_exchange_only_isins_without_zerodha_matches() -> None:
    bse = pd.DataFrame(
        [{"isin": "BSE_ONLY", "bse_sc_code": "500001", "bse_symbol": "BSEONLY", "bse_sc_name": "BSE ONLY"}]
    )
    nse = pd.DataFrame([{"isin": "NSE_ONLY", "nse_symbol": "NSEONLY", "nse_token": "1"}])
    zerodha = pd.DataFrame(columns=["segment", "exchange_token", "tradingsymbol"])

    result = build_consolidated_dataframe(bse_equities=bse, nse_equities=nse, zerodha_instruments=zerodha)

    assert set(result.index) == {"BSE_ONLY", "NSE_ONLY"}
    assert pd.isna(result.loc["BSE_ONLY", "nse_symbol"])
    assert pd.isna(result.loc["NSE_ONLY", "bse_sc_code"])
    assert pd.isna(result.loc["BSE_ONLY", "zd_bo"])
    assert pd.isna(result.loc["NSE_ONLY", "zd_ns"])
    assert pd.isna(result.loc["BSE_ONLY", "yq_ns"])
    assert result.loc["BSE_ONLY", "yq_bo"] == "BSEONLY.BO"
    assert result.loc["NSE_ONLY", "yq_ns"] == "NSEONLY.NS"
    assert pd.isna(result.loc["NSE_ONLY", "yq_bo"])


def _rebuild_both_ways(paths, db_path, **options):
    """Run a dry run and a write with the same inputs, returning the two errors they raise."""
    errors = []
    for dry_run in (True, False):
        with pytest.raises(ValueError) as error:
            rebuild_database(paths, db_path=db_path, backup=False, dry_run=dry_run, **options)
        errors.append(str(error.value))
    return errors


def test_rebuild_database_rejects_bhavcopies_from_different_trade_dates(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    older = market_csv_builder(tmp_path / "inputs", trade_date=date(2021, 5, 3))
    newer = market_csv_builder(tmp_path / "inputs", trade_date=date(2026, 7, 17))
    paths = type(older)(bse=newer.bse, nse=older.nse, zerodha=older.zerodha)
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    before = db_path.read_bytes()

    for message in _rebuild_both_ways(paths, db_path):
        assert "different trade dates" in message
        assert f"BSE {newer.bse.name} is from 2026-07-17" in message
        assert f"NSE {older.nse.name} is from 2021-05-03" in message
    assert db_path.read_bytes() == before


@pytest.mark.parametrize("exchange", ["bse", "nse"])
def test_rebuild_database_rejects_a_bhavcopy_name_without_a_trade_date(tmp_path, market_csv_builder, exchange) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    renamed = getattr(paths, exchange).rename(tmp_path / "inputs" / f"{exchange}-download.csv")
    paths = type(paths)(**{**vars(paths), exchange: renamed})
    db_path = tmp_path / "stocky.db"

    for message in _rebuild_both_ways(paths, db_path):
        assert f"Cannot read the trade date from the name of the {exchange.upper()} bhavcopy {renamed.name}" in message
        assert "rename each file to its exchange's standard name" in message
        assert "BhavCopy_BSE_CM_0_0_0_YYYYMMDD_F_0000.CSV" in message
    assert not db_path.exists()


@pytest.mark.parametrize(
    ("bse_rows", "nse_rows", "expected"),
    [
        (
            "F,INE000F01000,900000,EXCLUDED BOND\n",
            "EXCLUDED,GB,IN0000000000\n",
            "The rebuilt table has no rows.",
        ),
        (
            "Q,,500001,BLANKCO\nQ,INE002A01018,500325,RELIANCE\n",
            "NOISIN,EQ,\nRELIANCE,EQ,INE002A01018\n",
            "The rebuilt table has 1 row with no ISIN: NSE NOISIN / BSE 500001 BLANKCO.",
        ),
        (
            "Q,INE002A01018,500325,RELIANCE\nQ,INE002A01018,500326,RELIANCE PP\nQ,INE009A01021,500209,INFY\n"
            "Q,INE009A01021,500210,INFY PP\n",
            "RELIANCE,EQ,INE002A01018\n",
            "The rebuilt table has 2 ISINs on more than one row: INE002A01018, INE009A01021.",
        ),
    ],
    ids=["empty", "blank-isin", "duplicate-isins"],
)
def test_rebuild_database_rejects_an_invalid_rebuilt_table(
    tmp_path, market_csv_builder, seed_consolidated, bse_rows, nse_rows, expected
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    paths.bse.write_text("SC_TYPE,ISIN_CODE,SC_CODE,SC_NAME\n" + bse_rows, encoding="utf-8")
    paths.nse.write_text("SYMBOL,SERIES,ISIN\n" + nse_rows, encoding="utf-8")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    before = db_path.read_bytes()
    stages = []

    for message in _rebuild_both_ways(paths, db_path, progress=stages.append):
        assert expected in message
    assert db_path.read_bytes() == before
    assert "Backing up database" not in stages
    assert "Writing consolidated table" not in stages


def test_rebuild_database_warns_when_inputs_are_older_than_the_current_build(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"
    newer = market_csv_builder(tmp_path / "newer", trade_date=date(2021, 9, 30))
    older = market_csv_builder(tmp_path / "older", trade_date=date(2021, 5, 3))

    assert rebuild_database(older, db_path=db_path, dry_run=True).warnings == []
    assert rebuild_database(newer, db_path=db_path, backup=False).warnings == []
    assert rebuild_database(newer, db_path=db_path, dry_run=True).warnings == []

    planned = rebuild_database(older, db_path=db_path, dry_run=True)
    written = rebuild_database(older, db_path=db_path, backup=False)

    expected = [
        "These bhavcopies are from 2021-05-03, older than the 2021-09-30 bhavcopies that built the current table. "
        "A rebuild replaces newer listings with older ones."
    ]
    assert planned.warnings == expected
    assert written.warnings == expected
    assert rebuild_database(newer, db_path=db_path, dry_run=True).warnings == []


def test_rebuild_database_does_not_warn_without_dated_provenance(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, dry_run=True)

    assert result.diff.current_provenance is None
    assert result.warnings == []


def test_rebuild_database_dry_run_does_not_create_database(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "fresh.db"

    result = rebuild_database(paths, db_path=db_path, backup_dir=tmp_path / "backups", dry_run=True)

    assert result.rows == 1
    assert result.dry_run is True
    assert result.backup_path is None
    assert not db_path.exists()


def test_rebuild_database_dry_run_leaves_existing_database_untouched(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "legacy.db"
    seed_consolidated(db_path)
    before = db_path.read_bytes()

    result = rebuild_database(paths, db_path=db_path, backup_dir=tmp_path / "backups", dry_run=True)

    assert result.dry_run is True
    assert db_path.read_bytes() == before
    assert not (tmp_path / "backups").exists()


def test_rebuild_database_replaces_consolidated_table_without_backup(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, backup=False)

    with sqlite3.connect(db_path) as con:
        rows = con.execute(f"SELECT isin, zd_ns, zd_bo, yq_ns, yq_bo FROM {CONSOLIDATED_TABLE}").fetchall()
    # The fixture writes legacy files: no NSE token, so zd_ns comes from the NSE symbol, and no BSE
    # trading symbol, so yq_bo stays empty.
    assert rows == [("INE002A01018", "RELIANCE", "RELIANCE", "RELIANCE.NS", None)]
    assert result.backup_path is None
    assert not backup_dir.exists()


def test_rebuild_database_records_the_schema_number_with_the_table(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    rebuild_database(paths, db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_failed_rebuild_write_leaves_the_schema_number_unset(
    tmp_path, market_csv_builder, seed_consolidated, monkeypatch
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    with sqlite3.connect(db_path) as con:
        before = con.execute(f"SELECT * FROM {CONSOLIDATED_TABLE} ORDER BY isin").fetchall()

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("write failed")

    monkeypatch.setattr(pipeline, "record_build_provenance", fail)
    with pytest.raises(sqlite3.OperationalError, match="write failed"):
        rebuild_database(paths, db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        assert con.execute(f"SELECT * FROM {CONSOLIDATED_TABLE} ORDER BY isin").fetchall() == before
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0


@pytest.mark.parametrize("backup_dir_blocked", [False, True])
def test_rebuild_database_first_rebuild_skips_backup(tmp_path, market_csv_builder, backup_dir_blocked) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "output" / "stocky.db"
    backup_dir = tmp_path / "backups"
    if backup_dir_blocked:
        blocked = tmp_path / "blocked"
        blocked.write_text("Not a directory", encoding="utf-8")
        backup_dir = blocked / "backups"

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, backup=True)

    assert result.backup_path is None
    assert not backup_dir.exists()
    assert result.rows == 1
    assert result.dry_run is False
    with sqlite3.connect(db_path) as con:
        assert con.execute(f"SELECT isin FROM {CONSOLIDATED_TABLE}").fetchall() == [("INE002A01018",)]


def test_rebuild_database_backs_up_existing_table_before_overwrite(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    before = db_path.read_bytes()

    result = rebuild_database(paths, db_path=db_path, backup_dir=tmp_path / "backups", backup=True)

    assert result.backup_path is not None
    assert result.backup_path.exists()
    assert result.backup_path.read_bytes() == before
    with sqlite3.connect(result.backup_path) as backup_con:
        backup_rows = backup_con.execute(f"SELECT COUNT(*) FROM {CONSOLIDATED_TABLE}").fetchone()[0]
    with sqlite3.connect(db_path) as live_con:
        live_rows = live_con.execute(f"SELECT COUNT(*) FROM {CONSOLIDATED_TABLE}").fetchone()[0]
    assert backup_rows == 4
    assert live_rows == 1


def test_rebuild_database_leaves_a_shared_backup_folder_alone_for_a_database_elsewhere(
    tmp_path, market_csv_builder, seed_consolidated, old_backups
) -> None:
    # The backup folder does not follow --db-path: another stocky.db backs up beside these, under the same names.
    paths = market_csv_builder(tmp_path / "inputs")
    backup_dir = tmp_path / "project" / "data" / "output" / "backup"
    others = old_backups(backup_dir, "stocky.db", 7)
    db_path = tmp_path / "elsewhere" / "stocky.db"
    db_path.parent.mkdir()
    seed_consolidated(db_path)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, keep_backups=1)

    assert result.removed_backups == []
    assert set(others) < set(backup_dir.iterdir())
    assert result.backup_path in set(backup_dir.iterdir())


def test_rebuild_database_reports_a_failed_prune_as_a_warning_after_writing(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old_backups(backup_dir, db_path.name, 7)

    def refuse(*args, **kwargs):
        raise PermissionError("backup folder is read-only")

    monkeypatch.setattr(pipeline, "prune_backups", refuse)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir)

    assert result.removed_backups == []
    assert result.warnings == [
        f"The rebuild was written, but removing old backups in {backup_dir} failed: backup folder is read-only"
    ]
    with sqlite3.connect(db_path) as con:
        assert con.execute(f"SELECT isin FROM {CONSOLIDATED_TABLE}").fetchall() == [("INE002A01018",)]


def test_rebuild_database_keeps_the_newest_backups_after_a_successful_write(
    tmp_path, market_csv_builder, seed_consolidated, old_backups
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old = old_backups(backup_dir, db_path.name, 7)
    unrelated = backup_dir / "notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, keep_backups=3)

    # The new backup counts toward the three kept.
    assert result.removed_backups == old[:5]
    assert result.backup_path is not None
    assert sorted(backup_dir.iterdir()) == sorted([*old[5:], result.backup_path, unrelated])


def test_rebuild_database_keeps_five_backups_by_default(
    tmp_path, market_csv_builder, seed_consolidated, old_backups
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old = old_backups(backup_dir, db_path.name, 7)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir)

    assert result.removed_backups == old[:3]
    assert sorted(backup_dir.iterdir()) == sorted([*old[3:], result.backup_path])


@pytest.mark.parametrize("options", [{"dry_run": True}, {"backup": False}])
def test_rebuild_database_removes_no_backups_on_a_dry_run_or_without_backup(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, options
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old = old_backups(backup_dir, db_path.name, 7)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, keep_backups=1, **options)

    assert result.removed_backups == []
    assert sorted(backup_dir.iterdir()) == old


def test_rebuild_database_removes_no_backups_when_the_write_fails(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old = old_backups(backup_dir, db_path.name, 7)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("stocky.pipeline.write_consolidated_table", fail)

    with pytest.raises(sqlite3.OperationalError):
        rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, keep_backups=1)

    # The backup taken before the failed write stays too.
    remaining = sorted(backup_dir.iterdir())
    assert remaining[:7] == old
    assert len(remaining) == 8


@pytest.mark.parametrize("keep", [0, -2])
def test_rebuild_database_rejects_keeping_fewer_than_one_backup_before_writing(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, keep
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    before = db_path.read_bytes()
    old = old_backups(backup_dir, db_path.name, 2)

    with pytest.raises(ValueError, match="Keep at least 1 backup"):
        rebuild_database(paths, db_path=db_path, backup_dir=backup_dir, keep_backups=keep)

    assert db_path.read_bytes() == before
    assert sorted(backup_dir.iterdir()) == old


def test_load_zerodha_instruments_filters_segments_and_normalizes_tokens(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")

    result = load_zerodha_instruments(paths.zerodha)

    assert result.to_dict("records") == [
        {"segment": "NSE", "exchange_token": "123", "tradingsymbol": "RELIANCE"},
        {"segment": "BSE", "exchange_token": "500325", "tradingsymbol": "RELIANCE"},
    ]


def test_load_zerodha_instruments_strips_spaces_from_the_columns_it_keeps(tmp_path) -> None:
    path = tmp_path / "instruments.csv"
    path.write_text(
        "instrument_token,exchange_token,tradingsymbol,name,segment\n"
        "1, 500325 , RELIANCE ,  RELIANCE INDUSTRIES ,BSE \n"
        "2,9,NIFTY,NIFTY 50,INDICES\n",
        encoding="utf-8",
    )

    result = load_zerodha_instruments(path)

    assert result.to_dict("records") == [{"segment": "BSE", "exchange_token": "500325", "tradingsymbol": "RELIANCE"}]


def test_load_zerodha_instruments_requires_expected_columns(tmp_path) -> None:
    path = tmp_path / "instruments.csv"
    path.write_text("segment,tradingsymbol\nNSE,RELIANCE\n", encoding="utf-8")

    with pytest.raises(ValueError, match="missing required columns: exchange_token"):
        load_zerodha_instruments(path)


def test_match_zerodha_symbols_reads_only_the_named_segment() -> None:
    zerodha = pd.DataFrame(
        [
            {"segment": "NSE", "exchange_token": "500325", "tradingsymbol": "NSE-ONLY-TOKEN-CLASH"},
            {"segment": "BSE", "exchange_token": "500325", "tradingsymbol": "RELIANCE"},
        ]
    )
    tokens = pd.Series(["500325", float("nan"), "404"])

    bse = match_zerodha_symbols(tokens, zerodha, "BSE")
    nse = match_zerodha_symbols(tokens, zerodha, "NSE")

    # The same token in both segments resolves per segment, whichever row comes last.
    assert bse[0] == "RELIANCE"
    assert nse[0] == "NSE-ONLY-TOKEN-CLASH"
    assert bse[1:].isna().all()
    assert nse[1:].isna().all()


def test_build_consolidated_dataframe_falls_back_to_the_nse_symbol_when_the_token_changed() -> None:
    nse = pd.DataFrame(
        [
            # NSE moved these to the BE series, so the bhavcopy token differs from Zerodha's.
            {"isin": "INE07S101020", "nse_symbol": "PAVNAIND", "nse_token": "16201"},
            {"isin": "INE00CE01017", "nse_symbol": "SVLL", "nse_token": "5000"},
            {"isin": "INE000000001", "nse_symbol": "NSEONLY", "nse_token": "6000"},
        ]
    )
    bse = pd.DataFrame(columns=["isin", "bse_sc_code", "bse_symbol", "bse_sc_name"])
    zerodha = pd.DataFrame(
        [
            {"segment": "NSE", "exchange_token": "16192", "tradingsymbol": "PAVNAIND"},
            {"segment": "NSE", "exchange_token": "5001", "tradingsymbol": "SVLL-BE"},
            # A different company on BSE with the NSE share's symbol must not be picked up.
            {"segment": "BSE", "exchange_token": "999999", "tradingsymbol": "NSEONLY"},
        ]
    )

    result = build_consolidated_dataframe(bse_equities=bse, nse_equities=nse, zerodha_instruments=zerodha)

    assert result.loc["INE07S101020", "zd_ns"] == "PAVNAIND"
    assert result.loc["INE00CE01017", "zd_ns"] == "SVLL-BE"
    assert pd.isna(result.loc["INE000000001", "zd_ns"])


def test_match_zerodha_symbols_by_name_reads_only_the_named_segment() -> None:
    zerodha = pd.DataFrame(
        [
            {"segment": "BSE", "exchange_token": "1", "tradingsymbol": "FOCUS"},
            {"segment": "NSE", "exchange_token": "2", "tradingsymbol": "TAKE"},
        ]
    )

    matched = match_zerodha_symbols_by_name(pd.Series(["FOCUS", "TAKE", float("nan")]), zerodha, "NSE")

    assert pd.isna(matched[0])
    assert matched[1] == "TAKE"
    assert pd.isna(matched[2])


def test_preview_sources_reports_row_counts_per_file(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")

    preview = preview_sources(paths)

    assert preview == SourcePreview(
        bse_bhavcopy=paths.bse,
        bse_rows=1,
        nse_bhavcopy=paths.nse,
        nse_rows=1,
        zerodha_instruments=paths.zerodha,
        zerodha_rows=2,
    )


def test_preview_sources_rejects_missing_files(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    paths.nse.unlink()

    with pytest.raises(FileNotFoundError, match="Required input files are missing"):
        preview_sources(paths)


def test_preview_sources_names_the_file_in_validation_errors(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    paths.bse.write_text("UNKNOWN,OTHER\nvalue,other\n", encoding="utf-8")

    with pytest.raises(ValueError, match="BSE bhavcopy is missing required columns") as error:
        preview_sources(paths)

    assert str(paths.bse) in str(error.value)


def test_rebuild_database_reports_progress_stages(tmp_path, market_csv_builder, seed_consolidated) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    stages: list[str] = []

    rebuild_database(paths, db_path=db_path, backup_dir=tmp_path / "backups", progress=stages.append)

    assert stages == [
        "Loading BSE bhavcopy",
        "Loading NSE bhavcopy",
        "Loading Zerodha instruments",
        "Consolidating",
        "Recording source files",
        "Comparing with the current database",
        "Backing up database",
        "Writing consolidated table",
    ]


def test_rebuild_database_progress_skips_write_stages_on_dry_run(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    stages: list[str] = []

    rebuild_database(paths, db_path=tmp_path / "stocky.db", dry_run=True, progress=stages.append)

    assert stages == [
        "Loading BSE bhavcopy",
        "Loading NSE bhavcopy",
        "Loading Zerodha instruments",
        "Consolidating",
        "Recording source files",
        "Comparing with the current database",
    ]


def test_rebuild_database_progress_skips_backup_stage_when_disabled(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    stages: list[str] = []

    rebuild_database(paths, db_path=tmp_path / "stocky.db", backup=False, progress=stages.append)

    assert stages[-2:] == ["Comparing with the current database", "Writing consolidated table"]


def test_rebuild_database_records_the_source_files_that_built_the_table(tmp_path, market_csv_builder) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"

    result = rebuild_database(paths, db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        provenance = read_latest_provenance(con)
    assert provenance is not None
    assert provenance.build_id == result.build_id
    assert provenance.built_at == result.built_at
    assert provenance.stocky_version == __version__
    assert provenance.consolidated_rows == 1
    sources = {source.role: source for source in provenance.sources}
    assert sources["bse_bhavcopy"].file_name == "BSE-EQ_ISINCODE_030521.CSV"
    assert sources["bse_bhavcopy"].trade_date == "2021-05-03"
    assert sources["nse_bhavcopy"].file_name == "NSE-cm03MAY2021bhav.csv"
    assert sources["nse_bhavcopy"].trade_date == "2021-05-03"
    assert sources["zerodha_instruments"].trade_date is None
    assert sources["zerodha_instruments"].sha256 == hashlib.sha256(paths.zerodha.read_bytes()).hexdigest()
    assert sources["zerodha_instruments"].size_bytes == paths.zerodha.stat().st_size
    assert [sources[role].rows for role in ("bse_bhavcopy", "nse_bhavcopy", "zerodha_instruments")] == [1, 1, 2]
    # The database is committed, so a local directory must not leak into it.
    assert all(str(tmp_path) not in source.file_name for source in provenance.sources)


def test_rebuild_database_keeps_earlier_builds_and_reads_the_latest(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"
    rebuild_database(market_csv_builder(tmp_path / "first"), db_path=db_path, backup=False)
    second = market_csv_builder(tmp_path / "second", trade_date=date(2021, 5, 4))

    rebuild_database(second, db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        assert con.execute(f"SELECT COUNT(*) FROM {PROVENANCE_BUILDS_TABLE}").fetchone()[0] == 2
        provenance = read_latest_provenance(con)
    assert provenance is not None
    assert provenance.build_id == 2
    assert {source.trade_date for source in provenance.sources} == {"2021-05-04", None}


def test_rebuild_database_writes_the_table_and_provenance_together(tmp_path, market_csv_builder, monkeypatch) -> None:
    import stocky.pipeline as pipeline

    paths = market_csv_builder(tmp_path / "inputs", isin="INE009A01021", symbol="INFY", bse_code="500209")
    db_path = tmp_path / "stocky.db"
    rebuild_database(paths, db_path=db_path, backup=False)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(pipeline, "record_build_provenance", fail)
    with pytest.raises(sqlite3.OperationalError):
        rebuild_database(market_csv_builder(tmp_path / "other"), db_path=db_path, backup=False)

    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin FROM consolidated").fetchall() == [("INE009A01021",)]
        assert con.execute(f"SELECT COUNT(*) FROM {PROVENANCE_BUILDS_TABLE}").fetchone()[0] == 1


def test_rebuild_database_dry_run_writes_no_provenance_and_creates_no_file(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"

    result = rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, dry_run=True)

    assert not db_path.exists()
    assert result.build_id is None
    assert [source.role for source in result.sources] == ["bse_bhavcopy", "nse_bhavcopy", "zerodha_instruments"]
    assert result.diff is not None
    assert (result.diff.current_rows, result.diff.added, result.diff.removed) == (0, 1, 0)
    assert result.diff.current_provenance is None


def test_rebuild_dry_run_reports_added_removed_and_changed_rows(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    diff = rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, dry_run=True).diff

    assert diff is not None
    assert (diff.current_rows, diff.rebuilt_rows) == (4, 1)
    assert (diff.added, diff.removed, diff.changed, diff.unchanged) == (0, 3, 1, 0)
    # The legacy fixture files carry no BSE trading symbol, so RELIANCE loses its BSE symbol and Yahoo ticker.
    assert diff.column_changes == {"bse_symbol": 1, "yq_bo": 1}
    assert diff.sample_changed == [
        RowChange(isin="INE002A01018", changes={"bse_symbol": ("RELIANCE", None), "yq_bo": ("RELIANCE.BO", None)})
    ]
    assert [row["isin"] for row in diff.sample_removed] == ["INE009A01021", "INE144J01027", "INE999Z01019"]
    assert diff.sample_removed[0]["nse_symbol"] == "INFY"
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM consolidated").fetchone()[0] == 4


def test_diff_consolidated_treats_null_and_empty_as_equal_and_caps_samples(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)
    with sqlite3.connect(db_path) as con:
        current = pd.read_sql("SELECT * FROM consolidated", con, dtype=object).set_index("isin")
    rebuilt = current.copy()
    # 20MICRONS stores yq_bo as '' in the seed; NULL in the rebuild is the same empty value.
    rebuilt.loc["INE144J01027", "yq_bo"] = None
    for index in range(3):
        rebuilt.loc[f"INE000N0{index}000"] = ["equity", f"NEW{index}", *[None] * 7]

    diff = diff_consolidated(db_path, rebuilt, sample_size=2)

    assert (diff.added, diff.removed, diff.changed, diff.unchanged) == (3, 0, 0, 4)
    assert [row["nse_symbol"] for row in diff.sample_added] == ["NEW0", "NEW1"]


def test_diff_consolidated_compares_shared_columns_of_an_older_layout(tmp_path) -> None:
    db_path = tmp_path / "stocky.db"
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE consolidated (isin TEXT, nse_symbol TEXT, zd_symbol TEXT)")
        con.execute("INSERT INTO consolidated VALUES ('INE002A01018', 'RELIANCE', 'RELIANCE')")
    rebuilt = pd.DataFrame(
        [dict.fromkeys(CONSOLIDATED_COLUMNS) | {"isin": "INE002A01018", "nse_symbol": "RELIANCE", "zd_ns": "RELIANCE"}]
    ).set_index("isin")

    diff = diff_consolidated(db_path, rebuilt)

    assert diff.compared_columns == ["nse_symbol"]
    assert (diff.changed, diff.unchanged) == (0, 1)


def test_diff_consolidated_counts_duplicate_isins_so_every_row_is_accounted_for(tmp_path, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    reliance = ("INE002A01018", "equity", "RELIANCE", None, None, None, None, None, "RELIANCE.NS", None)
    infy = ("INE009A01021", "equity", "INFY", None, None, None, None, None, "INFY.NS", None)
    seed_consolidated(db_path, [reliance, reliance, infy])
    rebuilt = pd.DataFrame(
        [dict(zip(CONSOLIDATED_COLUMNS, row, strict=True)) for row in (reliance, infy, infy, infy)]
    ).set_index("isin")
    rebuilt.iloc[1, rebuilt.columns.get_loc("nse_symbol")] = "INFYNEW"

    diff = diff_consolidated(db_path, rebuilt)

    assert (diff.current_rows, diff.rebuilt_rows) == (3, 4)
    assert (diff.duplicate_current, diff.duplicate_rebuilt) == (1, 2)
    assert diff.added + diff.changed + diff.unchanged + diff.duplicate_rebuilt == diff.rebuilt_rows
    assert diff.current_rows - diff.removed - diff.duplicate_current == diff.changed + diff.unchanged
    assert (diff.changed, diff.unchanged) == (1, 1)
    assert diff.sample_duplicates == ["INE002A01018", "INE009A01021"]


def test_rebuild_database_lists_the_backups_removed_before_a_prune_failure(
    tmp_path, market_csv_builder, seed_consolidated, old_backups, monkeypatch
) -> None:
    paths = market_csv_builder(tmp_path / "inputs")
    db_path = tmp_path / "stocky.db"
    backup_dir = tmp_path / "backups"
    seed_consolidated(db_path)
    old = old_backups(backup_dir, db_path.name, 3)

    def partly(*args, **kwargs):
        old[0].unlink()
        raise database.BackupPruneError([old[0]], [f"{old[1]}: Permission denied"])

    monkeypatch.setattr(pipeline, "prune_backups", partly)

    result = rebuild_database(paths, db_path=db_path, backup_dir=backup_dir)

    assert result.removed_backups == [old[0]]
    assert result.warnings == [
        f"The rebuild was written, but removing old backups in {backup_dir} failed: {old[1]}: Permission denied"
    ]


def _changes(db_path) -> list[tuple]:
    with sqlite3.connect(db_path) as con:
        return con.execute(
            f"SELECT build_id, trade_date, isin, column_name, old_value, new_value FROM {CONSOLIDATED_CHANGES_TABLE} "
            "ORDER BY build_id, isin, column_name"
        ).fetchall()


def test_rebuild_database_records_every_value_it_changed(tmp_path, market_csv_builder, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    result = rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, backup=False)

    changes = _changes(db_path)
    assert {row[:2] for row in changes} == {(result.build_id, "2021-05-03")}
    by_isin = {}
    for _, _, isin, column, old, new in changes:
        by_isin.setdefault(isin, {})[column] = (old, new)
    # The legacy fixture files carry no BSE trading symbol, so RELIANCE loses its BSE symbol and Yahoo ticker.
    assert by_isin["INE002A01018"] == {"bse_symbol": ("RELIANCE", None), "yq_bo": ("RELIANCE.BO", None)}
    # A removed ISIN lists the ISIN and each value it held; 20MICRONS stored yq_bo as '', which is no value.
    assert by_isin["INE144J01027"] == {
        "isin": ("INE144J01027", None),
        "ins_type": ("equity", None),
        "bse_symbol": ("20MICRONS", None),
        "bse_sc_code": ("533022", None),
        "bse_sc_name": ("20 MICRONS LTD", None),
        "zd_bo": ("20MICRONS", None),
    }
    assert set(by_isin) == {"INE002A01018", "INE009A01021", "INE144J01027", "INE999Z01019"}


def test_rebuild_database_records_an_added_isin_with_each_value(
    tmp_path, market_csv_builder, seed_consolidated
) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path, [])

    rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, backup=False)

    assert [row[2:] for row in _changes(db_path)] == [
        ("INE002A01018", "bse_sc_code", None, "500325"),
        ("INE002A01018", "bse_sc_name", None, "RELIANCE INDUSTRIES"),
        ("INE002A01018", "ins_type", None, "equity"),
        ("INE002A01018", "isin", None, "INE002A01018"),
        ("INE002A01018", "nse_symbol", None, "RELIANCE"),
        ("INE002A01018", "yq_ns", None, "RELIANCE.NS"),
        ("INE002A01018", "zd_bo", None, "RELIANCE"),
        ("INE002A01018", "zd_ns", None, "RELIANCE"),
    ]


def test_first_and_unchanged_rebuilds_record_no_changes(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"
    paths = market_csv_builder(tmp_path / "inputs")

    rebuild_database(paths, db_path=db_path, backup=False)
    rebuild_database(paths, db_path=db_path, backup=False)

    assert _changes(db_path) == []


def test_rebuild_dry_run_records_no_changes(tmp_path, market_csv_builder, seed_consolidated) -> None:
    db_path = tmp_path / "stocky.db"
    seed_consolidated(db_path)

    rebuild_database(market_csv_builder(tmp_path / "inputs"), db_path=db_path, dry_run=True)

    with sqlite3.connect(db_path) as con:
        assert not database.table_exists(con, CONSOLIDATED_CHANGES_TABLE)


def test_failed_change_record_rolls_back_the_rebuild(tmp_path, market_csv_builder, monkeypatch) -> None:
    db_path = tmp_path / "stocky.db"
    rebuild_database(market_csv_builder(tmp_path / "first"), db_path=db_path, backup=False)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(pipeline, "record_consolidated_changes", fail)
    with pytest.raises(sqlite3.OperationalError):
        rebuild_database(
            market_csv_builder(tmp_path / "second", isin="INE009A01021", symbol="INFY", bse_code="500209"),
            db_path=db_path,
            backup=False,
        )

    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT isin FROM consolidated").fetchall() == [("INE002A01018",)]
        assert con.execute(f"SELECT COUNT(*) FROM {PROVENANCE_BUILDS_TABLE}").fetchone()[0] == 1


def _renamed(tmp_path, market_csv_builder):
    """Build OLDCO, then rebuild from a later day on which the same ISIN trades as NEWCO."""
    db_path = tmp_path / "stocky.db"
    isin = "INE123A01011"
    rebuild_database(market_csv_builder(tmp_path / "first", isin=isin, symbol="OLDCO"), db_path=db_path, backup=False)
    second = market_csv_builder(tmp_path / "second", trade_date=date(2021, 5, 4), isin=isin, symbol="NEWCO")
    rebuild_database(second, db_path=db_path, backup=False)
    return db_path


def test_search_finds_a_renamed_symbol_in_earlier_builds_instead_of_close_names(tmp_path, market_csv_builder) -> None:
    db_path = _renamed(tmp_path, market_csv_builder)

    result = search_instruments("oldco", db_path)

    assert (result.total, result.matches, result.fuzzy) == (0, [], False)
    assert result.history == [
        HistoryMatch(2, "2021-05-04", "INE123A01011", column, "OLDCO", "NEWCO")
        for column in ("nse_symbol", "zd_bo", "zd_ns")
    ]
    assert search_instruments("OLDCO", db_path, exact=True).history == result.history
    assert search_instruments("OLDCO", db_path, limit=1).history == result.history[:1]


def test_search_finds_nothing_earlier_for_a_current_symbol(tmp_path, market_csv_builder) -> None:
    db_path = _renamed(tmp_path, market_csv_builder)

    result = search_instruments("NEWCO", db_path)

    assert result.total == 1
    assert result.history == []


def test_search_shows_the_earlier_owner_of_a_symbol_beside_its_current_one(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"
    rebuild_database(market_csv_builder(tmp_path / "first", isin="INE111A01011"), db_path=db_path, backup=False)
    # A new ISIN for the same symbol, as after a face value change.
    second = market_csv_builder(tmp_path / "second", trade_date=date(2021, 5, 4), isin="INE111A01029")
    rebuild_database(second, db_path=db_path, backup=False)

    result = search_instruments("RELIANCE", db_path, exact=True)

    assert [match.isin for match in result.matches] == ["INE111A01029"]
    assert [(h.isin, h.column_name, h.new_value) for h in result.history] == [
        ("INE111A01011", "nse_symbol", None),
        ("INE111A01011", "zd_bo", None),
        ("INE111A01011", "zd_ns", None),
    ]


def _zerodha_warnings(result) -> list[str]:
    return [warning for warning in result.warnings if "Zerodha symbols" in warning]


def test_rebuild_warns_when_the_zerodha_file_is_older_than_the_one_that_built_the_table(
    tmp_path, market_csv_builder
) -> None:
    db_path = tmp_path / "stocky.db"
    paths = market_csv_builder(tmp_path / "inputs")
    rebuild_database(paths, db_path=db_path, backup=False)
    mtime = paths.zerodha.stat().st_mtime
    paths.zerodha.write_text(paths.zerodha.read_text(encoding="utf-8") + "NFO,998,OTHER\n", encoding="utf-8")
    os.utime(paths.zerodha, (mtime - 86400, mtime - 86400))

    for dry_run in (True, False):
        warnings = _zerodha_warnings(rebuild_database(paths, db_path=db_path, backup=False, dry_run=dry_run))
        assert len(warnings) == 1
        assert warnings[0].startswith("instruments.csv (modified ")
        assert "is older than the instruments.csv that built the current table" in warnings[0]


def test_rebuild_does_not_warn_about_the_same_or_a_newer_zerodha_file(tmp_path, market_csv_builder) -> None:
    db_path = tmp_path / "stocky.db"
    paths = market_csv_builder(tmp_path / "inputs")
    rebuild_database(paths, db_path=db_path, backup=False)
    mtime = paths.zerodha.stat().st_mtime
    os.utime(paths.zerodha, (mtime - 86400, mtime - 86400))

    assert _zerodha_warnings(rebuild_database(paths, db_path=db_path, backup=False)) == []

    paths.zerodha.write_text(paths.zerodha.read_text(encoding="utf-8") + "NFO,998,OTHER\n", encoding="utf-8")
    os.utime(paths.zerodha, (mtime + 86400, mtime + 86400))
    assert _zerodha_warnings(rebuild_database(paths, db_path=db_path, backup=False, dry_run=True)) == []
