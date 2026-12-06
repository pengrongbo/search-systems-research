# ClickHouse 25.3.8 Search Benchmark Design

## Corpus and baselines

The runner pins the upstream ClickHouse build to `25.3.8.23` and checks `SELECT version()` before loading data. Each isolated Docker run reads the first N rows from the [shared synthetic corpus](../postgresql-search/data/documents-1000000.csv.gz), which is compressed CSV sorted by ID. It records the corpus SHA-256, image digest, schema, and sampling settings. The [PostgreSQL design](../postgresql-search/DESIGN.md) describes the source rows and their deterministic term frequencies.

The table uses MergeTree with `ORDER BY id`. The baseline has no secondary skipping index. MergeTree still has its usual sparse primary index on ID. Since the test predicates target other columns, their EXPLAIN plans should show an unrestricted primary-key condition. Every candidate is added and materialized individually on the same table, then dropped before the next group. Physical order and row count stay fixed. The main run uses a fixed 8,192 rows per granule with adaptive byte sizing disabled. A one-million-row sensitivity run reduces that to 1,024 to test whether selective terms can skip more blocks.

## Queries and validation

| Query family | Predicates | Secondary candidates |
|---|---|---|
| Exact SKU | `sku = 'SKU-42'` and a missing SKU | `bloom_filter(0.01)` |
| Field prefix | `title LIKE 'postgresrare%'`, plus more common prefixes | `ngrambf_v1(3, 8192, 3, 0)` |
| Token prefix | `arrayExists(word -> startsWith(word, 'needle'), splitByNonAlpha(title))`, with a necessary substring prefilter | Same n-gram Bloom filter |
| Substring | `LIKE '%needleone%'`, plus a common and a two-character substring | Same n-gram Bloom filter |
| Whole token and token AND | `hasToken` and two `hasToken` predicates | `tokenbf_v1(8192, 3, 0)` and experimental `full_text(0)` |
| Adjacent tokens | `hasSubstr` on the token array, preceded by necessary token predicates | Same token and full-text indexes |
| Time range | A one-minute interval and roughly half the corpus | `minmax` |

The runner computes expected counts from the generator's rules. It also compares the returned ID count, sum of ID hashes, and XOR of ID hashes against the no-secondary-index result. A count or digest mismatch stops the experiment. `EXPLAIN indexes=1` records how many granules survive each access path. Case-sensitive `LIKE` is appropriate for the lowercase synthetic search terms. The phrase workload checks exact adjacent tokens. It does not benchmark stemming, synonyms, fuzzy matching, or relevance ranking. Compare match semantics before comparing costs with the PostgreSQL `tsvector` benchmark.

## Timing and costs

The default is three rounds, with a seeded shuffled index and query order, three warmups, and 20 timed queries per round. Use one client, `max_threads=2`, and a container with two CPUs and 4 GiB of memory. Query cache and query-condition cache are disabled. Queries execute `SELECT id … FORMAT Null` so output serialization does not dominate. Latency is the difference between the microsecond timestamps in each `QueryFinish` log row. The raw rows also record `read_rows` and `read_bytes`.

Index creation measures client wall time for `ALTER TABLE … ADD INDEX` followed by synchronous `MATERIALIZE INDEX` on an already loaded table. The measurement includes container/client overhead and waiting for the mutation. The size metric is the sum of the materialized index file lengths in the active part, including marks and the separate experimental full-text dictionary and postings files. These measurements exclude corpus load and do not estimate index maintenance during ingestion.

Version 25.3.8.23 accepts `full_text(0)` with `allow_experimental_full_text_index = 1`. The pinned binary rejects `TYPE text` and `TYPE text(0)` with `Unknown Index type 'text'`. The historical `inverted` name failed at query time in the pinned binary. [ClickHouse 25.3.8.23 release](https://github.com/ClickHouse/ClickHouse/releases/tag/v25.3.8.23-lts)

The one-million-row `--extra-full-text` run adds `full_text(0)` on `sku` and compares `full_text(0)` and `full_text(3)` on `title` against their respective Bloom indexes. Predicates and controls are unchanged. Direct attempts to build either full-text variant on `created_at DateTime('UTC')` were rejected by 25.3.8.23. The date-range comparison uses `minmax` and no secondary index.
