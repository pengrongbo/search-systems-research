# ClickHouse 25.3.8 Search Benchmark

English · [简体中文](../cn/clickhouse-25.3.8.md)

See the [26.11.11.13 benchmark](clickhouse-search.md) for the native `text` index.

This benchmark pins the upstream Docker image to **ClickHouse 25.3.8.23**. It uses the same [synthetic English technical-document corpus](../../postgresql-search/data/documents-1000000.csv.gz) as PostgreSQL, at 10,000, 200,000, 500,000, 800,000, and 1,000,000 rows. The smaller runs use the first N records. For example, ID 10,000 has title `postgresrare needleone 10000` and its body ends with `amethyst query planner`. See the [design](../../clickhouse-search/DESIGN.md) for expected matches, validation, and timing methods.

## Reproduce the experiments

Run from the repository root. On macOS with Rancher Desktop, select the Moby engine.

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop

for rows in 10000 200000 500000 800000 1000000; do
  python3 clickhouse-search/bench.py --version 25.3.8.23 --rows "$rows" \
    --output "search-results/clickhouse-25.3.8/$rows" || break
done

python3 clickhouse-search/bench.py --version 25.3.8.23 --rows 1000000 --granularity 1024 \
  --output search-results/clickhouse-25.3.8/1000000-g1024
```

The [schema](../../clickhouse-search/schema.sql) uses MergeTree ordered by `id`. The baseline has zero **secondary skipping indexes** and retains the usual MergeTree sparse primary index. The default test fixes granules at 8,192 rows, and the sensitivity test uses 1,024 rows. Each index is materialized on the same table individually. Each query has 60 retained samples across three rounds. Latency is measured in the server's query log with one client and result output suppressed.

To collect only build times and physical index file sizes, add `--build-only` to the same command.

To reproduce the one-million-row comparison with the additional SKU and title full-text indexes, run:

```sh
python3 clickhouse-search/bench.py --version 25.3.8.23 --rows 1000000 --extra-full-text \
  --output search-results/clickhouse-25.3.8/1000000-extra-full-text
```

## Why These Baselines

The no-secondary-index group measures the same SQL on the same MergeTree data layout. The Bloom comparator depends on the predicate: use ordinary `bloom_filter` for SKU equality, `ngrambf_v1` for title patterns, and `tokenbf_v1` for body tokens. For body term and phrase queries, this gives three groups: no secondary index, token Bloom filter, and experimental `full_text`. Read rows and surviving granules show whether a candidate actually avoided work.

## Version note on the `text` index

Newer ClickHouse releases provide `TYPE text(tokenizer = 'splitByNonAlpha')`. The pinned **25.3.8.23** binary reports `Unknown Index type 'text'` for both `TYPE text` and `TYPE text(0)`. It accepts experimental `TYPE full_text(0)` with `allow_experimental_full_text_index = 1`, and the probe confirmed that a `hasToken` query used it. The benchmark results are for that implementation. The newer text index was introduced experimentally in 25.9, reached beta in 25.12, and became production-ready in 26.2. [ClickHouse 25.12 release notes](https://clickhouse.com/blog/clickhouse-release-25-12) · [ClickHouse 26.2 release notes](https://clickhouse.com/blog/clickhouse-release-26-02)

### Full-text capabilities of the `text` index

**Yes. The newer ClickHouse `text` index is an inverted index for lexical full-text search.** It maps tokens to rows. Use `hasToken` for one term, `hasAllTokens` for all specified terms, and `hasAnyTokens` for any specified term. [ClickHouse full-text search GA announcement](https://clickhouse.com/blog/full-text-search-ga-release)

This example uses the **26.2 `text` syntax**. The query requires both `query` and `planner` and is expected to return IDs 1 and 2. The terms in ID 2 are separated, which still satisfies `hasAllTokens`.

```sql
CREATE TABLE text_search_example (
    id UInt64,
    body String,
    INDEX body_text body TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1
)
ENGINE = MergeTree
ORDER BY id;

INSERT INTO text_search_example VALUES
    (1, 'query planner'),
    (2, 'query storage memory planner'),
    (3, 'query execution');

