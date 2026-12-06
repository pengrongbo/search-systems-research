# PostgreSQL 18.6 Search Index Benchmark

English · [简体中文](../cn/postgresql-search.md)

See the [experiment design](../../postgresql-search/DESIGN.md) for sample rows, query SQL, and index examples.

Requires Docker Engine and Python 3. On macOS, Rancher Desktop can run the benchmark with **Moby (dockerd)** and Kubernetes disabled. Run the commands from the repository root.

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop
docker info

# Smoke test the protocol and outputs. Use these latency samples for validation only.
python3 postgresql-search/bench.py --rows 10000 --rounds 2 --repeats 2 --warmups 1 \
  --writes --output search-results/protocol-4/smoke

# Five benchmark sizes. By default, run 3 rounds with 3 warmups and 20 samples per query per round.
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --rows "$rows" \
    --output "search-results/protocol-4/$rows" || break
done
```

Run only full-text term, phrase, and ranking queries, including their index build costs.

```sh
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --fts-only --rows "$rows" \
    --output "search-results/fts-build/$rows" || break
done
```

Measure all candidate index build costs with three independent builds per index.

```sh
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --build-only --rows "$rows" \
    --output "search-results/all-build-costs/$rows" || break
done
```

## Data, Baselines, and Environment

- The runner uses the official `postgres:18.6` image and checks the server version. Each size runs in a separate temporary container with no published ports and fixed limits of 2 CPUs, 4 GiB of memory, and 512 MiB of shared memory. PostgreSQL buffer and cache estimates are fixed. JIT and autovacuum are disabled, and the read phase uses a manual `VACUUM ANALYZE`. Check the image digest, architecture, and configuration when comparing machines.
- Two tables contain the same IDs, SKUs, titles, bodies, timestamps, and stored English search vectors. One loads rows in timestamp order and the other in shuffled order. The runner verifies the zero-index baseline using the system catalog. Each candidate group builds one index and records the plan selected by the optimizer.
- Queries cover exact SKU, B-tree prefix matching, trigram substring and similarity top 10, full-text terms and phrases, relevance top 20, time ranges, and latest 20. Common terms occur in roughly 20% of the synthetic documents. The `%pg%` case tests a short substring with no extractable trigrams. Term frequencies are periodic and text is repetitive, so the absolute latencies describe this dataset.

## Index Selection with Identical SQL

The figures below are server-side p50 in **ms** for **one million rows loaded in timestamp order** on PostgreSQL 18.6. Build one candidate at a time and keep the query and inputs fixed. The sample table comes from [setup.sql](../../postgresql-search/setup.sql). To reproduce a comparison, run the query with zero indexes, build one candidate, and rerun it. Prefix the `SELECT` with `EXPLAIN (ANALYZE, BUFFERS)` to inspect the plan. The setup script enables `pg_trgm` for title trigram indexes.

### Performance and Index Recommendations

Use the table to compare candidates, then find the corresponding DDL and query SQL below. All latency figures are p50 in ms for the same query across each row.

| Scenario and test input | Zero indexes | Ordinary B-tree | Other candidates | Recommendation |
|---|---:|---:|---|---|
| Exact SKU `SKU-42` | 57.070 | 0.007 | Hash 0.003 | Start with B-tree for equality plus uniqueness or ranges. Compare Hash for equality-only workloads. |
| Anchored prefix `LIKE 'postgresrare%'` | 61.855 | 0.034 | B-tree `text_pattern_ops` 0.038; GIN trigram 2.970 | Ordinary B-tree works here under `C` collation. Evaluate `text_pattern_ops` for deterministic non-`C` collations. |
| Substring `ILIKE '%needleone%'` | 107.539 | 117.020 | GIN trigram 1.489; GiST trigram 6.340 | Evaluate trigram GIN when the pattern yields trigrams. `'%pg%'` cannot use them to narrow candidates. |
| Ten closest titles to `postgress` | 627.190 | 632.477 | GiST trigram 89.364 | Use trigram GiST for top-K distance ordering. |
| Rare full-text term `amethyst` | 64.196 | 64.880 | GIN 0.038; GiST 2.426 | Use `tsvector` with GIN. |
| Rare full-text phrase `"amethyst query planner"` | 68.698 | 68.704 | GIN 1.196; GiST 3.317 | Start with `tsvector` and GIN, and measure positional rechecks. |
| Common full-text phrase `"query planner"` | 116.168 | 115.327 | GIN 193.154; GiST 119.166 | In this synthetic case GIN stayed slower at both 4 and 64 MiB `work_mem`. Keep a sequential-scan baseline. |
| Top 20 by relevance for `quartz` | 94.221 | 94.252 | GIN 154.631; GiST 96.855 | Benchmark the full ranked query, including scoring roughly 200,000 candidates. |
| First UTC minute, 59 rows | 68.436 | 0.009 | BRIN 0.162 | Start with B-tree for narrow ranges. Evaluate smaller BRIN indexes on large tables loaded in timestamp order. |
| Latest 20 rows | 90.585 | 0.006 | — | Use a backward scan on the timestamp B-tree. |

For phrase queries, measure the share of rows returned by the bitmap index, heap pages visited, positional rechecks, and the cost of fetching text-search vectors. In the synthetic run, GIN returned about 41% of rows as candidates for a phrase that ultimately matched about 21%. Document length and vector storage can affect these costs. The two corpus runs do not isolate document length or TOAST overhead. On the synthetic corpus, `query planner` matched about 21% and took 193.15 ms with GIN versus 116.17 ms with zero indexes. On English Wikipedia, `united states` also matched about 21% and took 24.09 ms with GIN versus 51.77 ms with zero indexes. For frequent phrase searches on long English documents, start with GIN and keep a sequential-scan baseline. Median insertion time per 1,000 articles was 430 ms with zero indexes, 455 ms with GiST, and 681 ms with GIN. Compare GiST when build time and index size matter, and check its query plan and recheck cost. Benchmark the full ranked query separately when relevance top K matters. [Real-corpus read and write results](wikipedia-follow-up.md)

### Exact SKU Lookup with B-tree or Hash

`SKU-42` returns only ID 42. B-tree also suits workloads that need uniqueness, range queries, or ordering. Hash is a candidate for equality-only workloads.

```sql
CREATE INDEX demo_sku ON bench_ordered USING btree (sku);
-- Equality comparator: CREATE INDEX demo_sku_hash ON bench_ordered USING hash (sku);

