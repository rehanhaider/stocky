from __future__ import annotations

import contextlib
import dataclasses
import json
import shlex
import sys
import textwrap
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console, RenderableType
from rich.markup import escape
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TaskID, TextColumn, TimeRemainingColumn
from rich.table import Table
from rich.text import Text

from stocky import __version__
from stocky.brokers import (
    Broker,
    BrokerImportResult,
    BrokerSearchResult,
    import_broker,
    load_aliceblue,
    load_groww,
    load_upstox,
    older_broker_inputs,
    search_brokers,
)
from stocky.bse_debt import (
    BseDebtImportResult,
    BseDebtSearchResult,
    import_bse_debt,
    load_bse_debt,
    newest_bse_debt_archive,
    older_bse_debt_inputs,
    search_bse_debt,
)
from stocky.config import (
    DEFAULT_ALICEBLUE_BSE,
    DEFAULT_ALICEBLUE_NSE,
    DEFAULT_AMFI_NAV,
    DEFAULT_BHAVCOPY_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_GROWW_INSTRUMENTS,
    DEFAULT_KEEP_BACKUPS,
    DEFAULT_REFRESH_SUMMARY,
    DEFAULT_SNAPSHOT_DIR,
    DEFAULT_UPSTOX_INSTRUMENTS,
    DEFAULT_YAHOO_JSON_CACHE_DIR,
    DEFAULT_ZERODHA_INSTRUMENTS,
    DEFAULT_ZERODHA_MF_INSTRUMENTS,
)
from stocky.database import (
    BuildProvenance,
    DatabaseStatus,
    HistoryMatch,
    ImportRecord,
    InstrumentMatch,
    SearchResult,
    SourceRecord,
    describe_schema_version,
    has_sgb_rows,
    missing_database_message,
    read_status,
    search_instruments,
)
from stocky.enrich import (
    CRORE,
    YAHOO_FIELD_NAMES,
    EnrichedRow,
    ScreenResult,
    export_enriched,
    lookup_fields,
    screen_instruments,
)
from stocky.export import SNAPSHOT_FORMATS, create_snapshot, export_consolidated, export_tickers
from stocky.indices import (
    IndicesImportResult,
    IndicesSearchResult,
    import_indices,
    load_indices,
    older_indices_inputs,
    search_indices,
)
from stocky.mutual_funds import (
    MutualFundImportResult,
    MutualFundSearchResult,
    import_mutual_funds,
    load_amfi_codes,
    load_mf_instruments,
    older_mutual_fund_inputs,
    search_mutual_funds,
)
from stocky.pipeline import DEFAULT_DIFF_SAMPLE_SIZE, RebuildDiff, RebuildResult, SourcePreview, rebuild_database
from stocky.sources import BhavcopyPaths, list_bhavcopy_pairs, resolve_bhavcopy_paths
from stocky.summary import (
    DEFAULT_MISSING_SAMPLE_SIZE,
    SOURCE_LABELS,
    RefreshSummary,
    build_refresh_summary,
    render_markdown,
)
from stocky.translate import FROM_COLUMNS, TO_COLUMNS, TranslateResult, translate_csv
from stocky.yahoo import (
    ProgressCallback,
    YahooDataManager,
    YahooFetchError,
    YahooUpdateResult,
    import_yahoo_json_cache,
    ticker_column,
)

console = Console()
error_console = Console(stderr=True)
app = typer.Typer(help="Consolidate Indian market instrument symbols.", no_args_is_help=False)
yahoo_app = typer.Typer(help="Fetch, import, and read Yahoo Finance data.")
brokers_app = typer.Typer(help="Map cash-market identifiers from Groww, Upstox, and Alice Blue.")
indices_app = typer.Typer(help="Map market index identifiers from Zerodha instruments.")
debt_app = typer.Typer(help="Map BSE debt identifiers from debt bhavcopies.")
mf_app = typer.Typer(help="Map mutual fund ISINs to Zerodha identifiers and AMFI scheme codes.")

PLAIN_PROGRESS_EVERY = 50
MAX_LISTED_BHAVCOPY_PAIRS = 10
YAHOO_EXCHANGES = ("BSE", "NSE")


def _emit_json(payload: object) -> None:
    sys.stdout.write(
        json.dumps(dataclasses.asdict(payload) if dataclasses.is_dataclass(payload) else payload, default=str, indent=2)
        + "\n"
    )


def _print_error(message: str) -> None:
    """Print an error on stderr in every output mode, so stdout carries only results.

    The message is escaped because it often holds user input or exception text, and Rich would
    read a bracketed fragment such as '[/]' as a markup tag and raise MarkupError.
    """
    error_console.print(f"[red]{escape(message)}[/red]")


# The debt, indices and brokers commands once took --db. It stays as a hidden alias of --db-path.
DbAliasOption = Annotated[Path | None, typer.Option("--db", hidden=True, help="Old spelling of --db-path.")]


def _db_path_or_alias(ctx: typer.Context, db_path: Path, db_alias: Path | None) -> Path:
    if db_alias is None:
        return db_path
    source = ctx.get_parameter_source("db_path")
    if source is not None and source.name == "COMMANDLINE":
        _print_error("Pass --db-path or --db, not both.")
        raise typer.Exit(1)
    return db_alias


def _parse_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter("Use ISO date format YYYY-MM-DD.") from exc


_COLUMN_LABELS = {
    "isin": "ISIN",
    "nse_symbol": "NSE symbol",
    "bse_symbol": "BSE symbol",
    "bse_sc_code": "BSE scrip code",
    "bse_sc_name": "BSE scrip name",
    "zd_ns": "Zerodha NSE",
    "zd_bo": "Zerodha BSE",
    "yq_ns": "Yahoo NSE",
    "yq_bo": "Yahoo BSE",
}

# Field labels and InstrumentMatch attributes in display order for the equivalents view.
_MATCH_FIELDS = (
    ("ISIN", "isin"),
    ("Type", "ins_type"),
    ("NSE", "nse_symbol"),
    ("BSE", "bse_symbol"),
    ("BSE code", "bse_sc_code"),
    ("BSE name", "bse_sc_name"),
    ("Zerodha NSE", "zd_ns"),
    ("Zerodha BSE", "zd_bo"),
    ("Yahoo NSE", "yq_ns"),
    ("Yahoo BSE", "yq_bo"),
)
# Search results list the identity columns only, so the table fits a standard terminal; lookup,
# explore, and the interactive menu's row selection show every Zerodha and Yahoo ticker.
_SEARCH_FIELDS = _MATCH_FIELDS[:6]


def _yahoo_cached_rows(status: DatabaseStatus) -> list[tuple[str, str]]:
    populated = {entry.column: entry.populated for entry in status.coverage}
    return [
        (
            f"Yahoo {exchange} tickers cached",
            f"{cached}/{populated.get(column, 0)} ({_format_percent(cached, populated.get(column, 0))})",
        )
        for exchange, column, cached in (
            ("NSE", "yq_ns", status.yahoo_cached_ns),
            ("BSE", "yq_bo", status.yahoo_cached_bo),
        )
    ]


def _split_columns(value: str | None) -> list[str] | None:
    if value is None:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[index]}"


def _format_percent(part: int, whole: int) -> str:
    if whole == 0:
        return "n/a"
    return f"{100 * part / whole:.1f}%"


def _format_timestamp(value: str | None) -> str:
    if not value:
        return "None"
    return value[:19].replace("T", " ")


def _print_status(status: DatabaseStatus) -> None:
    overview = Table(title="Database overview")
    overview.add_column("Field")
    overview.add_column("Value")
    overview.add_row("Database", str(status.db_path))
    overview.add_row("Size", _format_size(status.db_size_bytes))
    overview.add_row("Schema", describe_schema_version(status.schema_version))
    overview.add_row("Consolidated rows", str(status.consolidated_rows))
    for ins_type, count in status.ins_type_counts.items():
        overview.add_row(f"  {ins_type}", str(count))
    overview.add_row("Yahoo tickers", str(status.yahoo_rows))
    for exchange, count in status.yahoo_exchange_counts.items():
        overview.add_row(f"  {exchange}", str(count))
    console.print(overview)

    coverage = Table(title="Consolidated coverage")
    coverage.add_column("Column")
    coverage.add_column("Populated", justify="right")
    coverage.add_column("Missing", justify="right")
    coverage.add_column("Coverage", justify="right")
    for entry in status.coverage:
        coverage.add_row(
            _COLUMN_LABELS.get(entry.column, entry.column),
            str(entry.populated),
            str(status.consolidated_rows - entry.populated),
            _format_percent(entry.populated, status.consolidated_rows),
        )
    console.print(coverage)

    yahoo = Table(title="Yahoo fields")
    yahoo.add_column("Field")
    yahoo.add_column("Value")
    yahoo.add_row("Newest fetch", _format_timestamp(status.yahoo_newest_fetch))
    yahoo.add_row("Oldest fetch", _format_timestamp(status.yahoo_oldest_fetch))
    for label, value in _yahoo_cached_rows(status):
        yahoo.add_row(label, value)
    console.print(yahoo)

    _print_provenance(status.provenance)
    _print_imports(status.imports)


_SOURCE_LABELS = {
    "bse_bhavcopy": "BSE bhavcopy",
    "nse_bhavcopy": "NSE bhavcopy",
    "zerodha_instruments": "Zerodha instruments",
}


def _print_sources(title: str, sources: list[SourceRecord]) -> None:
    console.print(_sources_table(title, sources))


def _sources_table(title: str, sources: list[SourceRecord]) -> Table:
    table = Table(title=title)
    table.add_column("Source")
    table.add_column("File")
    table.add_column("Trade date")
    table.add_column("Rows", justify="right")
    table.add_column("SHA-256")
    for source in sources:
        table.add_row(
            _SOURCE_LABELS.get(source.role, source.role),
            escape(source.file_name),
            source.trade_date or "-",
            str(source.rows),
            source.sha256[:12],
        )
    return table


def _print_provenance(provenance: BuildProvenance | None) -> None:
    if provenance is None:
        console.print("[yellow]No source provenance recorded. Run 'stocky rebuild' to record it.[/yellow]")
        return
    _print_sources(
        f"Built {_format_timestamp(provenance.built_at)} UTC by Stocky {provenance.stocky_version} "
        f"({provenance.consolidated_rows} rows)",
        provenance.sources,
    )


