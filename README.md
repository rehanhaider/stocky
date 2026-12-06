[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-46a4ff.svg)](https://docs.astral.sh/ruff/)
[![license](https://img.shields.io/github/license/rehanhaider/stocky)](https://choosealicense.com/licenses/gpl-3.0/)

# Stocky McStockface
**Stocky Will help you generate a consolidated list of Instruments**
1. by mapping their ISIN codes to
    1. BSE Stock codes and symbols
    2. NSE symbols
    3. Zerodha symbols
    4. Yahoo symbols (Both .NS and .BO)

## Database tables

`data/output/stocky.db` holds the `consolidated` table, one row per ISIN with its BSE, NSE, Zerodha, and Yahoo
symbols, the separate `mutual_funds`, `bse_debt`, `indices`, and `broker_symbols` tables, `yahoo_fields`, the
fields Stocky reads from each ticker's Yahoo Finance response, and `consolidated_changes`, every value a rebuild changed
in `consolidated`, so a renamed or delisted symbol can still be traced to its ISIN. The [schema reference](docs/schema.md) lists each
table's columns and sources.

The raw Yahoo responses are not in `stocky.db`. `stocky yahoo update` keeps them in a cache file beside the database,
`data/output/stocky_yahoo_cache.db`, which Git ignores.

## Release data

Release `v4.1.0` refreshes the database from the 2026-12-04 sources and adds the `consolidated_changes` history,
stale-input warnings, and `stocky translate`; see the [v4.1.0 release notes](docs/releases/v4.1.0.md). The
[v4.0.0 notes](docs/releases/v4.0.0.md) describe the move of raw Yahoo responses out of the file, the
[v3.0.0 notes](docs/releases/v3.0.0.md) the tables, labels, and schema number added before it, and the
[v2.0.0 notes](docs/releases/v2.0.0.md) the earlier column change. `data/output/stocky.db` is versioned with the
repository; pin the release tag to use that database version.

### Quick start for consumers

Download the database at a release tag and check its hash:

```bash
curl -fLo stocky.db https://raw.githubusercontent.com/rehanhaider/stocky/v4.1.0/data/output/stocky.db
shasum -a 256 stocky.db
```

SHA-256 for `v4.1.0`: `330fa524f03c433d75e8501714565ebacd3349dd4a591deb7dd2b84ddd6f29a9`.

Look up an instrument's identifiers on both exchanges:

```bash
sqlite3 -header -column stocky.db \
  "SELECT isin, ins_type, nse_symbol, bse_sc_code, zd_ns, yq_ns, yq_bo FROM consolidated WHERE nse_symbol = 'RELIANCE';"
```

```text
isin          ins_type  nse_symbol  bse_sc_code  zd_ns     yq_ns        yq_bo
------------  --------  ----------  -----------  --------  -----------  -----------
INE002A01018  equity    RELIANCE    500325       RELIANCE  RELIANCE.NS  RELIANCE.BO
```

The file records its table layout as a schema number in `PRAGMA user_version`, and `stocky status` and `stocky summary`
show it. Every rebuild writes the number. The imports and Yahoo commands write it too, but only into a file that a
rebuild has already numbered, or one with no `consolidated` table: only a rebuild can vouch for `consolidated`, so a file
written before Stocky recorded the number keeps reading 0 until its next rebuild.

```bash
sqlite3 stocky.db 'PRAGMA user_version'
```

# Installation
Clone the repository.

```bash
git clone https://github.com/rehanhaider/stocky.git
cd stocky
```

Install dependencies with `uv`.

```bash
uv sync
```

# Instructions

## Inputs needed
### You need to download 3 files
1. BSE Bhavcopy: Download from `https://www.bseindia.com/markets/MarketInfo/BhavCopy.aspx`.
2. NSE Bhavcopy:
    - Current files: Download `CM-UDiFF Common Bhavcopy Final (zip)` from `https://www.nseindia.com/all-reports`, or open the date-specific archive URL:
      `https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip`
    - Example direct file:
      `https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20260522_F_0000.csv.zip`
    - Legacy files before 2024-07-08 use the older `NSE-cmDDMONYYYYbhav.csv` filename convention.
    - This project treats exchange bhavcopies as manually downloaded local inputs; do not add automated NSE downloads here.
3. Zerodha Instruments: Download from `https://api.kite.trade/instruments`
4. Mutual funds: Zerodha mutual fund instruments from `https://api.kite.trade/mf/instruments`
   and AMFI scheme codes from `https://www.amfiindia.com/spages/NAVAll.txt`. Both files are required for `mf import`.
5. BSE debt: download `https://www.bseindia.com/download/BhavCopy/Debt/DEBTBHAVCOPY<DDMMYYYY>.zip`,
   replacing `<DDMMYYYY>` with the trade date, such as `16102026`.

`stocky summary` fails when the `mutual_funds`, `bse_debt`, `indices`, or `broker_symbols` table is empty, so a full
refresh needs all of these files and the broker files listed under the `brokers import` command below.

### Then place these files in the following locations
1. BSE Bhavcopy: `data/marketData/bhavCopies`
2. NSE Bhavcopy: `data/marketData/bhavCopies`. Current NSE UDiFF `.csv.zip` files can be used directly.
3. Zerodha Instruments: `data/marketData/zerodha`. The filename should be `instruments.csv`
4. Zerodha mutual fund instruments: `data/marketData/zerodha`. The filename should be `mf_instruments.csv`
   AMFI scheme codes: `data/marketData/amfi/NAVAll.txt`.
5. BSE debt bhavcopy archives: `data/marketData/bhavCopies/bseDebt`. Keep the `DEBTBHAVCOPY<DDMMYYYY>.zip` filename;
   the loader reads `fgroup<DDMMYYYY>.csv`, `icdm<DDMMYYYY>.csv`, and `wdm<DDMMYYYY>.csv` directly from the zip.

Raw market data files are local inputs and are ignored by Git. The durable output is `data/output/stocky.db`. The
Yahoo response cache, `data/output/stocky_yahoo_cache.db`, stays local too.

## Running the app

Run the interactive menu:

```bash
uv run stocky
```

The rebuild option lists the BSE/NSE bhavcopy pairs it found in `data/marketData/bhavCopies`, lets you pick one by row
number or trade date, asks whether to include sovereign gold bonds, and previews the resolved files, their row counts,
and the row changes before you confirm the rebuild. The Yahoo option asks for the exchange, optional symbols, an optional
limit, whether to fetch only tickers without Yahoo fields, and an optional stale-days age, then shows how many tickers it will fetch
and a progress bar while it runs. Both options run exactly what `stocky rebuild` and `stocky yahoo update` run.

Open the full-screen terminal UI:

```bash
uv sync --extra tui
uv run stocky tui
```

The TUI needs the optional Textual extra; install it with `uv sync --extra tui` or `pip install -e ".[tui]"` from the repository root. It has four tabs
over the same code as the commands:

- **Rebuild** resolves the bhavcopies from the latest pair, a discovered trade date, or files you pick in the file tree,
  previews each file's row count, and shows each stage and any validation failure while `stocky rebuild` runs. The
  **Rebuild** button first runs a dry run and shows its row changes; it writes only after you choose **Write database**.
- **Yahoo update** takes the exchange, symbols, limit, missing-only, and stale-days choices, counts the tickers to fetch,
  and shows a live progress bar while `stocky yahoo update` runs.
- **Status** shows the `stocky status` tables, opens the database folder, and exports the consolidated table to CSV, JSON,
  or Parquet.
- **Search** lists matches for a symbol, ISIN, BSE scrip code, or name; select a row to see its equivalents.

A log panel under the tabs records every run's progress and errors. `stocky tui` accepts `--db-path`, `--input-dir`, and
`--zerodha-instruments`. Press `q` to quit; a running rebuild or Yahoo update stops at its next step first.

Rebuild the SQLite database using the latest matching BSE/NSE bhavcopy pair:

```bash
uv run stocky rebuild --latest
```

Preview a rebuild without writing anything. The dry run compares the rebuilt table with the current one by ISIN and
shows the source row counts, the added, removed, changed, and unchanged rows, per-column change counts, and up to
`--sample` example rows of each kind (default 5):

```bash
uv run stocky rebuild --latest --dry-run
```

Before it backs up or writes anything, a rebuild checks its inputs and stops with an error when:

- the BSE and NSE bhavcopies are from different trade dates, or a file name carries no trade date. Rename such a file to
  its exchange's standard name, such as `BhavCopy_BSE_CM_0_0_0_20260717_F_0000.CSV`; the error lists every pattern;
- the rebuilt table is empty, or has rows with no ISIN or ISINs on more than one row. The error lists them.

When the bhavcopies are older than the ones that built the current table, the rebuild prints a warning on stderr and
adds it to the `warnings` list of `--json` output. It warns the same way when the Zerodha instruments file differs from
the one that built the current table and was modified before it: that file carries no date, so its modification time is
the only clue. The interactive menu and the terminal UI show the warnings and ask before writing. A dry run applies the
same checks and warnings.

Include sovereign gold bonds in both the preview and the rebuild:

```bash
uv run stocky rebuild --date 2026-07-17 --include-sgb --dry-run
uv run stocky rebuild --date 2026-07-17 --include-sgb
```

A rebuild without `--include-sgb` drops the SGB rows. The interactive menu's "Include sovereign gold bonds" prompt and
the terminal UI's **Include SGBs** checkbox set the same option. Both default to on when the current `consolidated`
table has `sgb` rows, so a refresh keeps them. Turn the option off to rebuild from legacy (pre-UDiFF) bhavcopies.
SGB Yahoo tickers follow the exchange symbol rules in the [schema reference](docs/schema.md); rebuilding does not
fetch Yahoo responses.

Every rebuild records its source files in the database: the BSE and NSE bhavcopy names with their trade dates and the
Zerodha instruments file, each with its SHA-256 hash, size, modification time, and usable row count, plus the build
time and Stocky version. The `provenance_builds` and `provenance_sources` tables keep every build; `stocky status`
shows the latest one. Only file names are stored, not local paths.
The `--include-sgb` flag is not recorded in provenance.

The `mf import`, `debt import`, `indices import`, and `brokers import` commands record their source files the same way
in the `provenance_imports` table: one row per table and source file with the file name, SHA-256 hash, size,
modification time, row count, import time, and Stocky version. Each import replaces its own records in the same
transaction as its rows, so a failed import keeps the previous records. A broker import replaces only that broker's
records. For the AMFI file of `mf import`, the row count is the number of schemes it gave a code.

Each import also warns on stderr, and in the `warnings` list of `--json` output where the command takes `--json`, about
a source file that differs from the recorded one and was modified before it, since importing it would replace the
table's rows with older ones.
The import still runs. `stocky refresh --dry-run` shows the same warnings for every step, so a stale download is caught
before anything is written.

Before it writes, a rebuild copies the current database into `data/output/backup/`. After a successful write it keeps
the newest 5 backups of that database and prints each older one it removes; `--keep N` keeps N instead. A dry run, a
failed rebuild, or `--no-backup` removes nothing, and files in that folder that are not this database's backups are
never touched. The backup this rebuild just took always stays. The menu and TUI rebuilds keep 5. The backup folder does
not follow `--db-path`, so a database outside `data/output` still backs up there, under names that add a hash of its
path, and its rebuilds remove no backups; neither database's pruning touches the other's backups. If removing an old
backup fails, the rebuild is still written and prints a warning that names the backups it could not remove.

Rebuild for a specific source date:

```bash
uv run stocky rebuild --date 2021-05-03
```

Use explicit source files:

```bash
uv run stocky rebuild \
  --bse-bhavcopy data/marketData/bhavCopies/BSE-EQ_ISINCODE_030521.CSV \
  --nse-bhavcopy data/marketData/bhavCopies/NSE-cm03MAY2021bhav.csv \
  --zerodha-instruments data/marketData/zerodha/instruments.csv
```

Import legacy Yahoo JSON files. Each response goes to the cache file and its fields to `yahoo_fields`:

```bash
uv run stocky yahoo import-cache
```

Fetch Yahoo responses. `--exchange NSE` fetches the `yq_ns` tickers and `--exchange BSE` fetches the `yq_bo`
tickers, so a run only asks Yahoo for tickers that exchange lists. Only answers that name a listed security are saved:
the raw response to the cache file beside the database (`stocky_yahoo_cache.db` beside `stocky.db`, or named after the
`--db-path` file) and its fields to the `yahoo_fields` table, in one transaction. An error, an empty answer, or an index
that Yahoo files under the same ticker (such as `ENERGY.BO`, the S&P BSE Energy index) is skipped, and any older saved
answer for that ticker is removed from both. `stocky yahoo import-cache` applies the same rule. A run without
`--missing-only` refreshes every saved answer. A run that finishes also removes the fields and cached responses of
tickers no longer in `consolidated`:

```bash
uv run stocky yahoo update --exchange BSE
```

Refresh some tickers instead of every one. `--symbols` takes tickers or exchange symbols listed for the
exchange, `--stale-days N` keeps tickers with no fields or ones fetched more than N days ago, and `--missing-only`
keeps tickers with no fields. Both read `yahoo_fields`, not the cache file, so a fresh clone without the cache fetches
only what the database lacks. The options combine, and `--limit` caps the selection after them:

```bash
uv run stocky yahoo update --exchange NSE --symbols RELIANCE,INFY.NS
uv run stocky yahoo update --exchange BSE --stale-days 90 --limit 500
```

Show database statistics, per-column coverage, Yahoo fetch dates, the source files of the latest rebuild, and the
source files of each imported table:

```bash
uv run stocky status
```

Validate the database and write the refresh summary. It lists the rebuild's and the imports' source files, every
table's row count, column coverage, Yahoo fetch dates, and the tickers without Yahoo fields, and exits with status 1
when a check fails, including when a mapping table is empty or has no import record. See the
[quarterly refresh checklist](docs/refresh-checklist.md) for the full refresh steps:

```bash
uv run stocky summary --output data/output/refresh-summary.md
```

Run the whole quarterly refresh in one command: the rebuild (keeping SGB rows when the current table has them),
`indices import`, `debt import`, `mf import`, `brokers import`, `yahoo update` for NSE and then BSE, and `summary`, in
that order, with each command's default input files. `--dry-run` shows every step's preview and writes nothing;
`--stale-days` applies to both Yahoo updates. The summary step writes `data/output/refresh-summary.md` (or
`--summary-output`), passed or failed. It stops at the first step that fails, names that step and the completed ones,
and exits with status 1:

```bash
uv run stocky refresh --date 2026-07-17 --stale-days 90 --dry-run
uv run stocky refresh --date 2026-07-17 --stale-days 90
```

Look up an instrument by symbol, ISIN, BSE scrip code, or name fragment. When the term is an identifier that an
earlier rebuild replaced or removed, such as an old symbol, `query` lists each change with the trade date of the
rebuild that made it and the value that replaced it. When nothing matches directly or in earlier builds, `query` shows
the closest names:

```bash
uv run stocky query RELIANCE
uv run stocky query "hdfc bank"
uv run stocky query 500325 --exact
```

Show every known identifier for one exact match:

```bash
uv run stocky lookup 500325
```

Load the Zerodha mutual fund file and AMFI scheme codes into the `mutual_funds` table. Download
`https://www.amfiindia.com/spages/NAVAll.txt` to `data/marketData/amfi/NAVAll.txt` first. Each run requires both files,
replaces that table, and leaves the others as they are. `--mf-instruments` and `--amfi` read different source files.
The output reports total rows, rows with an AMFI code, and ambiguous ISINs in Zerodha's list, listing up to 10:

```bash
uv run stocky mf import
uv run stocky mf import --amfi data/marketData/amfi/NAVAll.txt
```

Look up a mutual fund by ISIN, Zerodha identifier, AMFI code, scheme name, or AMC fragment. AMFI codes match exactly.
`--exact` matches the ISIN, Zerodha identifier, AMFI code, or full scheme name only:

```bash
uv run stocky mf query "parag parikh"
uv run stocky mf query INF179K01KG8 --exact
uv run stocky mf query 119091 --exact
```

Load the newest BSE debt archive by the date in its filename into the `bse_debt` table. Each run replaces that table
in one transaction and leaves the others as they are; `--file` reads a different archive and `--db-path` selects a database.
The 2021 `BSE-DE-*.csv` files are not used:

```bash
uv run stocky debt import
uv run stocky debt import --file data/marketData/bhavCopies/bseDebt/DEBTBHAVCOPY16102026.zip --db-path data/output/stocky.db
```

Look up BSE debt by ISIN, scrip code, symbol, or name fragment. `--exact` matches the ISIN, scrip code, or symbol only.
`--limit` sets the maximum number of results:

```bash
uv run stocky debt query "GOI" --limit 10
uv run stocky debt query INE0K0Y08060 --exact
```

Load market indices from `data/marketData/zerodha/instruments.csv` into the `indices` table. Each run replaces
that table in one transaction and leaves the others as they are. A failed import keeps the previous table.
`--file` reads a different instruments file and `--db-path` selects a database:

```bash
uv run stocky indices import
uv run stocky indices import --file data/marketData/zerodha/instruments.csv --db-path data/output/stocky.db
```

Look up an index by exact symbol, instrument token, or exchange token, or by symbol or name fragment.
`--exact` matches only the three identifiers. `--exchange` filters by exchange without regard to case;
`--limit` sets the maximum number of results:

```bash
uv run stocky indices query "NIFTY" --exchange nse --limit 10
uv run stocky indices query 256265 --exact
uv run stocky indices query "NIFTY BANK" --json
```

Download the broker files manually into the ignored folders:

| Download | Local path |
| --- | --- |
| https://growwapi-assets.groww.in/instruments/instrument.csv | `data/marketData/brokers/groww/instrument.csv` |
| https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz | `data/marketData/brokers/upstox/complete.json.gz` |
| https://v2api.aliceblueonline.com/restpy/static/contract_master/NSE.csv | `data/marketData/brokers/aliceblue/NSE.csv` |
| https://v2api.aliceblueonline.com/restpy/static/contract_master/BSE.csv | `data/marketData/brokers/aliceblue/BSE.csv` |

Import all three brokers, or repeat `--broker` to select brokers. File options override the default paths;
`--db-path` selects the database. The output lists rows, rows with an ISIN, and rows whose ISIN is in `consolidated`
for each imported broker and exchange:

```bash
uv run stocky brokers import
uv run stocky brokers import --broker groww --broker upstox
uv run stocky brokers import --broker aliceblue --aliceblue-nse data/marketData/brokers/aliceblue/NSE.csv --aliceblue-bse data/marketData/brokers/aliceblue/BSE.csv --db-path data/output/stocky.db
```

Query by exact ISIN, symbol, exchange token, or broker key, or by symbol/name fragment. `--exact` disables
fragment matching. Exact identifier matches come first, then name and exchange token. Broker and exchange
break ties. `--broker` selects one broker; `--exchange` ignores case; `--limit` caps displayed rows:

```bash
uv run stocky brokers query INE002A01018 --exact
uv run stocky brokers query "Reliance" --broker upstox --exchange nse --limit 10
uv run stocky brokers query 'NSE_EQ|INE002A01018' --exact --json
```

Add identifiers to every row of a CSV file, such as Yahoo tickers for a Zerodha holdings export. `--from` names the
identifier the file holds and `--to` the ones to add, as new columns at the end, from the `consolidated` columns listed
in the [schema reference](docs/schema.md). The file's column is the one named after `--from`, else `symbol`, in any
case; `--column` names another. Values match exactly, ignoring case and surrounding spaces. A value that matches no
instrument, or more than one, leaves its new cells empty, and stderr lists it. The file goes to stdout, or to
`--output`:

```bash
uv run stocky translate holdings.csv --from zd_ns --to yq_ns,isin
uv run stocky translate holdings.csv --from zd_ns --to yq_ns --column Instrument -o holdings-yahoo.csv
```

```text
Symbol,Qty,yq_ns,isin
RELIANCE,10,RELIANCE.NS,INE002A01018
INFY,5,INFY.NS,INE009A01021
```

Search and inspect equivalent identifiers in a standalone explorer:

```bash
uv run stocky explore
```

### JSON output

```bash
uv run stocky status --json
```

The `status`, `summary`, `refresh`, `query`, `lookup`, `explore`, `rebuild`, `screen`, `yahoo update`, `yahoo import-cache`, `yahoo fields`, `mf import`, `mf query`, `debt import`, `debt query`, `indices import`, `indices query`, and `brokers query` commands accept `--json` and print JSON on stdout. With `--json`, `yahoo update` also writes its progress and error events to stderr as JSON lines, one per line. Every command prints its errors on stderr, with or without `--json`, so stdout carries only results.

### Exporting the consolidated table

Export every row and column to CSV:

```bash
uv run stocky export -o data/output/consolidated.csv
```

Export an NSE universe with Zerodha and Yahoo tickers to JSON, keeping only rows where both are populated:

```bash
uv run stocky export -o data/output/universe.json \
  --columns isin,zd_ns,yq_ns \
  --require zd_ns,yq_ns
```

Export every row and column to Parquet:

```bash
uv run stocky export -o data/output/consolidated.parquet
```

Parquet needs the optional extra; install it with `uv sync --extra parquet` or `pip install -e ".[parquet]"` from the repository root.

Stream CSV to stdout so it can be piped into another command:

```bash
uv run stocky export --format csv
```

### Ticker lists

`--tickers COLUMN` writes one ticker per line from `nse_symbol`, `bse_symbol`, `bse_sc_code`, `zd_ns`, `zd_bo`, `yq_ns`, or `yq_bo`, skipping rows where that column is empty and dropping repeats. `--suffix` appends text to every ticker, and `--require` still filters rows. Most backtesting setups can read the result directly: pandas, vectorbt, backtrader, and zipline-reloaded loaders take a plain list of tickers. Stocky has no price data, so building data feeds or bundles is left to those tools.

Yahoo tickers for NSE-listed instruments, ready for `yfinance` or vectorbt's `YFData`:

```bash
uv run stocky export --tickers yq_ns -o data/output/yahoo_nse.txt
```

### Yahoo fields and screening

These commands read the `yahoo_fields` table in `stocky.db`, not the cache file, so they work in a fresh clone. They never call Yahoo Finance and never write to the database.

Each exchange's data comes only from the fields stored under that exchange's ticker column: `yq_ns` for NSE and `yq_bo` for BSE. A bare symbol is never used to match, because the same symbol can name different companies on NSE and BSE.

`yahoo fields` shows one instrument's fields, with one table per exchange that lists it. It takes the same exact identifiers as `lookup`:

```bash
uv run stocky yahoo fields RELIANCE
uv run stocky yahoo fields INE002A01018 --json
```

The fields are:

- name and quote type;
- currency, market cap, and sector and industry;
- price, previous close, volume, quote time, and 52-week high and low;
- trailing P/E, trailing EPS, book value, price to book, dividend yield, beta, shares outstanding, and enterprise value;
- the first and last expected earnings date.

Some responses do not have every module, so a field can be empty. More than 40% of the saved responses have no sector, industry, or key statistics.

`yahoo enriched` writes the enriched consolidated view as CSV, JSON, or Parquet. The view has one row for each instrument on each exchange where it has a Yahoo ticker. It shows the ticker and its identifiers, then `yahoo_status`, `fetched_at`, and the fields above. `yahoo_status` is one of two values:

- `ok`: the database holds fields for the ticker;
- `missing`: it does not. The ticker was never fetched, or Yahoo had no listed security for it.

```bash
uv run stocky yahoo enriched -o data/output/enriched.parquet
uv run stocky yahoo enriched --exchange NSE --format csv
```

`screen` filters the listings that have Yahoo fields. It shows the largest market cap first.

- `--market-cap-gt` and `--market-cap-lt` are in crore. Both bounds are exclusive.
- `--sector` and `--industry` match any part of the value, in any case.
- `--exchange` limits the result to NSE or BSE.

```bash
uv run stocky screen --market-cap-gt 10000 --exchange NSE
uv run stocky screen --sector technology --market-cap-lt 500 --limit 50 --json
```

The values are what Yahoo returned when the response was fetched. Check the quote date: many responses hold quotes from years before `fetched_at`. A few hold impossible placeholder values that sort to the top of a market cap screen. The saved modules have no price history, so Stocky has no OHLCV export.

### Pinnable snapshots

`stocky snapshot` writes every consolidated row to `data/output/snapshots/consolidated-<version>/` as CSV and Parquet, along with a `manifest.json` that records the version, row count, columns, Stocky version, and each file's size and SHA-256. The version defaults to today's UTC date. An existing snapshot is never overwritten, so a downstream project can pin a version and check its files against the manifest. Parquet needs the `parquet` extra; without it, pass `--formats csv`.

```bash
uv run stocky snapshot --version 2026-q3
uv run stocky snapshot --version 2026-q3-csv --formats csv
```

## License

[Read the license](LICENSE.md).