SELECT id FROM bench_ordered WHERE sku = 'SKU-42';
```

Zero indexes took **57.070**, B-tree **0.007**, and Hash **0.003**. Both indexed groups used index scans.

### Title Autocomplete with a B-tree Prefix Scan

This table uses **`C` collation**, so an ordinary B-tree can provide range access for `LIKE 'postgresrare%'`. For deterministic non-`C` collations such as ICU `en-US`, evaluate `text_pattern_ops` and check the plan. The query matches titles such as `postgresrare needleone 10000`. [PostgreSQL operator classes](https://www.postgresql.org/docs/18/indexes-opclass.html)

```sql
CREATE INDEX demo_title ON bench_ordered USING btree (title);
-- Prefix comparator: CREATE INDEX demo_title_prefix ON bench_ordered USING btree (title text_pattern_ops);
-- Trigram comparator: CREATE INDEX demo_title_gin ON bench_ordered USING gin (title gin_trgm_ops);

SELECT id FROM bench_ordered WHERE title LIKE 'postgresrare%';
```

Zero indexes took **61.855**, ordinary B-tree **0.034**, `text_pattern_ops` **0.038**, and trigram GIN **2.970**.

100,000-row plan probe on PostgreSQL 18.6: ordinary B-tree uses an Index Scan under `C`. Under deterministic ICU `en-US-x-icu`, the same prefix query uses Seq Scan with ordinary B-tree and Index Scan with `text_pattern_ops`. All three return the same 10 rows. This is a plan probe with one execution per case. [SQL](../../postgresql-search/prefix-collation.sql) · [Captured plans](../../postgresql-search/data/prefix-collation-plans.txt)

### Title Substring Search with Trigram GIN

Find titles containing `needleone` anywhere. The ordinary B-tree comparator uses the `(title)` index from the previous section and runs the same query.

```sql
CREATE INDEX demo_title_gin ON bench_ordered USING gin (title gin_trgm_ops);
-- Substring comparator: CREATE INDEX demo_title_gist ON bench_ordered USING gist (title gist_trgm_ops);

SELECT id FROM bench_ordered WHERE title ILIKE '%needleone%';
```

Zero indexes took **107.539**, ordinary B-tree **117.020** with a parallel sequential scan, trigram GIN **1.489**, and trigram GiST **6.340**. The short pattern `ILIKE '%pg%'` has no extractable trigrams. It took **102.686** with zero indexes, **104.005** with ordinary B-tree, **328.876** with GIN, and **271.881** with GiST. An unanchored two-character literal such as `'%pg%'` has no extractable trigrams. If PostgreSQL still chooses a trigram index for this pattern, it degenerates into a full index scan. Trigram extraction depends on the pattern, including possible word boundaries and the operator. [PostgreSQL pg_trgm](https://www.postgresql.org/docs/18/pgtrgm.html#PGTRGM-INDEX)

### Ten Closest Titles with Trigram GiST

Find the ten titles closest to `postgress`. For example, `document postgress 997` is a candidate. Equal-distance rows may swap places.

```sql
CREATE INDEX demo_title_gist ON bench_ordered USING gist (title gist_trgm_ops);