def _print_imports(imports: list[ImportRecord]) -> None:
    if not imports:
        console.print("[yellow]No import provenance recorded. Run each table's import command to record it.[/yellow]")
        return
    table = Table(title="Imported tables")
    table.add_column("Table")
    table.add_column("Source")
    table.add_column("File")
    table.add_column("Rows", justify="right")
    table.add_column("Modified (UTC)")
    table.add_column("Imported (UTC)")
    table.add_column("SHA-256")
    for record in imports:
        table.add_row(
            record.table_name,
            SOURCE_LABELS.get(record.role, record.role),
            escape(record.file_name),
            str(record.rows),
            _format_timestamp(record.modified_at),
            _format_timestamp(record.imported_at),
            record.sha256[:12],
        )
    console.print(table)


def _print_history(term: str, history: list[HistoryMatch]) -> None:
    table = Table(title=f"'{escape(term)}' in earlier builds")
    for header in ("Changed in", "ISIN", "Column", "Was", "Now"):
        table.add_column(header)
    for change in history:
        table.add_row(
            escape(change.trade_date or f"build {change.build_id}"),
            escape(change.isin),
            escape(_COLUMN_LABELS.get(change.column_name, change.column_name)),
            escape(change.old_value),
            escape(change.new_value) if change.new_value is not None else "[dim]removed[/dim]",
        )
    console.print(table)


def _print_search_result(term: str, result: SearchResult, *, numbered: bool = False) -> None:
    if result.history:
        _print_history(term, result.history)
    if result.total == 0:
        if result.history:
            console.print(
                f"[yellow]No current instrument matches '{escape(term)}'.[/yellow] "
                "[dim]Run 'stocky lookup <ISIN>' for an ISIN's current identifiers.[/dim]"
            )
        else:
            console.print(f"[yellow]No matches for '{escape(term)}'.[/yellow]")
        return

    if result.fuzzy:
        console.print("[dim]No direct matches; showing closest names.[/dim]")

    table = Table(title=f"Matches for '{escape(term)}'")
    if numbered:
        table.add_column("#", justify="right")
    for header, _ in _SEARCH_FIELDS:
        table.add_column(header)
    for index, match in enumerate(result.matches, start=1):
        table.add_row(
            *([str(index)] if numbered else []),
            *(escape(getattr(match, field) or "-") for _, field in _SEARCH_FIELDS),
        )
    console.print(table)

    if result.total > len(result.matches):
        console.print(f"[dim]Showing {len(result.matches)} of {result.total} matches. Raise --limit to see more.[/dim]")


# Field labels and MutualFundMatch attributes in display order for mutual fund search results.
_MF_FIELDS = (
    ("ISIN", "isin"),
    ("Zerodha", "zd_mf"),
    ("AMFI", "amfi_code"),
    ("Name", "name"),
    ("AMC", "amc"),
    ("Type", "scheme_type"),
    ("Plan", "plan"),
    ("Option", "dividend_type"),
)


def _print_mf_search_result(term: str, result: MutualFundSearchResult) -> None:
    if result.total == 0:
        console.print(f"[yellow]No mutual funds match '{escape(term)}'.[/yellow]")
        return

    table = Table(title=f"Mutual funds matching '{escape(term)}'", padding=(0, 0), show_edge=False)
    for header, field in _MF_FIELDS:
        # Identifiers stay whole so they can be copied; names and labels wrap instead.
        identifier = field in ("isin", "zd_mf", "amfi_code")
        min_width = max(len(getattr(match, field) or "-") for match in result.matches) if identifier else 0
        table.add_column(header, no_wrap=identifier, min_width=min_width, overflow="fold")
    for match in result.matches:
        table.add_row(*(getattr(match, field) or "-" for _, field in _MF_FIELDS))
    console.print(table)

    if result.total > len(result.matches):
        console.print(f"[dim]Showing {len(result.matches)} of {result.total} matches. Raise --limit to see more.[/dim]")


# Field labels and BseDebtMatch attributes in display order for BSE debt search results.
_DEBT_FIELDS = (
    ("Family", "family"),
    ("Scrip", "scrip_code"),
    ("Symbol", "symbol"),
    ("ISIN", "isin"),
    ("Name", "name"),
    ("Cpn %", "coupon_pct"),
    ("Maturity", "maturity_date"),
    ("Face", "face_value"),
)


def _print_debt_search_result(term: str, result: BseDebtSearchResult) -> None:
    if result.total == 0:
        console.print(f"[yellow]No BSE debt instruments match '{escape(term)}'.[/yellow]")
        return

    table = Table(title=f"BSE debt matching '{escape(term)}'", padding=(0, 0), show_edge=False)
    identifier_widths = {"family": 6, "isin": 12, "scrip_code": 6, "maturity_date": 10}
    for header, field in _DEBT_FIELDS:
        if field == "name":
            table.add_column(header, overflow="fold", ratio=1)
            continue
        min_width = max(len(getattr(match, field) or "-") for match in result.matches)
        min_width = max(min_width, identifier_widths.get(field, 0))
        fold_symbol = field == "symbol" and min_width > 10
        if fold_symbol:
            min_width = 10
        table.add_column(
            header,
            overflow="fold" if fold_symbol else "ellipsis",
            no_wrap=not fold_symbol,
            min_width=min_width,
        )
    for match in result.matches:
        table.add_row(*(getattr(match, field) or "-" for _, field in _DEBT_FIELDS))
    console.print(table)
    console.print(f"Trade date: {', '.join(sorted({match.trade_date for match in result.matches}))}")

    if result.total > len(result.matches):
        console.print(f"[dim]Showing {len(result.matches)} of {result.total} matches. Raise --limit to see more.[/dim]")


# Field labels and IndexMatch attributes in display order for index search results.
_INDICES_FIELDS = (
    ("Exchange", "exchange"),
    ("Symbol", "zd_symbol"),
    ("Name", "name"),
    ("ZD token", "zd_instrument_token"),
    ("Ex token", "exchange_token"),
)


def _print_indices_search_result(term: str, result: IndicesSearchResult) -> None:
    if result.total == 0 or not result.matches:
        console.print(f"[yellow]No indices match '{escape(term)}'.[/yellow]")
        return

    table = Table(title=f"Indices matching '{escape(term)}'", padding=(0, 0), show_edge=False)
    for header, field in _INDICES_FIELDS:
        if field == "name":
            table.add_column(header, overflow="fold", ratio=1)
            continue
        min_width = max(len(getattr(match, field) or "-") for match in result.matches)
        table.add_column(header, no_wrap=True, min_width=min_width)
    for match in result.matches:
        table.add_row(*(getattr(match, field) or "-" for _, field in _INDICES_FIELDS))
    console.print(table)

    if result.total > len(result.matches):
        console.print(f"[dim]Showing {len(result.matches)} of {result.total} matches. Raise --limit to see more.[/dim]")


_BROKER_FIELDS = (
    ("Broker", "broker"),
    ("Ex", "exchange"),
    ("Token", "exchange_token"),
    ("ISIN", "isin"),
    ("Symbol", "symbol"),
    ("Key", "broker_key"),
    ("Name", "name"),
)


def _print_broker_search_result(term: str, result: BrokerSearchResult) -> None:
    if result.total == 0 or not result.matches:
        console.print(f"[yellow]No broker instruments match '{escape(term)}'.[/yellow]")
        return

    table = Table(title=f"Broker instruments matching '{escape(term)}'", padding=(0, 0), show_edge=False)
    for header, field in _BROKER_FIELDS:
        if field == "name":
            table.add_column(header, overflow="fold", ratio=1)
        else:
            width = max(len(getattr(match, field) or "-") for match in result.matches)
            table.add_column(header, no_wrap=True, min_width=max(len(header), width))
    for match in result.matches:
        table.add_row(*(Text(getattr(match, field) or "-") for _, field in _BROKER_FIELDS))
    console.print(table)
    if result.total > len(result.matches):
        console.print(f"[dim]Showing {len(result.matches)} of {result.total} matches. Raise --limit to see more.[/dim]")


def _print_equivalents(match: InstrumentMatch, term: str | None = None) -> None:
    identifier = term or match.nse_symbol or match.bse_symbol or match.isin or "-"
    table = Table(title=f"Equivalents for '{escape(identifier)}'")
    table.add_column("Field")
    table.add_column("Value")
    for label, field in _MATCH_FIELDS:
        table.add_row(label, escape(getattr(match, field) or "-"))
    console.print(table)


_YAHOO_STATUS_NOTES = {
    "missing": "No Yahoo fields are stored for this ticker. Run 'stocky yahoo update' to fetch them.",
}


def _format_crore(value: float | None) -> str:
    if value is None:
        return "-"
    crore = value / CRORE
    # Small caps keep their fraction, so a positive cap never reads as 0 and a fractional bound stays checkable.
    if abs(crore) < 1:
        return f"{crore:.2g}"
    if abs(crore) < 100:
        return f"{crore:.2f}"
    return f"{crore:,.0f}"


def _format_value(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.4g}" if abs(value) < 1 else f"{value:,.2f}"
    if isinstance(value, (int, float)):
        return f"{int(value):,}"
    return escape(str(value))


def _print_yahoo_fields(row: EnrichedRow) -> None:
    table = Table(title=f"{escape(row.yahoo_ticker)} ({row.exchange}, {row.isin})")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("yahoo_status", row.yahoo_status)
    table.add_row("fetched_at", _format_timestamp(row.fetched_at) if row.fetched_at else "-")
    for name in YAHOO_FIELD_NAMES:
        value = getattr(row.fields, name)
        table.add_row(
            name, f"{_format_crore(value)} Cr" if name == "market_cap" and value is not None else _format_value(value)
        )
    console.print(table)
    if row.yahoo_status in _YAHOO_STATUS_NOTES:
        console.print(f"[yellow]{_YAHOO_STATUS_NOTES[row.yahoo_status]}[/yellow]")


# Below this width the eight-column table truncates identifiers, names or sectors, so the screen switches to the
# compact layout. At 100 columns the table still cut names and sectors short.
_COMPACT_SCREEN_WIDTH = 120


