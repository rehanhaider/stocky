# Stocky refresh summary

Generated 2026-12-06 18:09:05 UTC by Stocky 4.0.0 from `data/output/stocky.db`.

Database schema: 3.

**Validation: passed**

| Check | Result | Detail |
| --- | --- | --- |
| Consolidated table layout | pass | Schema 3. |
| Consolidated rows | pass | 4922 rows. |
| ISINs present and unique | pass | 0 empty, 0 duplicated. |
| Yahoo tickers follow exchange symbols | pass | Every ticker is its exchange symbol plus the suffix. |
| Source provenance | pass | Build 5 recorded 4922 rows; the table has 4922. |
| Bhavcopy trade dates agree | pass | BSE bhavcopy 2026-12-04, NSE bhavcopy 2026-12-04. |
| mutual_funds import | pass | 7600 rows from `NAVAll.txt` (modified 2026-12-06), `mf_instruments.csv` (modified 2026-12-06). |
| bse_debt import | pass | 849 rows from `DEBTBHAVCOPY04122026.zip` (modified 2026-12-06). |
| indices import | pass | 254 rows from `instruments.csv` (modified 2026-12-06). |
| broker_symbols import | pass | 52270 rows from `BSE.csv` (modified 2026-12-06), `NSE.csv` (modified 2026-12-06), `instrument.csv` (modified 2026-12-06), `complete.json.gz` (modified 2026-12-06). |

## Source files

Build 5 ran at 2026-12-06 18:08:06 UTC with Stocky 4.0.0 and wrote 4922 rows.

| Source | File | Trade date | Usable rows | Size (bytes) | Modified | SHA-256 |
| --- | --- | --- | ---: | ---: | --- | --- |
| BSE bhavcopy | `BhavCopy_BSE_CM_0_0_0_20261204_F_0000.CSV` | 2026-12-04 | 4600 | 858448 | 2026-12-06 18:07:24 UTC | `6e17b6478d9e3eaf28fa17b77691aac6bff3152757471d51c2423c6321cacf19` |
| NSE bhavcopy | `BhavCopy_NSE_CM_0_0_0_20261204_F_0000.csv.zip` | 2026-12-04 | 3033 | 208248 | 2026-12-06 18:07:24 UTC | `cb12f47b2b9924e993f110fdf6434f67419f4dd9f7d62b0d4ea13a6cf9ec73d5` |
| Zerodha instruments | `instruments.csv` | - | 23466 | 10349901 | 2026-12-06 18:06:51 UTC | `73f372daa8bee68b21a3519e735b20086b67811c0d8fa18efd70db979ed765e9` |

## Imported tables

| Table | Source | File | Rows | Size (bytes) | Modified | Imported | SHA-256 |
| --- | --- | --- | ---: | ---: | --- | --- | --- |
| `broker_symbols` | Alice Blue BSE | `BSE.csv` | 6397 | 494181 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:13 UTC by Stocky 4.0.0 | `2265e3ecf784d5287a8867fdf67336123bd8654b623ce0b639c84482250b4f9a` |
| `broker_symbols` | Alice Blue NSE | `NSE.csv` | 10032 | 823324 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:13 UTC by Stocky 4.0.0 | `55975fb336dab8f891f422fe7abe8305b4a1e88f1802469027bd2e552ba67d65` |
| `broker_symbols` | Groww instruments | `instrument.csv` | 12805 | 21922609 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:08 UTC by Stocky 4.0.0 | `cb52e2935c4dc8d0f652f0ac903f1ea3bcc3df5e6a8484c8cdd5b093786fd8ef` |
| `broker_symbols` | Upstox instruments | `complete.json.gz` | 23036 | 3834666 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:12 UTC by Stocky 4.0.0 | `45c156f27f3b2b39e4b67ab58844190f4a20150a38b77ff90505fd0e6aefe4af` |
| `bse_debt` | BSE debt bhavcopy | `DEBTBHAVCOPY04122026.zip` | 849 | 27792 | 2026-12-06 18:07:24 UTC | 2026-12-06 18:08:07 UTC by Stocky 4.0.0 | `f3826b3793b767083f4a49258a83f8a81c551d7e7c54a0fd83e9cf78ed0ab544` |
| `indices` | Zerodha instruments | `instruments.csv` | 254 | 10349901 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:07 UTC by Stocky 4.0.0 | `73f372daa8bee68b21a3519e735b20086b67811c0d8fa18efd70db979ed765e9` |
| `mutual_funds` | AMFI NAV | `NAVAll.txt` | 7401 | 1534905 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:07 UTC by Stocky 4.0.0 | `72df678d68e0cca3036e2ccd9c58218e0d99b1875b232709d045e5f8bb261e89` |
| `mutual_funds` | Zerodha MF instruments | `mf_instruments.csv` | 7600 | 1177751 | 2026-12-06 18:06:51 UTC | 2026-12-06 18:08:07 UTC by Stocky 4.0.0 | `5e99ebd37876a1748b82e16369360dc885e87e0c82d31fd6165d786ed3551662` |