SELECT id, title <-> 'postgress' AS distance
FROM bench_ordered
ORDER BY distance
LIMIT 10;
```

Zero indexes took **627.190**, ordinary B-tree **632.477**, and trigram GiST **89.364**. GiST used a distance-ordered index scan. The B-tree group scanned and then sorted.

### Full-text Terms, Phrases, and Relevance with GIN and GiST

The `@@` operator selects matches, and GIN or GiST can accelerate that stage. PostgreSQL's built-in `ts_rank` or `ts_rank_cd` scores the candidates, then `ORDER BY` applies the rank. For the relevance top 20 below, `LIMIT 20` still leaves the matching candidates to be scored. ClickHouse 26.11 also accelerates full-text matching with `text`. Its query or application defines the relevance score separately. [Scoring comparison](clickhouse-search.md#how-clickhouse-and-postgresql-score-results)

All three indexes use the same generated `search_vector` column. Start with GIN and evaluate GiST on the same inputs. The ordinary B-tree group shows the sequential scan selected for the `@@` predicate.

```sql
CREATE INDEX demo_fts_gin ON bench_ordered USING gin (search_vector);
-- GiST comparator: CREATE INDEX demo_fts_gist ON bench_ordered USING gist (search_vector);
-- B-tree comparator: CREATE INDEX demo_fts_btree ON bench_ordered USING btree (search_vector);

-- A single term matches 100 documents.
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', 'amethyst');

-- The adjacent phrase matches 100 documents. The phrase '"query planner"' matches 210,100.
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', '"amethyst query planner"');

-- Rank roughly 200,000 matching documents and return 20.
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', 'quartz')
ORDER BY ts_rank_cd(search_vector, websearch_to_tsquery('english', 'quartz')) DESC, id
LIMIT 20;
```

| Query and example matches | Zero indexes | Ordinary B-tree | GIN | GiST |
|---|---:|---:|---:|---:|
| `amethyst` matches ID 10000 | 64.196 | 64.880 | 0.038 | 2.426 |
| `"amethyst query planner"` matches ID 10000. ID 997 lacks `amethyst`. | 68.698 | 68.704 | 1.196 | 3.317 |
| `"query planner"` matches IDs 997 and 10000. The terms in ID 1 are separated. | 116.168 | 115.327 | 193.154 | 119.166 |
| Top 20 by relevance for `quartz` | 94.221 | 94.252 | 154.631 | 96.855 |

The common-phrase baseline and GiST both chose a **serial sequential scan**. GIN chose a serial bitmap heap scan. GIN does not store positions, so its bitmap index scan produced **410,100 row candidates**, with **210,100** satisfying adjacency. The archived final plan also contains **33,025 lossy heap blocks**, so the recheck covered additional rows. Parallel plans for rare terms or relevance top 20 do not describe this query. The relevance query still needs scoring and sorting. [Archived full-text plans](../../postgresql-search/data/full-text-rerun.zip)

These are warm runs on short, repetitive English documents. Longer documents, larger vocabularies, and different page residency or `work_mem` can change the result. The runs do not isolate TOAST overhead or measure the crossover on a cold cache.

### Sensitivity to `work_mem`

On the same one-million-row synthetic corpus, each cell reports the p50 of 60 samples across three rounds. PostgreSQL chose the plans with its regular planner settings. Each query used the same predicates and projection across index and memory settings.

| Query | `work_mem` (MiB) | Zero indexes (ms) | GIN (ms) | GIN lossy heap blocks | GIN rows removed by recheck |
|---|---:|---:|---:|---:|---:|
| `"query planner"` | 4 | 107.33 | 186.95 | 33,025 | 493,372 |
| `"query planner"` | 64 | 119.85 | 159.45 | 0 | 200,000 |
| `quartz` Top 20 | 4 | 101.32 | 157.64 | 12,029 | 132,570 |
| `quartz` Top 20 | 64 | 100.88 | 141.98 | 0 | 0 |

At 64 MiB, both GIN bitmaps had zero lossy blocks. The common phrase still discarded 200,000 word-level candidates during positional rechecks, and both GIN queries still took longer than the sequential-scan baseline on this corpus. For `quartz` Top 20 at 64 MiB, the archived `Gather Merge` plans launched two workers in both groups in all three rounds. The zero-index group used a parallel sequential scan. GIN used a bitmap index scan and a parallel bitmap heap scan. In the final plan of each round, GIN reported more `Shared Read Blocks` than the zero-index group. The plans show different access paths and buffer reads, but do not isolate the components of the roughly 41 ms gap. Treat 64 MiB as a sensitivity setting for this single-client comparison. [Summary CSV](../../postgresql-search/data/work-mem-control.csv) · [Samples, plans, and environment](../../postgresql-search/data/work-mem-control-runs.zip)

```sh
python3 postgresql-search/bench.py --rows 1000000 --work-mem-control --output search-results/pg-work-mem
```

### Narrow Time Ranges and Latest Records with B-tree or BRIN

The first UTC minute returns IDs 1–59. ID 60 falls exactly on the exclusive upper bound. B-tree is suited to narrow ranges and can scan backward for the latest 20. On a large table loaded in roughly timestamp order, run the same range query to assess the smaller BRIN index.

```sql
CREATE INDEX demo_created ON bench_ordered USING btree (created_at);
-- Range comparator: CREATE INDEX demo_created_brin ON bench_ordered USING brin (created_at);