def _print_screen_result(result: ScreenResult) -> None:
    if result.total == 0:
        console.print("[yellow]No listings match the screen.[/yellow]")
        return

    if console.width < _COMPACT_SCREEN_WIDTH:
        _print_compact_screen_rows(result.rows)
    else:
        _print_wide_screen_rows(result.rows)

    if result.total > len(result.rows):
        console.print(f"[dim]Showing {len(result.rows)} of {result.total} matches. Raise --limit to see more.[/dim]")


def _print_compact_screen_rows(rows: list[EnrichedRow]) -> None:
    """Print each listing's ticker, ISIN, market cap and quote date in full, with the other fields on a second line."""
    keys = [
        (row.yahoo_ticker, row.isin, _format_crore(row.fields.market_cap), (row.fields.market_time or "-")[:10])
        for row in rows
    ]
    headers = ("Ticker", "ISIN", "Market cap (Cr)", "Quote date")
    widths = [max(len(header), *(len(key[index]) for key in keys)) for index, header in enumerate(headers)]

    def key_line(cells: tuple[str, str, str, str], style: str = "") -> Text:
        ticker, isin, market_cap, quote_date = cells
        return Text(
            f"{ticker:<{widths[0]}}  {isin:<{widths[1]}}  {market_cap:>{widths[2]}}  {quote_date:<{widths[3]}}",
            style=style,
            no_wrap=True,
            overflow="fold",
        )

    title = "Screen results"
    indent = max(0, (min(console.width, sum(widths) + 6) - len(title)) // 2)
    console.print(Text(f"{' ' * indent}{title}", style="table.title"))
    console.print(key_line(headers, style="bold"))
    for row, key in zip(rows, keys, strict=True):
        console.print(key_line(key))
        details = (
            row.fields.name or row.bse_sc_name or "-",
            f"Price {_format_value(row.fields.price)}",
            f"P/E {_format_value(row.fields.trailing_pe)}",
            f"Sector {row.fields.sector or '-'}",
        )
        for line in _pack_fields(details, console.width - 2):
            console.print(Text(f"  {line}", style="dim", overflow="fold"))


def _pack_fields(fields: tuple[str, ...], width: int) -> list[str]:
    """Join fields with ' · ' into lines of at most width, breaking inside a field only when it is longer than width."""
    lines: list[str] = []
    for field in fields:
        joined = f"{lines[-1]} · {field}" if lines else field
        if lines and len(joined) <= width:
            lines[-1] = joined
        else:
            lines.extend(textwrap.wrap(field, max(width, 1)) or [field])
    return lines


def _print_wide_screen_rows(rows: list[EnrichedRow]) -> None:
    table = Table(title="Screen results")
    # Identifiers and numbers stay whole so they can be copied and compared; names and sectors wrap instead.
    for header, justify, no_wrap in (
        ("Ticker", "left", True),
        ("ISIN", "left", True),
        ("Name", "left", False),
        ("Market cap (Cr)", "right", True),
        ("Price", "right", True),
        ("P/E", "right", True),
        ("Sector", "left", False),
        ("Quote date", "left", True),
    ):
        table.add_column(header, justify=justify, no_wrap=no_wrap)
    for row in rows:
        table.add_row(
            escape(row.yahoo_ticker),
            row.isin,
            escape(row.fields.name or row.bse_sc_name or "-"),
            _format_crore(row.fields.market_cap),
            _format_value(row.fields.price),
            _format_value(row.fields.trailing_pe),
            escape(row.fields.sector or "-"),
            (row.fields.market_time or "-")[:10],
        )
    console.print(table)


def _sample_label(row: dict[str, str | None]) -> str:
    return row.get("nse_symbol") or row.get("bse_symbol") or row.get("bse_sc_name") or "-"


def _print_rebuild_diff(diff: RebuildDiff) -> None:
    for renderable in _rebuild_diff_renderables(diff):
        console.print(renderable)


def _rebuild_diff_renderables(diff: RebuildDiff) -> list[RenderableType]:
    """Build the tables that compare a rebuilt table with the current one, for the CLI, menu, and TUI."""
    renderables: list[RenderableType] = []
    if diff.current_provenance is not None:
        renderables.append(_sources_table("Current database was built from", diff.current_provenance.sources))
    elif diff.current_rows:
        renderables.append(Text("The current database records no source provenance.", style="dim"))

    counts = Table(title="Row changes")
    counts.add_column("Field")
    counts.add_column("Rows", justify="right")
    counts.add_row("Current rows", str(diff.current_rows))
    counts.add_row("Rebuilt rows", str(diff.rebuilt_rows))
    counts.add_row("Added", str(diff.added))
    counts.add_row("Removed", str(diff.removed))
    counts.add_row("Changed", str(diff.changed))
    counts.add_row("Unchanged", str(diff.unchanged))
    if diff.duplicate_current or diff.duplicate_rebuilt:
        counts.add_row("Duplicate ISIN rows (current)", str(diff.duplicate_current))
        counts.add_row("Duplicate ISIN rows (rebuilt)", str(diff.duplicate_rebuilt))
    for column, count in diff.column_changes.items():
        counts.add_row(f"  {_COLUMN_LABELS.get(column, column)} changed", str(count))
    renderables.append(counts)

    if diff.sample_added or diff.sample_removed or diff.sample_changed or diff.sample_duplicates:
        samples = Table(title="Sample differences")
        samples.add_column("Change")
        samples.add_column("ISIN")
        samples.add_column("Detail")
        for row in diff.sample_added:
            samples.add_row("added", str(row["isin"]), escape(_sample_label(row)))
        for row in diff.sample_removed:
            samples.add_row("removed", str(row["isin"]), escape(_sample_label(row)))
        for change in diff.sample_changed:
            detail = "; ".join(
                f"{_COLUMN_LABELS.get(column, column)}: {before or '-'} -> {after or '-'}"
                for column, (before, after) in change.changes.items()
            )
            samples.add_row("changed", change.isin, escape(detail))
        for isin in diff.sample_duplicates:
            samples.add_row("duplicate", isin, "ISIN appears more than once; the first row is compared")
        renderables.append(samples)
    return renderables


def _print_rebuild_result(result: RebuildResult) -> None:
    if result.diff is not None:
        _print_rebuild_diff(result.diff)
    if result.sources:
        _print_sources("Rebuilt from", result.sources)

    table = Table(title="Rebuild summary")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("Rows", str(result.rows))
    table.add_row("Database", str(result.db_path))
    table.add_row("Dry run", str(result.dry_run))
    table.add_row("BSE bhavcopy", str(result.bse_bhavcopy))
    table.add_row("NSE bhavcopy", str(result.nse_bhavcopy))
    table.add_row("Zerodha instruments", str(result.zerodha_instruments))
    table.add_row("Backup", str(result.backup_path) if result.backup_path else "None")
    console.print(table)
    for path in result.removed_backups:
        console.print(f"Removed old backup {escape(str(path))}")


def _print_warnings(warnings: list[str]) -> None:
    # dict.fromkeys drops repeats: one Groww or Upstox file warns for both of its exchanges.
    for warning in dict.fromkeys(warnings):
        error_console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")


def _print_indices_import_result(result: IndicesImportResult) -> None:
    console.print(
        f"[green]Imported {result.rows} indices from {escape(str(result.file))} "
        f"into {escape(str(result.db_path))}.[/green]"
    )
    _print_warnings(result.warnings)


def _print_debt_import_result(result: BseDebtImportResult) -> None:
    console.print(
        f"[green]Imported {result.rows} BSE debt rows from {escape(str(result.file))} "
        f"into {escape(str(result.db_path))}.[/green]"
    )
    _print_warnings(result.warnings)


def _print_mf_import_result(result: MutualFundImportResult) -> None:
    console.print(
        f"[green]Imported {result.rows} mutual funds from {escape(str(result.mf_instruments))} "
        f"into {escape(str(result.db_path))}.[/green]"
    )
    console.print(f"Rows with an AMFI code: {result.coded_rows}")
    console.print(f"Ambiguous ISINs: {len(result.ambiguous_isins)}")
    if result.ambiguous_isins:
        console.print(", ".join(result.ambiguous_isins[:10]))
    _print_warnings(result.warnings)


def _print_broker_import_results(results: list[BrokerImportResult]) -> None:
    table = Table(title="Broker cash instruments", padding=(0, 0), show_edge=False)
    for label in ("Broker", "Exchange", "Rows", "With ISIN", "In consolidated"):
        table.add_column(label, no_wrap=True)
    for result in results:
        table.add_row(
            result.broker, result.exchange, str(result.rows), str(result.with_isin), str(result.in_consolidated)
        )
    console.print(table)
    _print_warnings([warning for result in results for warning in result.warnings])


def _print_yahoo_update_result(result: YahooUpdateResult) -> None:
    console.print(
        f"[green]Processed {result.processed}; wrote {result.written}; skipped {result.skipped}; "
        f"pruned {result.pruned}; dry_run={result.dry_run}.[/green]"
    )
    for warning in result.warnings:
        error_console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")


def _print_bhavcopy_pairs(pairs: list) -> int:
    """Print the newest bhavcopy pairs and return how many rows are selectable."""
    listed = pairs[:MAX_LISTED_BHAVCOPY_PAIRS]
    table = Table(title="Available bhavcopy pairs")
    table.add_column("#", justify="right")
    table.add_column("Trade date")
    table.add_column("BSE file")
    table.add_column("NSE file")
    for index, pair in enumerate(listed, start=1):
        table.add_row(str(index), pair.trade_date.isoformat(), pair.bse.name, pair.nse.name)
    console.print(table)

    if len(pairs) > len(listed):
        console.print(f"[dim]... and {len(pairs) - len(listed)} more[/dim]")
    return len(listed)


def _print_source_preview(preview: SourcePreview, db_path: Path) -> None:
    table = Table(title="Rebuild preview")
    table.add_column("Source")
    table.add_column("File")
    table.add_column("Rows", justify="right")
    table.add_row("BSE bhavcopy", str(preview.bse_bhavcopy), str(preview.bse_rows))
    table.add_row("NSE bhavcopy", str(preview.nse_bhavcopy), str(preview.nse_rows))
    table.add_row("Zerodha instruments", str(preview.zerodha_instruments), str(preview.zerodha_rows))
    table.add_row("Database", str(db_path), "-")
    console.print(table)


def _select_bhavcopy_paths() -> BhavcopyPaths | None:
    """Ask which bhavcopy pair to rebuild from; return None to go back to the menu."""
    pairs = list_bhavcopy_pairs(DEFAULT_BHAVCOPY_DIR)
    if not pairs:
        _print_error(
            f"No BSE/NSE bhavcopy pairs found in {DEFAULT_BHAVCOPY_DIR}. "
            "Download the bhavcopy files into that directory first."
        )
        return None

    listed = _print_bhavcopy_pairs(pairs)
    selection = typer.prompt("Row number, or a trade date (YYYY-MM-DD)", default="1").strip()

    if selection.isdigit():
        row_number = int(selection)
        if not 1 <= row_number <= listed:
            _print_error(f"Enter a number between 1 and {listed}.")
            return None
        pair = pairs[row_number - 1]
    else:
        try:
            trade_date = date.fromisoformat(selection)
        except ValueError:
            _print_error("Enter a row number or a date like 2026-09-19.")
            return None

        # Resolve against the discovered pairs rather than the canonical filenames, so every
        # accepted spelling works and dates below the displayed rows stay reachable.
        pair = next((candidate for candidate in pairs if candidate.trade_date == trade_date), None)
        if pair is None:
            _print_error(
                f"No BSE/NSE bhavcopy pair for {trade_date} in {DEFAULT_BHAVCOPY_DIR}. "
                "Pick a listed row or download that day's files."
            )
            return None

    return BhavcopyPaths(bse=pair.bse, nse=pair.nse, zerodha=DEFAULT_ZERODHA_INSTRUMENTS)


def _interactive_rebuild() -> None:
    paths = _select_bhavcopy_paths()
    if paths is None:
        return

    # Default to what the current table holds, so a refresh keeps the SGB rows of an --include-sgb build.
    try:
        current_has_sgb = has_sgb_rows(DEFAULT_DB_PATH)
    except Exception as exc:
        _print_error(f"Cannot rebuild: {exc}")
        return
    include_sgb = typer.confirm("Include sovereign gold bonds (needs UDiFF bhavcopies)?", default=current_has_sgb)

    try:
        with console.status("Reading source files..."):
            planned = _rebuild_impl(
                bse_bhavcopy=paths.bse,
                nse_bhavcopy=paths.nse,
                zerodha_instruments=paths.zerodha,
                db_path=DEFAULT_DB_PATH,
                dry_run=True,
                include_sgb=include_sgb,
            )
    except Exception as exc:
        _print_error(f"Cannot rebuild: {exc}")
        return

    rows = {source.role: source.rows for source in planned.sources}
    preview = SourcePreview(
        bse_bhavcopy=paths.bse,
        bse_rows=rows["bse_bhavcopy"],
        nse_bhavcopy=paths.nse,
        nse_rows=rows["nse_bhavcopy"],
        zerodha_instruments=paths.zerodha,
        zerodha_rows=rows["zerodha_instruments"],
    )
    _print_source_preview(preview, DEFAULT_DB_PATH)
    if planned.diff is not None:
        _print_rebuild_diff(planned.diff)
    for warning in planned.warnings:
        console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")
    question = (
        "Rebuild from these older files anyway?"
        if planned.warnings
        else "Rebuild the consolidated table from these files?"
    )
    if not typer.confirm(question):
        return

    try:
        with console.status("Rebuilding...") as spinner:
            result = _rebuild_impl(
                bse_bhavcopy=paths.bse,
                nse_bhavcopy=paths.nse,
                zerodha_instruments=paths.zerodha,
                db_path=DEFAULT_DB_PATH,
                include_sgb=include_sgb,
                progress=lambda stage: spinner.update(f"{stage}..."),
            )
    except Exception as exc:
        _print_error(f"Rebuild failed: {exc}")
        return

    _print_rebuild_result(result)
    # The preview already showed its warnings; these arose during the write, such as a backup that could not be removed.
    for warning in result.warnings:
        if warning not in planned.warnings:
            console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")


def _interactive_show_matches(term: str, result: SearchResult) -> None:
    """Show one direct match in full, or list several and offer a row's Zerodha and Yahoo tickers."""
    if result.total == 1 and not result.fuzzy:
        _print_equivalents(result.matches[0], term)
        return

    _print_search_result(term, result, numbered=True)
    if not result.matches:
        return

    selection = typer.prompt("Row number for equivalents (blank to skip)", default="", show_default=False).strip()
    if not selection:
        return
    if selection.isdigit() and 1 <= int(selection) <= len(result.matches):
        _print_equivalents(result.matches[int(selection) - 1])
    else:
        console.print(f"[yellow]Enter a number between 1 and {len(result.matches)}.[/yellow]")


def _interactive_yahoo_update() -> None:
    exchange = typer.prompt("Exchange", default="BSE").strip().upper()
    if exchange not in YAHOO_EXCHANGES:
        _print_error(f"Enter one of {', '.join(YAHOO_EXCHANGES)}.")
        return

    raw_symbols = typer.prompt(
        "Symbols or tickers, comma-separated (blank = all)", default="", show_default=False
    ).strip()
    symbols = _split_columns(raw_symbols) if raw_symbols else None

    raw_limit = typer.prompt("Limit (blank = all)", default="", show_default=False).strip()
    limit: int | None = None
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 0
        if limit < 1:
            _print_error("Enter a positive number, or leave blank for all.")
            return

    missing_only = typer.confirm("Only fetch tickers with no Yahoo fields stored?", default=False)

    raw_stale_days = typer.prompt(
        "Only fetch tickers not fetched in this many days (blank = any age)", default="", show_default=False
    ).strip()
    stale_days: float | None = None
    if raw_stale_days:
        try:
            stale_days = float(raw_stale_days)
        except ValueError:
            stale_days = -1
        if not stale_days >= 0:
            _print_error("Enter a number of days of 0 or more, or leave blank for any age.")
            return

    manager = YahooDataManager(DEFAULT_DB_PATH)
    try:
        planned = manager.update_data(
            exchange=exchange,
            dry_run=True,
            limit=limit,
            missing_only=missing_only,
            symbols=symbols,
            stale_days=stale_days,
        )
    except Exception as exc:
        _print_error(str(exc))
        return

    console.print(
        f"[cyan]{planned.processed} tickers to fetch from Yahoo Finance ({exchange}, {ticker_column(exchange)}).[/cyan]"
    )
    if planned.processed == 0:
        # update_data raises when the column holds no tickers at all, and when a named symbol is not
        # listed, so an empty plan means missing_only or stale_days filtered out every ticker it found.
        if missing_only:
            console.print("[green]Nothing to fetch; every ticker already has Yahoo fields stored.[/green]")
        elif stale_days is not None:
            console.print(f"[green]Nothing to fetch; every ticker was fetched in the last {stale_days:g} days.[/green]")
        else:
            console.print(f"[green]No {exchange} tickers found.[/green]")
        return

    if not typer.confirm("Start the update? This may take a long time."):
        return

    try:
        with _yahoo_progress(exchange, json_output=False) as print_progress:
            result = manager.update_data(
                exchange=exchange,
                limit=limit,
                missing_only=missing_only,
                symbols=symbols,
                stale_days=stale_days,
                progress=print_progress,
            )
    except Exception as exc:
        _print_error(str(exc))
        return

    console.print(f"[green]Processed {result.processed}; wrote {result.written}; skipped {result.skipped}.[/green]")
    for warning in result.warnings:
        console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    show_version: Annotated[bool, typer.Option("--version", help="Show version and exit.")] = False,
) -> None:
    if show_version:
        console.print(__version__)
        raise typer.Exit()

    if ctx.invoked_subcommand is None:
        interactive()


