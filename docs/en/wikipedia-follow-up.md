# Follow-up Benchmark on Wikipedia Text

English · [简体中文](../cn/wikipedia-follow-up.md)

The synthetic corpus is useful for controlled match placement. This second experiment uses cleaned English Wikipedia article text from the Wikimedia snapshot **2023-11-01**, the first three Parquet shards at revision `b04c8d1ceb2f5cd4588862100d08de323dccfbaa`. These three shards are a bounded sample of the English snapshot. The runner strips NULs, normalizes whitespace, and caps each body at 60,000 Unicode characters. It retains article IDs and follows the exported shard order. The article text and Parquet shards are regenerated locally. [Source dataset and license](https://huggingface.co/datasets/wikimedia/wikipedia/tree/b04c8d1ceb2f5cd4588862100d08de323dccfbaa/20231101.en)

## Run

Use the pinned Docker images and run the tests sequentially to avoid resource contention between candidates.

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop
bash research/prepare-wikipedia.sh /private/tmp/wiki-search-corpus

for engine in pg ch; do
  for profile in representative cache; do
    python3 research/wiki_bench.py --engine "$engine" --profile "$profile" \
      --corpus /private/tmp/wiki-search-corpus/wikipedia.csv.gz \
      --output "search-results/wikipedia/$engine-$profile" || exit 1
  done
done

python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity title \
  --rounds 12 --repeats 12 --output search-results/title-paired
python3 research/paired_rounds.py search-results/title-paired/samples.csv \
  search-results/title-paired/paired-ratios.csv
```


## Method

- **Representative corpus.** Reserve the first 12,000 articles as write payloads, then load the next 20,000 as the starting table. Use the same documents and query strings within each engine. PostgreSQL uses an English `tsvector` and `phraseto_tsquery`. ClickHouse uses `hasPhrase(lowerUTF8(body), …)` in every group and builds candidate indexes on that same lowercase expression. Compare returned IDs within each engine. Phrase normalization and timing differ by engine.
- **Writes.** For each of three rounds, shuffle candidate order and create a fresh target table from the same snapshot for each index. Each group takes eight successive batches of 1,000 rows. PostgreSQL also updates each new batch's body to exercise vector and index maintenance. ClickHouse measures accepted foreground insert batches with background merges enabled. Timings include source batch selection. PostgreSQL update timing also includes row lookup. These results describe the specified batch workload and do not estimate a production write SLA. The build timings are single executions per candidate.
- **Memory and cache.** The cache profile loads every non-payload article and requires the base table's measured physical size to exceed the read-phase container limit, 768 MiB for PostgreSQL and 896 MiB for ClickHouse. Table bytes alone do not establish the amount read by any individual query. Each first-query sample follows a database stop, file-level `dd iflag=nocache count=0` on the dedicated data volume, and restart. This resets process caches and asks Linux to evict the volume's cached file pages. It cannot certify that storage-device or macOS host caches are cold. The repeated series has two warmups and measures steady repeated-query latency under the same memory limit.
- **Ambiguous title differences.** Keep the original synthetic corpus and compare title n-gram Bloom to trigram `text` on the same title prefix and substring. Pair the median in each of 12 shuffled rounds and bootstrap those round ratios. The interval describes variation under this benchmark setup. It is not a test of production equivalence.

ClickHouse imports and builds indexes with a 4 GiB budget. The read phase lowers that limit to 896 MiB with swap disabled, pauses merges on the target table, and uses one query thread and smaller read blocks. Both engines have a two-CPU container limit. PostgreSQL sets `shared_buffers=64MB`, `work_mem=8MB`, and `maintenance_work_mem=96MB`, with JIT and autovacuum disabled. ClickHouse may merge parts during the build phase, so the physical part layout can differ across the read groups.

Timed phrase queries return only `id`. The PostgreSQL top-20 query also returns only `id`, ordered by descending `ts_rank_cd` and then ascending `id`. A separate synthetic ClickHouse experiment compares returning `id` and `id, body` for token predicates. The memory-limited native phrase test uses the ID-only projection. The separate full-corpus Bloom and projection control below compares both projections at 4 GiB. [Token projection comparison](clickhouse-search.md#returning-the-body-column)

The baseline tables were about 3.52 times the PostgreSQL read-phase budget and 1.08 times the ClickHouse budget. First-query and repeated-query latency were similar. Latency alone does not establish how much was physically read from disk. Use these results for within-engine comparisons under constrained memory.

## Index selection on this corpus

- **PostgreSQL.** For frequently searched English phrases, start by testing GIN on the stored `tsvector`. Here its common-phrase p50 was 24.09 ms versus 51.77 ms with zero indexes. GiST built faster and used less space, while the measured common phrase ran close to the no-index baseline. Compare write batches and WAL when writes are frequent.
- **ClickHouse.** If common adjacent phrases drive the workload, measure `text` with phrase positions using native `hasPhrase`. On 20,000 articles the common-phrase p50 fell from 175.36 ms to 0.70 ms, while insert p50 rose from 72.35 ms to 170.93 ms per 1,000 articles. Unpositioned `text` helped the zero-match probe here, while Bloom had the smallest index and the lowest insertion cost among the indexed candidates. Include both matching rare queries and misses when selecting an index.
- **Synthetic title workload.** The paired rounds favored trigram `text` for both tested literals. This comparison covers two predicates on the fixed synthetic title distribution.

## Results

### PostgreSQL 18.6

20,000-article starting table. The phrase `united states` matches 4,120 articles, and `quantum entanglement` matches 0 articles.

| Index | Build (ms) | Index size (MiB) | Common phrase p50 / p95 (ms) | Insert p50 / p95 (ms) | Update p50 / p95 (ms) |
|---|---:|---:|---:|---:|---:|
| `none` | 0.00 | 0.00 | 51.77 / 59.43 | 430.21 / 1,984.48 | 494.30 / 2,295.95 |
| `gin` | 1,247.34 | 37.01 | 24.09 / 28.87 | 681.24 / 2,488.08 | 740.76 / 2,918.78 |
| `gist` | 412.60 | 5.59 | 52.67 / 53.77 | 455.24 / 2,027.00 | 514.39 / 2,344.48 |

Median insert WAL grew from **7.07 MiB** with zero indexes to **32.82 MiB** with GIN per 1,000-row batch. An update here also pays for locating the target rows.

[Read summary](../../postgresql-search/data/wikipedia/representative-read-summary.csv) · [Write summary](../../postgresql-search/data/wikipedia/representative-write-summary.csv) · [Raw run](../../postgresql-search/data/wikipedia/representative-runs.zip)

456,867 articles in the memory-limited run. The baseline table occupied **2,701.66 MiB** under a 768 MiB container limit. Compare p50 after restart and file-cache eviction requests with steady repeated execution below. The first series has three samples per group.

| Query | Index | First-after-restart p50 (ms) | Repeated p50 (ms) |
|---|---|---:|---:|
| `united states` | `gin` | 884.89 | 923.84 |
| `united states top20` | `gin` | 1,103.37 | 1,157.36 |
| `united states` | `gist` | 1,594.87 | 1,670.69 |
| `united states top20` | `gist` | 1,050.91 | 1,122.87 |
| `united states` | `none` | 1,609.15 | 1,682.69 |
| `united states top20` | `none` | 1,058.66 | 1,122.18 |

[Read summary](../../postgresql-search/data/wikipedia/cache-read-summary.csv) · [Build costs](../../postgresql-search/data/wikipedia/cache-builds.csv) · [Raw run](../../postgresql-search/data/wikipedia/cache-runs.zip)

### ClickHouse 26.11.11.13

20,000-article starting table. The phrase `united states` matches 4,122 articles, and `quantum entanglement` matches 0 articles.

| Index | Build (ms) | Index size (MiB) | Common phrase p50 / p95 (ms) | Insert p50 / p95 (ms) | Update p50 / p95 (ms) |
|---|---:|---:|---:|---:|---:|
| `none` | 0.00 | 0.00 | 175.36 / 181.84 | 72.35 / 99.31 | — |
| `text` | 800.19 | 8.33 | 174.60 / 182.66 | 139.27 / 222.30 | — |
| `token_bloom` | 391.51 | 0.01 | 177.18 / 182.01 | 113.08 / 144.47 | — |
| `positions` | 1,716.12 | 28.18 | 0.70 / 0.93 | 170.93 / 384.64 | — |


[Read summary](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-read-summary.csv) · [Write summary](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-write-summary.csv) · [Raw run](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-runs.zip)

456,867 articles in the memory-limited run. The baseline table occupied **968.29 MiB** under a 896 MiB container limit. Compare p50 after restart and file-cache eviction requests with steady repeated execution below. The first series has three samples per group.

| Query | Index | First-after-restart p50 (ms) | Repeated p50 (ms) |
|---|---|---:|---:|
| `united states` | `none` | 4,063.84 | 4,057.27 |
| `united states` | `positions` | 29.61 | 18.02 |
| `united states` | `text` | 3,942.44 | 3,970.77 |
| `united states` | `token_bloom` | 4,494.98 | 4,472.53 |

[Read summary](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-read-summary.csv) · [Build costs](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-builds.csv) · [Raw run](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-runs.zip)

In the 896 MiB run the common phrase reached 18.02 ms with positions versus 4,057.27 ms with no secondary index on repeated queries. Both groups reported 456,867 rows read, while reported read bytes dropped from 1.71 GB to 4.11 MB. Here that gain reflects avoiding reads of the body, even though the common phrase touched every granule in the baseline.

### Bloom size and native phrase projection

ClickHouse 26.11.11.13 searched the same **456,867 English Wikipedia articles** under a 4 GiB budget with two query threads. The exact-token queries use `hasToken(lowerUTF8(body), …)`. The native phrase uses `hasPhrase(lowerUTF8(body), 'united states')` and matches 89,990 documents. The rare token `amethyst` matches 97 documents, the common token `united` matches 118,746, and the probe `zzzxqvvjbenchmissing` matches zero. Bloom variants use three hashes and seed 0 at every size. All candidates use the same `intDiv(id, 100000)` partitions with an ordinary merge-size ceiling of 128 MiB. This layout bounds materialization memory.

Each query cell is **p50 ms / median rows read** from eight executions after two warmups. Text and Bloom share the indexed expression. The result is consumed with `FORMAT Null`, so measured times exclude sending the body to the client. Each candidate was built once on the full table and measured for size. Insert p50 covers 24 batches per candidate from three rounds starting at the same 20,000-row table. Treat these build and insert timings as descriptive measurements.

| Index | Rare token | Common token | Missing token | Build (ms) | Index (MiB) | Insert p50 per 1,000 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `none` | 1,204.05 / 456,867 | 1,232.66 / 456,867 | 1,207.84 / 456,867 | — | — | 58.16 |
| `bloom_8k` | 1,142.95 / 454,525 | 1,159.39 / 456,867 | 1,108.69 / 435,303 | 8,797.23 | 0.53 | 106.61 |
| `bloom_32k` | 894.87 / 353,036 | 1,151.35 / 456,867 | 587.68 / 228,697 | 7,189.56 | 4.75 | 101.59 |
| `bloom_128k` | 576.62 / 227,403 | 1,205.00 / 456,867 | 44.19 / 10,801 | 7,134.25 | 18.08 | 79.38 |
| `text` | 4.97 / 227,403 | 6.22 / 456,867 | 3.35 / 0 | 13,497.79 | 217.28 | 135.14 |
| `positions` | 6.76 / 227,403 | 6.40 / 456,867 | 2.96 / 0 | 28,271.26 | 633.23 | 152.63 |

| Index | Phrase returning `id` | Phrase returning `id, body` |
|---|---:|---:|
| `none` | 1,805.22 / 456,867 | 1,920.64 / 456,867 |
| `bloom_8k` | 1,944.89 / 456,867 | 1,900.75 / 456,867 |
| `bloom_32k` | 1,927.14 / 456,867 | 1,938.38 / 456,867 |
| `bloom_128k` | 1,822.47 / 456,867 | 1,959.29 / 456,867 |
| `text` | 1,469.55 / 456,849 | 1,386.30 / 456,849 |
| `positions` | 12.52 / 456,849 | 310.65 / 456,849 |

- **Bloom.** For the zero-match token, every row read is unnecessary for this particular probe. Increasing the filter from 8 to 128 KiB reduced rows read from 435,303 to 10,801 while increasing the stored index from 0.53 to 18.08 MiB. The common token still needed every granule. Choose a size on representative rare and missing terms, and verify actual pruning. One absent term does not estimate the distribution of false positives.
- **Returning the body.** The positional index took 12.52 ms when returning IDs and 310.65 ms when requesting the body, while the no-secondary-index body query took 1,920.64 ms. The positional group read about 1.71 GB when projecting the body. This is a server-side comparison with output suppressed.

```sh
python3 research/wiki_clickhouse_controls.py --corpus /private/tmp/wiki-search-corpus/wikipedia.csv.gz --output search-results/wiki-ch-controls
```

[Reads](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-read-summary.csv) · [Insert costs](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-write-summary.csv) · [Build costs](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-builds.csv) · [Samples and plans](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-runs.zip)

### Title Index Paired Rounds

Ratio = trigram `text` p50 / n-gram Bloom p50 within each round. Values below 1 favor `text`. The interval resamples rounds, not individual calls.

| Query | Paired rounds | Median ratio | 95% bootstrap interval |
|---|---:|---:|---:|
| `field_prefix: postgresrare` | 12 | 0.845 | 0.803–0.939 |
| `substring: needleone` | 12 | 0.929 | 0.916–0.980 |

[CSV](../../clickhouse-search/data/26.11.11.13/title-paired-ratios.csv) · [Raw samples and plans](../../clickhouse-search/data/26.11.11.13/title-paired-runs.zip)