SELECT id FROM bench_ordered
WHERE created_at >= timestamptz '2020-01-01 00:00:00+00'
  AND created_at < timestamptz '2020-01-01 00:01:00+00';

SELECT id FROM bench_ordered ORDER BY created_at DESC LIMIT 20;
```

| Query | Zero indexes | Ordinary B-tree | BRIN |
|---|---:|---:|---:|
| First UTC minute, 59 rows | 68.436 | 0.009 | 0.162 |
| Latest 20 rows, IDs 1,000,000 through 999,981 | 90.585 | 0.006 | Not measured. B-tree provides an ordered scan. |

### BRIN on Ordered and Shuffled Rows

| Layout | Window | Zero indexes p50 (ms) | B-tree | BRIN |
|---|---|---:|---:|---:|
| Timestamp order | First minute | 68.436 | 0.009 | 0.162 |
| Timestamp order | First half of the table | 123.870 | 101.213 | 69.525 |
| Shuffled | First minute | 70.025 | 0.024 | 7.463 |
| Shuffled | First half of the table | 131.791 | 132.062 | 132.103 |

The same UTC first-minute query has 59 matches in either layout. Shuffling scatters timestamps across page ranges and weakens BRIN pruning. The wide shuffled query showed essentially no p50 improvement. These are existing measurements from the five-size run.

### Read Latency Across Data Sizes

| Rows | Exact SKU: zero indexes → B-tree (ms) | `amethyst`: zero indexes → GIN (ms) |
|---:|---:|---:|
| 10,000 | 0.295 → 0.005 | 0.606 → 0.005 |
| 200,000 | 9.086 → 0.006 | 10.925 → 0.012 |
| 500,000 | 33.641 → 0.005 | 32.216 → 0.022 |
| 800,000 | 48.243 → 0.006 | 53.195 → 0.034 |
| 1,000,000 | 57.070 → 0.007 | 64.196 → 0.038 |

These measurements describe an exact point lookup and a rare term with the stored search vector. The build-size and read results do not estimate sustained insert/update maintenance or production p95.

### Review Query Results

SKU, title, and date results come from the full query matrix. Full-text results come from the rerun that added a rare phrase. In the summaries below, compare p50 and p95 by `workload`, `parameter`, and `layout`.

## Index Build Costs

The table measures ordinary `CREATE INDEX` independently on **one million rows in PostgreSQL 18.6**. Each combination starts with zero indexes and runs three times with shuffled build order. Build time is the median with the minimum and maximum in parentheses. Final size and WAL are also medians. The [five-size CSV](../../postgresql-search/data/build-costs.csv) covers 10,000, 200,000, 500,000, 800,000, and 1,000,000 rows.

| Index | Physical load order | Build time in ms (range) | Final size in MiB | WAL during build in MiB |
|---|---|---:|---:|---:|
| Zero indexes | Ordered or shuffled | 0 (no index build) | 0 | 0 |
| B-tree · `sku` | Timestamp order | 1,017.0 (955.4–1,037.0) | 30.10 | 27.18 |
| Hash · `sku` | Timestamp order | 609.0 (584.4–612.9) | 32.02 | 69.24 |
| B-tree · `title` | Timestamp order | 242.0 (240.9–248.3) | 35.47 | 32.08 |
| B-tree · `title text_pattern_ops` | Timestamp order | 250.3 (244.0–253.7) | 35.47 | 32.08 |
| GIN · `title gin_trgm_ops` | Timestamp order | 1,129.2 (1,117.4–1,146.3) | 30.20 | 25.45 |
| GiST · `title gist_trgm_ops` | Timestamp order | 6,790.7 (6,786.7–6,812.1) | 105.64 | 77.12 |
| B-tree · `search_vector` | Timestamp order | 573.1 (517.2–585.2) | 190.19 | 172.66 |
| GIN · `search_vector` | Timestamp order | 1,651.3 (1,647.8–1,670.6) | 59.53 | 33.05 |
| GiST · `search_vector` | Timestamp order | 9,529.3 (9,515.0–9,545.1) | 57.73 | 47.00 |
| B-tree · `created_at` | Timestamp order | 156.0 (138.1–165.3) | 21.45 | 19.39 |
| BRIN · `created_at` | Timestamp order | 71.6 (70.9–73.2) | 0.03 | 0.08 |
| B-tree · `created_at` | Shuffled | 197.0 (195.6–202.7) | 21.45 | 19.38 |
| BRIN · `created_at` | Shuffled | 91.8 (80.0–93.8) | 0.03 | 0.07 |

Server-side timing begins when the DDL starts and ends when the index creation command finishes. The table and `tsvector` are already populated. Timing excludes data generation, tokenization and backfill, client startup, commit, and production lock waits. WAL is the change in insert position during the sample window and can include background activity. Size is the finished index. Temporary sort space, peak memory, concurrent builds, and write maintenance require separate measurements.

## Measurement and Interpretation

- **Measured settings.** `shared_buffers=256 MiB`, `work_mem=4 MiB`, `effective_cache_size=2 GiB`, `max_parallel_workers_per_gather=2`, and `max_parallel_workers=8`, in a container limited to 2 CPUs and 4 GiB of memory. The plans show the actual number of workers used.
- **Reads.** Shuffle index-group and query order by round, and record the seed and group position. Warm the query on the same connection, then repeat `EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF)`. This measures warm server-side execution with one client and EXPLAIN enabled. Planning, transport, client overhead, cold-cache latency, and concurrent throughput are outside that measurement. Samples within a round can be correlated, so consider the range of per-round p50 values and the plans.
- **Correctness.** Use the zero-index results as the reference. Check row counts and a digest of sorted IDs for each group. For similarity top 10, compare distances and allow equal-distance rows to swap at the boundary. For relevance top 20, break ties by ID. The runner fails if results differ.
- **Writes.** Shuffle index-group order each round. Reload each group from the same snapshot into a fresh table. Insert a staged batch of up to 1,000 rows, then update the title and body of a fixed batch of existing rows. Record execution time, WAL bytes, and full-page images. Update time includes locating the target rows. Three rounds give raw batch samples and are insufficient for a write p95 estimate.
- Keep Docker VM resources and host load stable during benchmark runs. Archive older single-round protocols separately from the current protocol.

## Benchmark Corpus and Results

[Download the one-million-row corpus (CSV.gz)](../../postgresql-search/data/documents-1000000.csv.gz). It contains synthetic English technical documents, with `id`, `sku`, `title`, `body`, and UTC `created_at` ordered by ID. For example, ID 10,000 has the title `postgresrare needleone 10000` and its body ends in `amethyst query planner`. This gives a known match for both a rare title substring and a rare full-text phrase. The [experiment design](../../postgresql-search/DESIGN.md) documents how the generator controls term frequency, phrase adjacency, and spelling variants.

The export was regenerated in PostgreSQL 18.6 from [setup.sql](../../postgresql-search/setup.sql), the same deterministic generator used in the benchmark. The 10,000-, 200,000-, 500,000-, and 800,000-row runs use the first N rows of this corpus. PostgreSQL generates `search_vector` from the source title and body. The shuffled table contains the same rows in a different physical order.

| Experiment | Summary | Original run data by size |
|---|---|---|
| Full query matrix | [Query comparison CSV](../../postgresql-search/data/full-query-comparison.csv) | [Execution plans, samples, and settings](../../postgresql-search/data/full-query-matrix.zip) |
| Full-text rerun with the rare phrase | [Full-text comparison CSV](../../postgresql-search/data/full-text-comparison.csv) | [Execution plans, samples, and settings](../../postgresql-search/data/full-text-rerun.zip) |
| Standalone index creation | [Index build costs CSV](../../postgresql-search/data/build-costs.csv) | [Raw build samples](../../postgresql-search/data/index-build-samples.csv) and [per-size settings](../../postgresql-search/data/index-build-runs.zip) |

[Wikipedia follow-up with representative text and write costs](wikipedia-follow-up.md).
