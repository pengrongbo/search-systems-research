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

### Title Index Paired Rounds

Ratio = trigram `text` p50 / n-gram Bloom p50 within each round. Values below 1 favor `text`. The interval resamples rounds, not individual calls.

| Query | Paired rounds | Median ratio | 95% bootstrap interval |
|---|---:|---:|---:|
| `field_prefix: postgresrare` | 12 | 0.845 | 0.803–0.939 |
| `substring: needleone` | 12 | 0.929 | 0.916–0.980 |

[CSV](../../clickhouse-search/data/26.11.11.13/title-paired-ratios.csv) · [Raw samples and plans](../../clickhouse-search/data/26.11.11.13/title-paired-runs.zip)