## Database tables

| Table | Rows |
| --- | ---: |
| `broker_symbols` | 52270 |
| `bse_debt` | 849 |
| `consolidated` | 4922 |
| `consolidated_changes` | 4433 |
| `indices` | 254 |
| `mutual_funds` | 7600 |
| `provenance_builds` | 5 |
| `provenance_imports` | 8 |
| `provenance_sources` | 15 |
| `yahoo_fields` | 7560 |

## Consolidated coverage

| Column | Populated | Missing | Coverage |
| --- | ---: | ---: | ---: |
| `isin` | 4922 | 0 | 100.0% |
| `nse_symbol` | 3033 | 1889 | 61.6% |
| `bse_symbol` | 4600 | 322 | 93.5% |
| `bse_sc_code` | 4600 | 322 | 93.5% |
| `bse_sc_name` | 4600 | 322 | 93.5% |
| `zd_ns` | 3032 | 1890 | 61.6% |
| `zd_bo` | 4598 | 324 | 93.4% |
| `yq_ns` | 3033 | 1889 | 61.6% |
| `yq_bo` | 4600 | 322 | 93.5% |

## Yahoo fields

Newest fetch 2026-12-06 18:09:05 UTC; oldest fetch 2026-05-31 03:58:52 UTC.

## Tickers without a Yahoo response

These tickers were never fetched, or Yahoo returned no listed security for them, so the update skipped them.

| Exchange | Column | Listed | Without response |
| --- | --- | ---: | ---: |
| NSE | `yq_ns` | 3033 | 39 |
| BSE | `yq_bo` | 4600 | 34 |

NSE (first 20 of 39): `NV20.NS`, `SGBAPR28I.NS`, `SGBAUG27.NS`, `SGBAUG28V.NS`, `SGBAUG29V.NS`, `SGBAUG30.NS`, `SGBD29VIII.NS`, `SGBDC27VII.NS`, `SGBDE30III.NS`, `SGBDE31III.NS`, `SGBDEC26.NS`, `SGBFEB27.NS`, `SGBFEB29XI.NS`, `SGBFEB32IV.NS`, `SGBJAN27.NS`, `SGBJAN29IX.NS`, `SGBJAN29X.NS`, `SGBJAN30IX.NS`, `SGBJU29III.NS`, `SGBJUL28IV.NS`

BSE (first 20 of 34): `CORE4.BO`, `SGBAPR28I.BO`, `SGBAUG27.BO`, `SGBAUG28V.BO`, `SGBAUG29V.BO`, `SGBAUG30.BO`, `SGBD29VIII.BO`, `SGBDE30III.BO`, `SGBDE31III.BO`, `SGBFEB27.BO`, `SGBFEB29XI.BO`, `SGBFEB32IV.BO`, `SGBJAN27.BO`, `SGBJAN29IX.BO`, `SGBJAN29X.BO`, `SGBJAN30IX.BO`, `SGBJUL28IV.BO`, `SGBJUL29IV.BO`, `SGBJUN28.BO`, `SGBJUN29II.BO`