SELECT id FROM text_search_example
WHERE hasAllTokens(body, ['query', 'planner'])
ORDER BY id;
```

- **Adjacent phrases.** In 26.2, a multi-token filter can narrow the candidates before a separate check for token order and adjacency. Version 26.4 added `hasPhrase`, and 26.7 introduced optional experimental token positions in the index. [26.2 full-text search announcement](https://clickhouse.com/blog/full-text-search-ga-release) · [26.4 release presentation](https://presentations.clickhouse.com/2026-release-26.4/) · [26.7 release notes](https://clickhouse.com/blog/clickhouse-release-26-07)
- **Stemming.** The tokenizer above splits on non-alphanumeric characters. Starting in 26.6, a configurable token postprocessor can apply stemming. [ClickHouse feature timeline](https://clickhouse.com/clickhouse/feature-journey)
- **Relevance ranking.** In 26.2, the `text` index filters matching rows. BM25 or another relevance score requires separate scoring logic. [ClickHouse full-text search GA announcement](https://clickhouse.com/blog/full-text-search-ga-release)

The query examples and measured results below use **`full_text(0)` on 25.3.8.23**.

## Search and index examples

Apply one candidate at a time to loaded data. `ADD INDEX` declares the index and `MATERIALIZE INDEX` builds it for existing parts. Use `EXPLAIN indexes = 1` before the same `SELECT` to see how many granules are kept.

### SKU equality

A missing SKU is useful alongside the one-row match because the Bloom filter can reject entire granules.

```sql
ALTER TABLE documents ADD INDEX sku_idx sku TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX sku_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents WHERE sku = 'SKU-42';
```

### Title prefix and substring

The first query checks the start of the field. The second finds a fragment anywhere. The third checks the start of **any token**. Its substring clause gives the n-gram index a necessary prefilter; the token predicate determines the final match.

```sql
ALTER TABLE documents ADD INDEX title_idx title TYPE ngrambf_v1(3, 8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX title_idx SETTINGS mutations_sync = 2;

SELECT id FROM documents WHERE title LIKE 'postgresrare%';
SELECT id FROM documents WHERE title LIKE '%needleone%';
SELECT id FROM documents
WHERE title LIKE '%needle%'
  AND arrayExists(word -> startsWith(word, 'needle'), splitByNonAlpha(title));
```

### Body tokens and phrases

Compare the token Bloom filter with the experimental full-text skipping index in this exact build. Use only one of these `ADD INDEX` statements per run. The second query verifies adjacency explicitly with the token array. These examples use lexical tokens and do not apply PostgreSQL's stemming or relevance ranking.

```sql
SET allow_experimental_full_text_index = 1;
ALTER TABLE documents ADD INDEX body_idx body TYPE full_text(0) GRANULARITY 1;
-- Alternative: ALTER TABLE documents ADD INDEX body_idx body TYPE tokenbf_v1(8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX body_idx SETTINGS mutations_sync = 2;

SELECT id FROM documents WHERE hasToken(body, 'amethyst');
SELECT id FROM documents
WHERE hasToken(body, 'query')
  AND hasToken(body, 'planner')
  AND hasSubstr(splitByNonAlpha(body), ['query', 'planner']);
```

### Additional full-text candidates for SKU and title

With the experimental flag enabled, materialize each candidate separately and rerun the exact SKU or title SQL above.

```sql
SET allow_experimental_full_text_index = 1;
ALTER TABLE documents ADD INDEX sku_ft sku TYPE full_text(0) GRANULARITY 1;
-- Title token alternative: ALTER TABLE documents ADD INDEX title_ft title TYPE full_text(0) GRANULARITY 1;
-- Title trigram alternative: ALTER TABLE documents ADD INDEX title_ft3 title TYPE full_text(3) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX sku_ft SETTINGS mutations_sync = 2;
```

For a title candidate, materialize the name from its corresponding declaration.

### Time range

The corpus timestamps increase with ID, so per-granule minimum and maximum timestamps can exclude ranges outside the query window.

```sql
ALTER TABLE documents ADD INDEX time_idx created_at TYPE minmax GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX time_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents
WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC')
  AND created_at < toDateTime('2020-01-01 00:01:00', 'UTC');
```

## Measured Results

Expanded rerun on one million rows at 8,192 rows per granule. Each cell shows **p50 / p95 in ms** for the same SQL. Each comparison includes 60 samples. The full-text columns refer to the experimental implementation in 25.3.8.23. Each index is built on the query column for that row.

| Query | Matches | No secondary index | Bloom index (p50 / p95) | `full_text(0)` | `full_text(3)` | `minmax` |
|---|---:|---:|---|---:|---:|---:|
| SKU `SKU-42` | 1 | 5.32 / 7.44 | `bloom_filter` 0.87 / 0.96 | 0.62 / 0.71 | — | — |
| Missing SKU `absent` | 0 | 5.75 / 7.84 | `bloom_filter` 0.66 / 0.73 | 0.36 / 0.46 | — | — |
| Field prefix `postgresrare%` | 100 | 10.02 / 12.34 | `ngrambf_v1` 8.32 / 10.25 | 9.68 / 10.71 | 7.65 / 10.43 | — |
| Token prefix `needle` | 210,100 | 16.98 / 19.10 | `ngrambf_v1` 16.65 / 18.66 | 16.73 / 19.20 | 16.91 / 21.75 | — |
| Substring `%needleone%` | 100 | 9.17 / 10.99 | `ngrambf_v1` 8.22 / 9.94 | 9.61 / 11.05 | 8.06 / 14.00 | — |
| Short substring `%pg%` | 1,009 | 15.07 / 18.15 | `ngrambf_v1` 14.89 / 16.92 | 15.40 / 16.81 | 14.54 / 19.02 | — |
| Rare token `amethyst` | 100 | 31.52 / 33.99 | `tokenbf_v1` 26.12 / 29.91 | 25.79 / 28.87 | — | — |
| Common token `quartz` | 200,000 | 35.12 / 38.92 | `tokenbf_v1` 35.22 / 39.12 | 35.39 / 37.47 | — | — |
| Adjacent phrase `query planner` | 210,100 | 172.13 / 197.20 | `tokenbf_v1` 171.63 / 197.50 | 169.55 / 180.61 | — | — |
| One-minute range | 59 | 1.40 / 1.66 | — | Unsupported | Unsupported | 0.66 / 0.79 |


A dash means that combination was not part of this comparison. Both experimental full-text variants rejected a direct index on `created_at DateTime('UTC')` at creation. The Bloom equality comparator is also outside the time-range workload. [Captured DateTime errors](../../clickhouse-search/data/expanded-full-text-runs.zip)

#At a 1,024-row granule, each indexed result below read 101,952 rows for 100 matches. This is the existing 25.3.8.23 run with rows ordered by ID. The clustered follow-up was measured on 26.11.11.13. [Legacy measurements](../../clickhouse-search/data/query-comparison.csv) · [Clustered follow-up](clickhouse-search.md)

| Query and candidate | Zero secondary indexes p50 / p95 (ms) | Candidate p50 / p95 (ms) |
|---|---:|---:|
| `postgresrare%` · `ngrambf_v1` | 9.45 / 11.62 | 7.10 / 7.45 |
| `%needleone%` · `ngrambf_v1` | 9.62 / 11.93 | 7.09 / 8.48 |
| `amethyst` · `tokenbf_v1` | 33.30 / 41.95 | 11.26 / 12.08 |
| `amethyst` · `full_text` | 33.30 / 41.95 | 10.57 / 11.54 |

## Index Build Costs

Each row shows the median of three builds on the same million-row table. Time includes `ADD INDEX`, synchronous `MATERIALIZE INDEX`, client overhead, and mutation wait. Size sums the physical index file lengths, including full-text dictionaries and postings. The zero-secondary-index baseline has zero secondary-index build time and bytes.

| Column and index | Build (ms) | Index files (bytes) |
|---|---:|---:|
| `sku TYPE bloom_filter(0.01)` | 80.09 | 1,255,798 |
| `sku TYPE full_text(0)` | 458.69 | 3,985,799 |
| `title TYPE ngrambf_v1(3, 8192, 3, 0)` | 195.66 | 125,067 |
| `title TYPE full_text(0)` | 457.84 | 4,031,367 |
| `title TYPE full_text(3)` | 586.09 | 3,689,835 |
| `body TYPE tokenbf_v1(8192, 3, 0)` | 465.32 | 23,410 |
| `body TYPE full_text(0)` | 802.28 | 36,246 |
| `created_at TYPE minmax` | 49.23 | 1,227 |


### When to Add an Index

| Workload | Recommendation from this corpus |
|---|---|
| Exact SKU lookups | Start with `bloom_filter` when build time and space matter. For `SKU-42` it read 25,152 rows versus 8,192 with `full_text(0)`. The latter improved p50 from 0.87 to 0.62 ms and cost 459 ms to build versus 80 ms, with about 3.2 times the storage. Test the trade-off for a read-heavy workload with a tight lookup latency target. |
| Selective title prefix or substring | Compare `ngrambf_v1` for lower index storage. For the rare prefix and substring, it and `full_text(3)` both read 811,584 rows. The n-gram full-text index had a slightly lower p50, but the rare substring p95 rose from 9.94 to 14.00 ms and index files grew from 125,067 to 3,689,835 bytes. The title `full_text(0)` group read the entire table. |
| Short substrings or broad token prefixes | Keep the sequential-read baseline in the comparison. For `%pg%` and the `needle` token prefix every tested title index read all one million rows. |
| Selective body terms and adjacent phrases | Start with `tokenbf_v1` for selective token filtering. In the rare `amethyst` case, both body indexes read 811,584 rows and p50 was about 26 ms. The token Bloom filter was smaller and faster to build. Both read 101,952 rows at a 1,024-row granule in the earlier sensitivity run. For the common token and phrase, both read the full table. Evaluate match distribution as well as match count. |
| Time windows on timestamp-correlated data | Use `minmax` when the time column follows the physical order, as it does here. It read 8,192 rows for the one-minute window and took about 49 ms to build. |

[Expanded p50, p95, and read counts](../../clickhouse-search/data/expanded-full-text-comparison.csv) · [Expanded build costs](../../clickhouse-search/data/expanded-full-text-build-costs.csv) · [Expanded raw samples, plans, and DateTime probe](../../clickhouse-search/data/expanded-full-text-runs.zip)

[Earlier five-size and granularity comparison](../../clickhouse-search/data/query-comparison.csv) · [Earlier build costs](../../clickhouse-search/data/build-costs.csv) · [Earlier raw runs](../../clickhouse-search/data/benchmark-runs.zip). The five main sizes matched the PostgreSQL result counts for 14 overlapping query inputs per size. Timing and text normalization differ between the engines.