@app.command("version")
def version_command() -> None:
    """Show Stocky version."""
    console.print(__version__)


@app.command()
def interactive() -> None:
    """Run the interactive menu."""
    while True:
        console.print("\n[green]Choose an option[/green]")
        console.print("1. Rebuild stocky.db from scratch")
        console.print("2. Update Yahoo data")
        console.print("3. Import Yahoo JSON files")
        console.print("4. Show database status")
        console.print("5. Look up an instrument")
        console.print("6. Exit")
        choice = typer.prompt("Your choice", default="6").strip()

        if choice == "1":
            _interactive_rebuild()
        elif choice == "2":
            _interactive_yahoo_update()
        elif choice == "3":
            try:
                result = import_yahoo_json_cache(DEFAULT_YAHOO_JSON_CACHE_DIR, DEFAULT_DB_PATH)
            except Exception as exc:
                _print_error(str(exc))
            else:
                console.print(f"[green]Imported {result.imported}; skipped {result.skipped}.[/green]")
        elif choice == "4":
            try:
                _print_status(read_status(DEFAULT_DB_PATH))
            except Exception as exc:
                _print_error(str(exc))
        elif choice == "5":
            term = typer.prompt("Search term").strip()
            try:
                result = search_instruments(term, DEFAULT_DB_PATH)
            except Exception as exc:
                _print_error(str(exc))
            else:
                _interactive_show_matches(term, result)
        elif choice == "6":
            raise typer.Exit()
        else:
            _print_error("Not a valid selection.")


@app.command()
def tui(
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    input_dir: Annotated[
        Path, typer.Option("--input-dir", help="Directory containing bhavcopy files.")
    ] = DEFAULT_BHAVCOPY_DIR,
    zerodha_instruments: Annotated[
        Path,
        typer.Option("--zerodha-instruments", help="Zerodha instruments CSV path."),
    ] = DEFAULT_ZERODHA_INSTRUMENTS,
) -> None:
    """Open the full-screen terminal UI."""
    try:
        from stocky.tui import StockyApp
    except ModuleNotFoundError as exc:
        if exc.name is None or exc.name.partition(".")[0] != "textual":
            raise
        _print_error(
            "The TUI needs Textual. Install it with 'uv sync --extra tui' or "
            "'pip install -e \".[tui]\"' from the repository root."
        )
        raise typer.Exit(1) from exc

    StockyApp(db_path=db_path, input_dir=input_dir, zerodha_instruments=zerodha_instruments).run()


def _rebuild_impl(
    *,
    trade_date: str | None = None,
    latest: bool = False,
    input_dir: Path = DEFAULT_BHAVCOPY_DIR,
    bse_bhavcopy: Path | None = None,
    nse_bhavcopy: Path | None = None,
    zerodha_instruments: Path = DEFAULT_ZERODHA_INSTRUMENTS,
    db_path: Path = DEFAULT_DB_PATH,
    dry_run: bool = False,
    include_sgb: bool = False,
    no_backup: bool = False,
    keep_backups: int = DEFAULT_KEEP_BACKUPS,
    sample_size: int = DEFAULT_DIFF_SAMPLE_SIZE,
    progress: Callable[[str], None] | None = None,
) -> RebuildResult:
    paths = resolve_bhavcopy_paths(
        bse_bhavcopy=bse_bhavcopy,
        nse_bhavcopy=nse_bhavcopy,
        trade_date=_parse_date(trade_date),
        input_dir=input_dir,
        zerodha=zerodha_instruments,
        latest=latest,
    )
    return rebuild_database(
        paths,
        db_path=db_path,
        backup=not no_backup,
        keep_backups=keep_backups,
        dry_run=dry_run,
        include_sgb=include_sgb,
        sample_size=sample_size,
        progress=progress,
    )


@dataclasses.dataclass(frozen=True)
class ImportPreview:
    """What an import step would read in a dry run, and how many rows it would write."""

    source: str
    files: list[Path]
    rows: int
    # Files older than the ones the current rows came from, as the import itself would warn.
    warnings: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class RefreshStep:
    name: str
    # The step's own result, as its command returns it; in a dry run, its preview. None when it has nothing to preview.
    result: object


@dataclasses.dataclass(frozen=True)
class RefreshFailure:
    step: str
    error: str
    # What the step finished before it failed: the brokers that committed, or a summary whose checks failed.
    result: object = None


@dataclasses.dataclass(frozen=True)
class RefreshResult:
    dry_run: bool
    # The steps that finished, in the order they ran.
    steps: list[RefreshStep]
    failure: RefreshFailure | None = None
    not_run: list[str] = dataclasses.field(default_factory=list)


class _RefreshStepError(Exception):
    """A step's failure, carrying what the step finished before it."""

    def __init__(self, message: str, result: object) -> None:
        super().__init__(message)
        self.result = result


def _no_yahoo_progress(exchange: str) -> contextlib.AbstractContextManager[ProgressCallback | None]:
    return contextlib.nullcontext(None)


def _yahoo_resume_command(exchange: str, db_path: Path, stale_days: float | None) -> str:
    """The yahoo update that finishes a refresh's stopped Yahoo step, skipping the tickers it already saved.

    With --stale-days the same age does that. Without it, or with 0, the refresh refetched every ticker, so
    --missing-only would skip every ticker that has any older response and --stale-days 0 would fetch them all
    again; one day skips only those saved since the refresh began.
    """
    days = stale_days if stale_days else 1
    command = ["stocky", "yahoo", "update", "--exchange", exchange, "--stale-days", f"{days:g}"]
    if db_path != DEFAULT_DB_PATH:
        command += ["--db-path", str(db_path)]
    return shlex.join(command)


@dataclasses.dataclass(frozen=True)
class _RefreshContext:
    """What every refresh step needs: the trade date, the database, and the run's options."""

    trade_date: str
    db_path: Path
    dry_run: bool
    stale_days: float | None
    yahoo_progress: Callable[[str], contextlib.AbstractContextManager[ProgressCallback | None]]


def _refresh_rebuild(ctx: _RefreshContext) -> RebuildResult:
    # Keep the SGB rows of an --include-sgb build, as the menu and TUI rebuilds do by default.
    return _rebuild_impl(
        trade_date=ctx.trade_date, db_path=ctx.db_path, dry_run=ctx.dry_run, include_sgb=has_sgb_rows(ctx.db_path)
    )


def _refresh_indices(ctx: _RefreshContext) -> IndicesImportResult | ImportPreview:
    if ctx.dry_run:
        rows = len(load_indices(DEFAULT_ZERODHA_INSTRUMENTS))
        warnings = older_indices_inputs(DEFAULT_ZERODHA_INSTRUMENTS, ctx.db_path)
        return ImportPreview("indices", [DEFAULT_ZERODHA_INSTRUMENTS], rows, warnings)
    return import_indices(DEFAULT_ZERODHA_INSTRUMENTS, ctx.db_path)


def _refresh_debt(ctx: _RefreshContext) -> BseDebtImportResult | ImportPreview:
    archive = newest_bse_debt_archive()
    if ctx.dry_run:
        return ImportPreview(
            "BSE debt", [archive], len(load_bse_debt(archive)), older_bse_debt_inputs(archive, ctx.db_path)
        )
    return import_bse_debt(archive, ctx.db_path)


def _refresh_mutual_funds(ctx: _RefreshContext) -> MutualFundImportResult | ImportPreview:
    if ctx.dry_run:
        rows = len(load_mf_instruments(DEFAULT_ZERODHA_MF_INSTRUMENTS))
        load_amfi_codes(DEFAULT_AMFI_NAV)
        warnings = older_mutual_fund_inputs(DEFAULT_ZERODHA_MF_INSTRUMENTS, DEFAULT_AMFI_NAV, ctx.db_path)
        return ImportPreview("mutual funds", [DEFAULT_ZERODHA_MF_INSTRUMENTS, DEFAULT_AMFI_NAV], rows, warnings)
    return import_mutual_funds(DEFAULT_ZERODHA_MF_INSTRUMENTS, DEFAULT_AMFI_NAV, ctx.db_path)


def _preview_broker(broker: Broker, db_path: Path) -> ImportPreview:
    if broker is Broker.groww:
        files, rows = [DEFAULT_GROWW_INSTRUMENTS], len(load_groww(DEFAULT_GROWW_INSTRUMENTS))
    elif broker is Broker.upstox:
        files, rows = [DEFAULT_UPSTOX_INSTRUMENTS], len(load_upstox(DEFAULT_UPSTOX_INSTRUMENTS))
    else:
        files = [DEFAULT_ALICEBLUE_NSE, DEFAULT_ALICEBLUE_BSE]
        rows = len(load_aliceblue(DEFAULT_ALICEBLUE_NSE, DEFAULT_ALICEBLUE_BSE, db_path))
    by_exchange = older_broker_inputs(broker, files[0], db_path, bse_path=DEFAULT_ALICEBLUE_BSE)
    warnings = list(dict.fromkeys(warning for warnings in by_exchange.values() for warning in warnings))
    return ImportPreview(broker.value, files, rows, warnings)


def _refresh_brokers(ctx: _RefreshContext) -> list[BrokerImportResult] | list[ImportPreview]:
    paths = {
        Broker.groww: DEFAULT_GROWW_INSTRUMENTS,
        Broker.upstox: DEFAULT_UPSTOX_INSTRUMENTS,
        Broker.aliceblue: DEFAULT_ALICEBLUE_NSE,
    }
    results: list = []
    for broker in Broker:
        try:
            if ctx.dry_run:
                results.append(_preview_broker(broker, ctx.db_path))
            else:
                results.extend(import_broker(broker, paths[broker], ctx.db_path, bse_path=DEFAULT_ALICEBLUE_BSE))
        except Exception as exc:
            # Each broker commits on its own, so the ones before the failure stay imported.
            raise _RefreshStepError(str(exc), results) from exc
    return results


def _refresh_yahoo(ctx: _RefreshContext, exchange: str) -> YahooUpdateResult:
    manager = YahooDataManager(ctx.db_path)
    if ctx.dry_run:
        preview = manager.update_data(exchange=exchange, dry_run=True, stale_days=ctx.stale_days)
        # Pruning removes the orphans of both exchanges, so the NSE step prunes them all and the BSE step none.
        return preview if exchange == "NSE" else dataclasses.replace(preview, pruned=0)
    with ctx.yahoo_progress(exchange) as progress:
        try:
            return manager.update_data(exchange=exchange, stale_days=ctx.stale_days, progress=progress)
        except YahooFetchError as exc:
            raise RuntimeError(
                f"{exc.reason} Check the network connection, or wait if Yahoo is rate limiting, then run "
                f"'{_yahoo_resume_command(exchange, ctx.db_path, ctx.stale_days)}' to fetch the tickers this "
                "refresh had not saved yet, and then the steps that did not run."
            ) from exc


def _refresh_summary(ctx: _RefreshContext) -> RefreshSummary | None:
    # Validating the current database would say nothing about the refreshed one.
    if ctx.dry_run:
        return None
    result = build_refresh_summary(ctx.db_path)
    if not result.passed:
        failed = ", ".join(check.name for check in result.checks if not check.passed)
        raise _RefreshStepError(f"Validation failed: {failed}.", result)
    return result


def _refresh_impl(
    *,
    trade_date: str,
    db_path: Path = DEFAULT_DB_PATH,
    dry_run: bool = False,
    stale_days: float | None = None,
    on_start: Callable[[int, int, str], None] | None = None,
    on_done: Callable[[RefreshStep], None] | None = None,
    yahoo_progress: Callable[[str], contextlib.AbstractContextManager[ProgressCallback | None]] = _no_yahoo_progress,
) -> RefreshResult:
    """Run the quarterly refresh in its fixed order and stop at the first step that fails.

    Each step calls the library function its own command calls, with that command's default input
    files, and commits on its own: a failure keeps what the earlier steps wrote. The rebuild runs first
    because Alice Blue's ISINs are looked up in the rebuilt consolidated table, and the Yahoo updates
    run after it so they fetch the rebuilt tickers and prune the responses of tickers it dropped.

    A dry run runs each step's preview against the current database and writes nothing: the rebuild's
    own dry run, the import loaders, and the Yahoo update's count of tickers and orphaned responses.
    """
    ctx = _RefreshContext(trade_date, db_path, dry_run, stale_days, yahoo_progress)
    steps: list[tuple[str, Callable[[], object]]] = [
        ("rebuild", lambda: _refresh_rebuild(ctx)),
        ("indices import", lambda: _refresh_indices(ctx)),
        ("debt import", lambda: _refresh_debt(ctx)),
        ("mf import", lambda: _refresh_mutual_funds(ctx)),
        ("brokers import", lambda: _refresh_brokers(ctx)),
        ("yahoo update NSE", lambda: _refresh_yahoo(ctx, "NSE")),
        ("yahoo update BSE", lambda: _refresh_yahoo(ctx, "BSE")),
        ("summary", lambda: _refresh_summary(ctx)),
    ]
    completed: list[RefreshStep] = []
    for index, (name, run) in enumerate(steps, start=1):
        if on_start is not None:
            on_start(index, len(steps), name)
        try:
            result = run()
        except Exception as exc:
            return RefreshResult(
                dry_run=dry_run,
                steps=completed,
                failure=RefreshFailure(
                    step=name, error=str(exc), result=exc.result if isinstance(exc, _RefreshStepError) else None
                ),
                not_run=[later for later, _ in steps[index:]],
            )
        step = RefreshStep(name=name, result=result)
        completed.append(step)
        if on_done is not None:
            on_done(step)
    return RefreshResult(dry_run=dry_run, steps=completed)


def _print_refresh_step(name: str, result: object, *, dry_run: bool) -> None:
    """Print one refresh step's result the way its own command prints it, or its preview in a dry run."""
    if isinstance(result, RebuildResult):
        _print_rebuild_result(result)
        for warning in result.warnings:
            error_console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")
    elif isinstance(result, ImportPreview):
        _print_import_previews([result])
    elif isinstance(result, IndicesImportResult):
        _print_indices_import_result(result)
    elif isinstance(result, BseDebtImportResult):
        _print_debt_import_result(result)
    elif isinstance(result, MutualFundImportResult):
        _print_mf_import_result(result)
    elif isinstance(result, YahooUpdateResult):
        _print_yahoo_update_result(result)
        if dry_run:
            console.print("[dim]Counted against the current database, before the rebuild.[/dim]")
    elif isinstance(result, RefreshSummary):
        sys.stdout.write(render_markdown(result))
    elif isinstance(result, list) and result:
        if isinstance(result[0], ImportPreview):
            _print_import_previews(result)
        else:
            _print_broker_import_results(result)
    elif name == "summary" and dry_run:
        console.print("[dim]Validates the database once the steps above have written it; nothing to preview.[/dim]")


def _print_import_previews(previews: list[ImportPreview]) -> None:
    for preview in previews:
        files = ", ".join(str(file) for file in preview.files)
        console.print(f"Would import {preview.rows} {escape(preview.source)} rows from {escape(files)}.")
        _print_warnings(preview.warnings)


@app.command()
def refresh(
    trade_date: Annotated[
        str, typer.Option("--date", help="Trade date of the bhavcopies to rebuild from, YYYY-MM-DD.")
    ],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show every step's preview in one run without writing anything.")
    ] = False,
    stale_days: Annotated[
        float | None,
        typer.Option(
            "--stale-days",
            min=0,
            help="Only fetch Yahoo tickers with no fields stored or ones fetched more than this many days ago.",
        ),
    ] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    summary_output: Annotated[
        Path,
        typer.Option("--summary-output", help="Markdown file the summary step writes, passed or failed."),
    ] = DEFAULT_REFRESH_SUMMARY,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the result as JSON on stdout and step and progress events on stderr."),
    ] = False,
) -> None:
    """Run the quarterly refresh in order: rebuild, indices, debt, mutual funds, brokers, Yahoo NSE and BSE, summary.

    The rebuild keeps SGB rows when the current table has them. Each step reads its command's default input files.

    The summary step writes the refresh summary to --summary-output, passed or failed. A dry run writes nothing.

    Each step commits on its own. The refresh stops at the first step that fails and exits with status 1.
    """
    _parse_date(trade_date)

    def on_start(index: int, total: int, name: str) -> None:
        if json_output:
            sys.stderr.write(json.dumps({"event": "step", "index": index, "total": total, "step": name}) + "\n")
            sys.stderr.flush()
        else:
            console.rule(f"Step {index}/{total}: {name}")

    def on_done(step: RefreshStep) -> None:
        if not json_output:
            _print_refresh_step(step.name, step.result, dry_run=dry_run)

    result = _refresh_impl(
        trade_date=trade_date,
        db_path=db_path,
        dry_run=dry_run,
        stale_days=stale_days,
        on_start=on_start,
        on_done=on_done,
        yahoo_progress=lambda exchange: _yahoo_progress(exchange, json_output),
    )

    if json_output:
        _emit_json(result)

    failure = result.failure
    summary = next((step.result for step in result.steps if isinstance(step.result, RefreshSummary)), None)
    if failure is not None and isinstance(failure.result, RefreshSummary):
        summary = failure.result
    if summary is not None:
        # Written passed or failed, as `stocky summary --output` does, so a failed check can be read in the file.
        summary_output.parent.mkdir(parents=True, exist_ok=True)
        summary_output.write_text(render_markdown(summary), encoding="utf-8")
        if not json_output:
            error_console.print(f"Wrote the refresh summary to {escape(str(summary_output))}.")

    if failure is not None:
        if not json_output and failure.result is not None:
            _print_refresh_step(failure.step, failure.result, dry_run=dry_run)
        completed = ", ".join(step.name for step in result.steps) or "none"
        failed_at = len(result.steps) + 1
        total = failed_at + len(result.not_run)
        _print_error(
            f"Refresh stopped at step {failed_at} of {total}, {failure.step}: {failure.error}\n"
            f"Completed: {completed}.\n"
            f"Not run: {', '.join(result.not_run) or 'none'}."
        )
        raise typer.Exit(1)

    if not json_output:
        message = "Dry run complete; nothing was written." if dry_run else "Refresh complete."
        console.print(f"[green]{message}[/green]")


@app.command()
def rebuild(
    trade_date: Annotated[str | None, typer.Option("--date", help="Resolve bhavcopy filenames for YYYY-MM-DD.")] = None,
    latest: Annotated[
        bool,
        typer.Option("--latest", help="Use the latest matching BSE/NSE files in --input-dir."),
    ] = False,
    input_dir: Annotated[
        Path, typer.Option("--input-dir", help="Directory containing bhavcopy files.")
    ] = DEFAULT_BHAVCOPY_DIR,
    bse_bhavcopy: Annotated[Path | None, typer.Option("--bse-bhavcopy", help="Explicit BSE bhavcopy path.")] = None,
    nse_bhavcopy: Annotated[Path | None, typer.Option("--nse-bhavcopy", help="Explicit NSE bhavcopy path.")] = None,
    zerodha_instruments: Annotated[
        Path,
        typer.Option("--zerodha-instruments", help="Zerodha instruments CSV path."),
    ] = DEFAULT_ZERODHA_INSTRUMENTS,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite output DB path.")] = DEFAULT_DB_PATH,
    include_sgb: Annotated[
        bool,
        typer.Option(
            "--include-sgb",
            help="Add sovereign gold bonds (NSE GB and BSE G SGB series) as ins_type 'sgb'.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Build the table and compare it with the current database without writing anything.",
        ),
    ] = False,
    no_backup: Annotated[
        bool,
        typer.Option("--no-backup", help="Do not back up an existing DB before writing."),
    ] = False,
    keep: Annotated[
        int,
        typer.Option(
            "--keep",
            min=1,
            help="After a successful rebuild, delete older backups of the DB so this many remain.",
        ),
    ] = DEFAULT_KEEP_BACKUPS,
    sample: Annotated[
        int,
        typer.Option("--sample", min=0, help="Number of added, removed, and changed rows to show from the comparison."),
    ] = DEFAULT_DIFF_SAMPLE_SIZE,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Rebuild the consolidated instruments table."""
    try:
        result = _rebuild_impl(
            trade_date=trade_date,
            latest=latest,
            input_dir=input_dir,
            bse_bhavcopy=bse_bhavcopy,
            nse_bhavcopy=nse_bhavcopy,
            zerodha_instruments=zerodha_instruments,
            db_path=db_path,
            dry_run=dry_run,
            include_sgb=include_sgb,
            no_backup=no_backup,
            keep_backups=keep,
            sample_size=sample,
        )
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_rebuild_result(result)
        for warning in result.warnings:
            error_console.print(f"[yellow]Warning: {escape(warning)}[/yellow]")


@app.command()
def status(
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Show database statistics, coverage, and Yahoo data freshness."""
    try:
        result = read_status(db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_status(result)


@app.command()
def summary(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Markdown file to write. Omit to print it on stdout."),
    ] = None,
    sample: Annotated[
        int,
        typer.Option("--sample", min=0, help="Number of tickers without a Yahoo response to list per exchange."),
    ] = DEFAULT_MISSING_SAMPLE_SIZE,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the summary as JSON on stdout.")] = False,
) -> None:
    """Validate the database and write the refresh summary: sources, row counts, and Yahoo gaps.

    Exits with status 1 when a validation check fails, after writing the summary.
    """
    try:
        result = build_refresh_summary(db_path, sample_size=sample)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    elif output is None:
        sys.stdout.write(render_markdown(result))
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(render_markdown(result), encoding="utf-8")
        error_console.print(f"Wrote the refresh summary to {escape(str(output))}.")

    if not result.passed:
        failed = ", ".join(check.name for check in result.checks if not check.passed)
        _print_error(f"Validation failed: {failed}.")
        raise typer.Exit(1)


@app.command()
def query(
    term: Annotated[str, typer.Argument(help="Symbol, ISIN, BSE scrip code, or name fragment.")],
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    exact: Annotated[
        bool, typer.Option("--exact", help="Match symbols/ISIN/code exactly instead of substring search.")
    ] = False,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Look up an instrument across all symbol namespaces."""
    try:
        result = search_instruments(term, db_path, limit=limit, exact=exact)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json({"term": term, **dataclasses.asdict(result)})
    else:
        _print_search_result(term, result)


@app.command()
def lookup(
    identifier: Annotated[str, typer.Argument(help="Exact symbol, ISIN, BSE scrip code, or name.")],
    limit: Annotated[
        int, typer.Option("--limit", help="Maximum number of candidates to display when the identifier is ambiguous.")
    ] = 20,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Show every known identifier for one exact match."""
    try:
        result = search_instruments(identifier, db_path, exact=True, limit=limit)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if result.total == 0:
        _print_error(
            f"No instrument matches '{identifier}' exactly.\n"
            f"Try 'stocky query {shlex.quote(identifier)}' for a fuzzy search."
        )
        raise typer.Exit(1)
    if result.total > 1:
        if json_output:
            _emit_json({"identifier": identifier, **dataclasses.asdict(result)})
            error_console.print("[dim]Multiple instruments match; refine the identifier.[/dim]")
        else:
            _print_search_result(identifier, result)
            console.print("[dim]Multiple instruments match; refine the identifier.[/dim]")
        return

    if json_output:
        _emit_json(result.matches[0])
    else:
        _print_equivalents(result.matches[0], identifier)


@app.command()
def explore(
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Search instruments and inspect their equivalent identifiers."""
    if limit < 1:
        _print_error("Limit must be at least 1.")
        raise typer.Exit(1)

    if not db_path.exists():
        _print_error(missing_database_message(db_path, "stocky rebuild"))
        raise typer.Exit(1)

    while True:
        term = typer.prompt("Search (blank to quit)", default="", show_default=False, err=json_output).strip()
        if not term:
            (error_console if json_output else console).print("[dim]Bye.[/dim]")
            return

        try:
            result = search_instruments(term, db_path, limit=limit)
        except ValueError as exc:
            _print_error(str(exc))
            continue
        except Exception as exc:
            _print_error(str(exc))
            raise typer.Exit(1) from exc

        if json_output:
            _emit_json({"term": term, **dataclasses.asdict(result)})
        else:
            _print_search_result(term, result, numbered=True)
        if not result.matches:
            continue

        while True:
            selection = typer.prompt(
                "Row number for equivalents (blank to search again)", default="", show_default=False, err=json_output
            ).strip()
            if not selection:
                break
            try:
                row_number = int(selection)
            except ValueError:
                row_number = 0
            if not 1 <= row_number <= len(result.matches):
                (error_console if json_output else console).print(
                    f"[yellow]Enter a number between 1 and {len(result.matches)}.[/yellow]"
                )
                continue

            if json_output:
                _emit_json(result.matches[row_number - 1])
            else:
                _print_equivalents(result.matches[row_number - 1])
            break


@app.command()
def export(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="File to write. Omit to write to stdout."),
    ] = None,
    format: Annotated[
        str | None,
        typer.Option("--format", help="Output format: csv, json, or parquet. Inferred from --output when omitted."),
    ] = None,
    columns: Annotated[
        str | None,
        typer.Option("--columns", help="Comma-separated columns to export, in the order given."),
    ] = None,
    require: Annotated[
        str | None,
        typer.Option("--require", help="Comma-separated columns that must be populated for a row to be exported."),
    ] = None,
    tickers: Annotated[
        str | None,
        typer.Option(
            "--tickers",
            help=(
                "Write one ticker per line from this column "
                "(nse_symbol, bse_symbol, bse_sc_code, zd_ns, zd_bo, yq_ns, or yq_bo)."
            ),
        ),
    ] = None,
    suffix: Annotated[
        str | None,
        typer.Option("--suffix", help="Text appended to every ticker. Needs --tickers."),
    ] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
) -> None:
    """Export the consolidated table to CSV, JSON, or Parquet, or write a ticker list."""
    try:
        if tickers is not None:
            if format is not None or columns is not None:
                raise ValueError(
                    "--tickers writes a plain ticker list; it cannot be combined with --format or --columns."
                )
            result = export_tickers(
                db_path,
                output=output,
                column=tickers.strip(),
                suffix=suffix or "",
                require=_split_columns(require),
            )
        else:
            if suffix is not None:
                raise ValueError("--suffix only applies with --tickers.")
            result = export_consolidated(
                db_path,
                output=output,
                format=format,
                columns=_split_columns(columns),
                require=_split_columns(require),
            )
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if result.output is None:
        return
    if result.format == "tickers":
        console.print(
            f"[green]Wrote {result.rows} tickers from {escape(result.columns[0])} "
            f"to {escape(str(result.output))}.[/green]"
        )
    else:
        console.print(
            f"[green]Wrote {result.rows} rows ({escape(', '.join(result.columns))}) "
            f"to {escape(str(result.output))} as {result.format}.[/green]"
        )


def _print_translate_result(result: TranslateResult) -> None:
    """Report on stderr, so stdout carries only the translated file when no --output is given."""
    added = ", ".join(result.added)
    error_console.print(
        f"[green]Added {escape(added)} to {result.matched} of {result.rows} rows, "
        f"matching the '{escape(result.column)}' column.[/green]"
    )
    for label, values, count, why in (
        ("Not found", result.unmatched, result.unmatched_count, "no instrument has this value"),
        ("Ambiguous", result.ambiguous, result.ambiguous_count, "more than one instrument has this value"),
    ):
        if count:
            more = f", and {count - len(values)} more" if count > len(values) else ""
            error_console.print(f"[yellow]{label} ({why}), left empty: {escape(', '.join(values))}{more}.[/yellow]")
    if result.unmatched_count:
        error_console.print("[dim]Run 'stocky query <value>' to see whether a value was renamed.[/dim]")
    if result.output is not None:
        error_console.print(f"Wrote {escape(str(result.output))}.")


@app.command()
def translate(
    input_file: Annotated[Path, typer.Argument(help="CSV file with a header row, such as a broker's holdings export.")],
    from_column: Annotated[
        str,
        typer.Option("--from", help=f"Which identifier the file holds: {', '.join(FROM_COLUMNS)}."),
    ],
    to_columns: Annotated[
        str,
        typer.Option("--to", help=f"Comma-separated identifiers to add, as new columns: {', '.join(TO_COLUMNS)}."),
    ],
    column: Annotated[
        str | None,
        typer.Option(
            "--column", help="The file's column that holds the values. Default: one named after --from, else 'symbol'."
        ),
    ] = None,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="File to write. Omit to write to stdout.")
    ] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
) -> None:
    """Add identifiers to every row of a CSV file, such as Yahoo tickers for a list of Zerodha symbols.

    The file keeps its own columns and rows; the new columns go at the end. A value that matches no instrument,
    or more than one, leaves its new cells empty and is listed on stderr.
    """
    try:
        text, result = translate_csv(
            input_file,
            from_column=from_column.strip(),
            to_columns=_split_columns(to_columns) or [],
            column=column,
            output=output,
            db_path=db_path,
        )
        if output is None:
            sys.stdout.write(text)
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text, encoding="utf-8")
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    _print_translate_result(result)


@app.command()
def snapshot(
    output_dir: Annotated[
        Path, typer.Option("--output-dir", help="Directory that holds versioned snapshots.")
    ] = DEFAULT_SNAPSHOT_DIR,
    version: Annotated[
        str | None,
        typer.Option("--version", help="Snapshot version label. Defaults to today's UTC date (YYYY-MM-DD)."),
    ] = None,
    formats: Annotated[
        str | None,
        typer.Option("--formats", help=f"Comma-separated formats to write. Default: {','.join(SNAPSHOT_FORMATS)}."),
    ] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Write a versioned, checksummed snapshot of the consolidated table that downstream projects can pin."""
    try:
        result = create_snapshot(db_path, output_dir=output_dir, version=version, formats=_split_columns(formats))
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
        return

    console.print(
        f"[green]Wrote snapshot {escape(result.version)} ({result.rows} rows) to {escape(str(result.directory))}.[/green]"
    )
    for file in result.files:
        console.print(f"  {escape(file.name)}  sha256 {file.sha256}")


@app.command()
def screen(
    exchange: Annotated[
        str | None, typer.Option("--exchange", help="Only NSE (yq_ns tickers) or BSE (yq_bo tickers) listings.")
    ] = None,
    market_cap_gt: Annotated[
        float | None, typer.Option("--market-cap-gt", min=0, help="Market cap above this many crore.")
    ] = None,
    market_cap_lt: Annotated[
        float | None, typer.Option("--market-cap-lt", min=0, help="Market cap below this many crore.")
    ] = None,
    sector: Annotated[str | None, typer.Option("--sector", help="Sector containing this text, any case.")] = None,
    industry: Annotated[str | None, typer.Option("--industry", help="Industry containing this text, any case.")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="Maximum number of listings to display.")] = 20,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Screen listings by stored Yahoo market cap, sector, and industry, largest market cap first.

    Reads only the Yahoo fields stored in the database; it never calls Yahoo Finance.
    """
    try:
        result = screen_instruments(
            db_path,
            exchange=exchange,
            market_cap_gt=market_cap_gt,
            market_cap_lt=market_cap_lt,
            sector=sector,
            industry=industry,
            limit=limit,
        )
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json({"total": result.total, "rows": [row.as_record() for row in result.rows]})
    else:
        _print_screen_result(result)


@contextlib.contextmanager
def _yahoo_progress(exchange: str, json_output: bool) -> Iterator[ProgressCallback]:
    """Yield the progress callback that suits the output mode: JSON lines, a bar, or plain lines."""

    def json_progress(index: int, total: int, written: int, skipped: int) -> None:
        sys.stderr.write(
            json.dumps(
                {"event": "progress", "processed": index, "total": total, "written": written, "skipped": skipped}
            )
            + "\n"
        )
        sys.stderr.flush()

    def plain_progress(index: int, total: int, written: int, skipped: int) -> None:
        if index % PLAIN_PROGRESS_EVERY == 0 or index == total:
            error_console.print(f"{index}/{total} processed; {written} written; {skipped} skipped")

    if json_output:
        yield json_progress
        return

    if not error_console.is_terminal:
        yield plain_progress
        return

    bar = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("{task.fields[written]} written, {task.fields[skipped]} skipped"),
        TimeRemainingColumn(),
        console=error_console,
    )
    task_id: TaskID | None = None

    def bar_progress(index: int, total: int, written: int, skipped: int) -> None:
        nonlocal task_id
        if task_id is None:
            task_id = bar.add_task(
                f"Fetching {exchange}", total=total, completed=index, written=written, skipped=skipped
            )
        bar.update(task_id, completed=index, written=written, skipped=skipped)

    with bar:
        yield bar_progress


@yahoo_app.command("update")
def yahoo_update(
    exchange: Annotated[
        str, typer.Option("--exchange", help="Exchange to query: BSE (yq_bo tickers) or NSE (yq_ns tickers).")
    ] = "BSE",
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Count tickers without calling Yahoo Finance.")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="Optional maximum number of tickers to process.")] = None,
    missing_only: Annotated[
        bool,
        typer.Option("--missing-only", help="Only fetch tickers that have no Yahoo fields stored yet."),
    ] = False,
    symbols: Annotated[
        str | None,
        typer.Option(
            "--symbols",
            help="Comma-separated tickers or exchange symbols to fetch, such as RELIANCE.NS,INFY. "
            "Each must be listed for --exchange.",
        ),
    ] = None,
    stale_days: Annotated[
        float | None,
        typer.Option(
            "--stale-days",
            min=0,
            help="Only fetch tickers with no Yahoo fields stored or ones fetched more than this many days ago.",
        ),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the result as JSON on stdout and progress events as JSON lines on stderr."),
    ] = False,
) -> None:
    """Fetch Yahoo Finance responses: the raw responses go to the cache file, their fields to the database.

    The cache file sits beside the database, named after it: data/output/stocky_yahoo_cache.db by default.
    """
    try:
        with _yahoo_progress(exchange, json_output) as print_progress:
            result = YahooDataManager(db_path).update_data(
                exchange=exchange,
                dry_run=dry_run,
                limit=limit,
                missing_only=missing_only,
                symbols=_split_columns(symbols),
                stale_days=stale_days,
                progress=print_progress,
            )
    except Exception as exc:
        if json_output:
            sys.stderr.write(json.dumps({"event": "error", "message": str(exc)}) + "\n")
            sys.stderr.flush()
        else:
            _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_yahoo_update_result(result)


@yahoo_app.command("import-cache")
def yahoo_import_cache(
    cache_dir: Annotated[
        Path,
        typer.Option("--cache-dir", help="Directory of legacy JSON files."),
    ] = DEFAULT_YAHOO_JSON_CACHE_DIR,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Import legacy Yahoo JSON files into the cache file and their fields into the database."""
    try:
        result = import_yahoo_json_cache(cache_dir, db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc
    if json_output:
        _emit_json(result)
    else:
        console.print(f"[green]Imported {result.imported}; skipped {result.skipped}.[/green]")


@yahoo_app.command("fields")
def yahoo_fields(
    identifier: Annotated[str, typer.Argument(help="Exact symbol, Yahoo ticker, ISIN, BSE scrip code, or name.")],
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Show the stored Yahoo fields of an instrument, one table per exchange that lists it."""
    try:
        rows = lookup_fields(identifier, db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if not rows:
        _print_error(
            f"No instrument with a Yahoo ticker matches '{identifier}' exactly.\n"
            f"Try 'stocky query {shlex.quote(identifier)}' for a fuzzy search."
        )
        raise typer.Exit(1)

    if json_output:
        _emit_json([row.as_record() for row in rows])
        return
    for row in rows:
        _print_yahoo_fields(row)


@yahoo_app.command("enriched")
def yahoo_enriched(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="File to write. Omit to write to stdout."),
    ] = None,
    format: Annotated[
        str | None,
        typer.Option("--format", help="Output format: csv, json, or parquet. Inferred from --output when omitted."),
    ] = None,
    exchange: Annotated[
        str | None, typer.Option("--exchange", help="Only NSE (yq_ns tickers) or BSE (yq_bo tickers) listings.")
    ] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
) -> None:
    """Export the consolidated table enriched with stored Yahoo fields, one row per instrument per exchange."""
    try:
        result = export_enriched(db_path, output=output, format=format, exchange=exchange)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if result.output is not None:
        console.print(
            f"[green]Wrote {result.rows} enriched rows to {escape(str(result.output))} as {result.format}.[/green]"
        )


@mf_app.command("import")
def mf_import(
    mf_instruments: Annotated[
        Path,
        typer.Option("--mf-instruments", help="Zerodha mutual fund instruments CSV path."),
    ] = DEFAULT_ZERODHA_MF_INSTRUMENTS,
    amfi: Annotated[Path, typer.Option("--amfi", help="AMFI NAVAll.txt path.")] = DEFAULT_AMFI_NAV,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Replace the mutual_funds table with the schemes in Zerodha's mutual fund instruments file."""
    try:
        result = import_mutual_funds(mf_instruments, amfi, db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_mf_import_result(result)


@mf_app.command("query")
def mf_query(
    term: Annotated[str, typer.Argument(help="ISIN, Zerodha identifier, AMFI code, scheme name, or AMC fragment.")],
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    exact: Annotated[
        bool, typer.Option("--exact", help="Match the ISIN, Zerodha identifier, AMFI code, or full name exactly.")
    ] = False,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Look up a mutual fund by ISIN, Zerodha identifier, AMFI code, name, or AMC."""
    try:
        result = search_mutual_funds(term, db_path, limit=limit, exact=exact)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json({"term": term, **dataclasses.asdict(result)})
    else:
        _print_mf_search_result(term, result)


@debt_app.command("import")
def debt_import(
    ctx: typer.Context,
    file: Annotated[Path | None, typer.Option("--file", help="BSE debt bhavcopy zip path.")] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Replace the bse_debt table with the instruments in a BSE debt bhavcopy archive."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    try:
        result = import_bse_debt(file if file is not None else newest_bse_debt_archive(), db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_debt_import_result(result)


@debt_app.command("query")
def debt_query(
    ctx: typer.Context,
    term: Annotated[str, typer.Argument(help="ISIN, scrip code, symbol, or name fragment.")],
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    exact: Annotated[bool, typer.Option("--exact", help="Match the ISIN, scrip code, or symbol exactly.")] = False,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Look up BSE debt by ISIN, scrip code, symbol, or name."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    try:
        result = search_bse_debt(term, db_path, limit=limit, exact=exact)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json({"term": term, **dataclasses.asdict(result)})
    else:
        _print_debt_search_result(term, result)


@indices_app.command("import")
def indices_import(
    ctx: typer.Context,
    file: Annotated[Path, typer.Option("--file", help="Zerodha instruments CSV path.")] = DEFAULT_ZERODHA_INSTRUMENTS,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Replace the indices table with the INDICES rows in Zerodha's instruments file."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    try:
        result = import_indices(file, db_path)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json(result)
    else:
        _print_indices_import_result(result)


@indices_app.command("query")
def indices_query(
    ctx: typer.Context,
    term: Annotated[str, typer.Argument(help="Symbol, instrument token, exchange token, or name fragment.")],
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    exact: Annotated[
        bool, typer.Option("--exact", help="Match the symbol, instrument token, or exchange token exactly.")
    ] = False,
    exchange: Annotated[str | None, typer.Option("--exchange", help="Filter by exchange, case-insensitive.")] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Look up a market index by symbol, instrument token, exchange token, or name."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    try:
        result = search_indices(term, db_path, limit=limit, exact=exact, exchange=exchange)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc

    if json_output:
        _emit_json({"term": term, **dataclasses.asdict(result)})
    else:
        _print_indices_search_result(term, result)


@brokers_app.command("import")
def brokers_import(
    ctx: typer.Context,
    broker: Annotated[
        list[Broker] | None, typer.Option("--broker", help="Import only these brokers; repeat to select several.")
    ] = None,
    groww: Annotated[Path, typer.Option("--groww", help="Groww instruments CSV path.")] = DEFAULT_GROWW_INSTRUMENTS,
    upstox: Annotated[Path, typer.Option("--upstox", help="Upstox gzip JSON path.")] = DEFAULT_UPSTOX_INSTRUMENTS,
    aliceblue_nse: Annotated[
        Path, typer.Option("--aliceblue-nse", help="Alice Blue NSE CSV path.")
    ] = DEFAULT_ALICEBLUE_NSE,
    aliceblue_bse: Annotated[
        Path, typer.Option("--aliceblue-bse", help="Alice Blue BSE CSV path.")
    ] = DEFAULT_ALICEBLUE_BSE,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
) -> None:
    """Replace each selected broker's cash-market mappings in its own transaction."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    paths = {Broker.groww: groww, Broker.upstox: upstox, Broker.aliceblue: aliceblue_nse}
    results: list[BrokerImportResult] = []
    for selected in dict.fromkeys(broker or list(Broker)):
        try:
            results.extend(import_broker(selected, paths[selected], db_path, bse_path=aliceblue_bse))
        except Exception as exc:
            # Earlier brokers have committed independently. Show their counts before the error.
            if results:
                _print_broker_import_results(results)
            _print_error(str(exc))
            raise typer.Exit(1) from exc
    _print_broker_import_results(results)


@brokers_app.command("query")
def brokers_query(
    ctx: typer.Context,
    term: Annotated[str, typer.Argument(help="ISIN, symbol, token, broker key, or name fragment.")],
    limit: Annotated[int, typer.Option("--limit", help="Maximum number of matches to display.")] = 20,
    exact: Annotated[bool, typer.Option("--exact", help="Match identifiers exactly.")] = False,
    broker: Annotated[Broker | None, typer.Option("--broker", help="Filter by broker.")] = None,
    exchange: Annotated[str | None, typer.Option("--exchange", help="Filter by exchange, case-insensitive.")] = None,
    db_path: Annotated[Path, typer.Option("--db-path", help="SQLite DB path.")] = DEFAULT_DB_PATH,
    db_alias: DbAliasOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON on stdout.")] = False,
) -> None:
    """Look up broker cash-market identifiers or a symbol/name fragment."""
    db_path = _db_path_or_alias(ctx, db_path, db_alias)
    try:
        result = search_brokers(term, db_path, limit=limit, exact=exact, broker=broker, exchange=exchange)
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(1) from exc
    if json_output:
        _emit_json({"term": term, **dataclasses.asdict(result)})
    else:
        _print_broker_search_result(term, result)


app.add_typer(yahoo_app, name="yahoo")
app.add_typer(mf_app, name="mf")
app.add_typer(debt_app, name="debt")
app.add_typer(indices_app, name="indices")
app.add_typer(brokers_app, name="brokers")


def main() -> None:
    app()
