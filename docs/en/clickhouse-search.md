# ClickHouse 26.11 Search Benchmark

English · [简体中文](../cn/clickhouse-search.md)

The benchmark pins **26.11.11.13**, the upstream stable release selected on December 5, 2026. It uses the same [English synthetic corpus](../../postgresql-search/data/documents-1000000.csv.gz) as the PostgreSQL benchmark and the [ClickHouse 25.3.8 study](clickhouse-25.3.8.md). At ID 10,000, the title is `postgresrare needleone 10000` and the body ends in `amethyst query planner`. The five input sizes use prefixes of the same corpus. [Upstream release](https://github.com/ClickHouse/ClickHouse/releases/tag/v26.11.11.13-stable)

## Reproduce the experiments

Run from the repository root. On macOS with Rancher Desktop, select Moby. See the [experiment design](../../clickhouse-search/DESIGN-26.11.md) for query semantics, result verification, and measurement details.

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop

for rows in 10000 200000 500000 800000 1000000; do
  python3 clickhouse-search/bench.py --version 26.11.11.13 --rows "$rows" \
    --extra-full-text --output "search-results/clickhouse-26.11/$rows" || break
done

python3 clickhouse-search/bench.py --version 26.11.11.13 --rows 1000000 \
  --extra-full-text --granularity 1024 \
  --output search-results/clickhouse-26.11/1000000-g1024
```

The Docker container uses two CPUs and 4 GiB of memory, and queries run with `max_threads=2`. Each benchmark table is consolidated into one active part, with fixed row-based granules and adaptive byte sizing disabled.

## Performance and Index Recommendations

One million synthetic rows with 8,192-row granules. Each row compares identical SQL using server-side p50 in ms. The baseline keeps the MergeTree sparse primary index. The phrase row comes from the separate native `hasPhrase` experiment. See the examples below for DDL and queries.

| Scenario and test input | No secondary index | Measured&nbsp;candidates&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | Recommendation |
|---|---:|---|---|
| Exact SKU `SKU-42` | 3.05 | `bloom_filter` 0.94<br>word `text` 0.71 | Start with `bloom_filter` for lower build cost. |
| Field prefix `LIKE 'postgresrare%'` | 7.21 | `ngrambf_v1` 7.03<br>word `text` 5.69<br>trigram `text` 6.60 | Measure match placement and reads. These latency differences are small. |
| Token prefix `needle` | 11.86 | `ngrambf_v1` 12.06<br>word `text` 31.94<br>trigram `text` 12.14 | Start without a secondary index for this case. |
| Substring `LIKE '%needleone%'` | 4.78 | `ngrambf_v1` 4.95<br>word `text` 22.64<br>trigram `text` 4.65 | Compare trigram Bloom and `text` for size and pruning. |
| Short substring `LIKE '%pg%'` | 5.15 | `ngrambf_v1` 6.04<br>word `text` 5.29<br>trigram `text` 5.25 | Start without a secondary index here. Trigrams cannot narrow this pattern. |
| Rare token `amethyst` | 14.02 | `tokenbf_v1` 11.90<br>word `text` 2.90 | Start with word `text` for ID-only queries. |
| Common token `quartz` | 20.22 | `tokenbf_v1` 16.71<br>word `text` 2.51 | Start with word `text` for ID-only queries. |
| Native phrase `hasPhrase(body, 'query planner')` | 51.65 | `text` without positions 52.71<br>with positions 2.94 | Compare experimental positions for frequent phrases, including write and storage costs. |
| One-minute time window | 1.25 | `minmax` 0.86 | Evaluate `minmax` when physical ordering correlates with time. |

## Indexes and query examples

The baseline has no secondary skipping indexes and retains the MergeTree sparse primary index on ID. Use only one candidate on a given table at a time. `MATERIALIZE INDEX` builds the index for existing data. Remove the candidate before testing another on that table. The deprecated token and n-gram Bloom indexes provide upgrade comparators. [ClickHouse native text index and Bloom alternatives](https://clickhouse.com/blog/clickhouse-full-text-search-object-storage)

```sql
-- Exact SKU: baseline SQL and one candidate per run.
ALTER TABLE documents ADD INDEX sku_idx sku TYPE bloom_filter(0.01) GRANULARITY 1;
-- Text alternative: ALTER TABLE documents ADD INDEX sku_idx sku TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX sku_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents WHERE sku = 'SKU-42';
```

```sql
-- Title: choose one candidate, then run the same query.
ALTER TABLE documents ADD INDEX title_idx title TYPE text(tokenizer = ngrams(3)) GRANULARITY 1;
-- Word tokenizer alternative: ALTER TABLE documents ADD INDEX title_idx title TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1;
-- Bloom alternative: ALTER TABLE documents ADD INDEX title_idx title TYPE ngrambf_v1(3, 8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX title_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents WHERE title LIKE 'postgresrare%';
SELECT id FROM documents WHERE title LIKE '%needleone%';
```

```sql
-- Body token and adjacency comparisons.
ALTER TABLE documents ADD INDEX body_idx body TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1;
-- Bloom alternative: ALTER TABLE documents ADD INDEX body_idx body TYPE tokenbf_v1(8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX body_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents WHERE hasToken(body, 'amethyst');
SELECT id FROM documents
WHERE hasToken(body, 'query')
  AND hasToken(body, 'planner')
  AND hasSubstr(splitByNonAlpha(body), ['query', 'planner']);
```

```sql
-- Time range.
ALTER TABLE documents ADD INDEX time_idx created_at TYPE minmax GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX time_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents
WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC')
  AND created_at < toDateTime('2020-01-01 00:01:00', 'UTC');
```

The main body phrase query preserves the explicit adjacency check from the older benchmark for identical SQL. A separate native `hasPhrase` control below tests positional acceleration. Stemming and ranking are outside the timed workloads.

## Lexical Full-text Search and Relevance Ranking

In ClickHouse **26.11.11.13**, `text` is an inverted index for lexical full-text search. It locates candidate rows for token and phrase queries. **The query defines any relevance score separately.** The index has no built-in BM25 or TF-IDF ranking function. [ClickHouse full-text search announcement](https://clickhouse.com/blog/full-text-search-ga-release)

### How ClickHouse and PostgreSQL Score Results

| Step | ClickHouse 26.11.11.13 | PostgreSQL 18.6 |
|---|---|---|
| Match | Predicates such as `hasToken` return a Boolean match. The `text` index accelerates the lookup | The `@@` operator returns a Boolean match. GIN or GiST on `tsvector` accelerates the lookup |
| Score | Native full-text queries have no built-in relevance scorer. The query or application defines a score, such as the number of occurrences of a matching term | PostgreSQL provides `ts_rank` and `ts_rank_cd`. The former uses matching term frequency, and the latter also considers proximity between matching terms |
| Sort | Explicitly use `ORDER BY score DESC` | Explicitly use `ORDER BY ts_rank_cd(search_vector, q) DESC`, or order by the result of `ts_rank` |

PostgreSQL's scorers are part of its full-text query functions. GIN and GiST return matches and leave relevance ordering to the query. The ClickHouse example below uses a custom term count, which gives a different scoring rule from the PostgreSQL functions. [PostgreSQL 18 ranking](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-RANKING) · [PostgreSQL ranking benchmark](postgresql-search.md)

### Token, Phrase, and Stemming Examples

| Capability | SQL and behavior |
|---|---|
| Single token | `hasToken(body, 'planner')` matches the complete token `planner` |
| All or any tokens | `hasAllTokens(body, ['query', 'planner'])` requires both terms. `hasAnyTokens` requires at least one |
| Adjacent phrase | `hasPhrase(body, 'query planner')` checks adjacency and order. With the experimental setting enabled, `support_phrase_search = 1` stores positions in the index |
| English stemming | Configure `postprocessor = stem(body, 'en')` to normalize `running`, `runs`, and `run` to the same stem |
| Relevance ranking | Filter via the token index, compute your own `score`, and use `ORDER BY score DESC` |

[ClickHouse text-index documentation on postprocessing and positions](https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/textindexes)

The examples below use the same rows for matching and scoring. The all-token query matches **1 and 2**, while the adjacent phrase matches only **1**. Ranking by the number of `planner` tokens returns **2, then 1**, with scores **2 and 1**. The example score is term frequency.

```sql
CREATE TABLE token_demo (
    id UInt64,
    body String,
    INDEX body_idx body TYPE text(
        tokenizer = 'splitByNonAlpha', support_phrase_search = 1
    )
)
ENGINE = MergeTree ORDER BY id
SETTINGS allow_experimental_text_index_phrase_search = 1;

INSERT INTO token_demo VALUES
    (1, 'query planner'),
    (2, 'query storage memory planner planner'),
    (3, 'query execution');

SELECT id,
       hasToken(body, 'planner') AS one_token,
       hasAllTokens(body, ['query', 'planner']) AS all_tokens,
       hasAnyTokens(body, ['planner', 'execution']) AS any_token,
       hasPhrase(body, 'query planner') AS phrase
FROM token_demo
ORDER BY id;

SELECT id, countEqual(splitByNonAlpha(body), 'planner') AS score
FROM token_demo
WHERE hasToken(body, 'planner')
ORDER BY score DESC, id;
```

The results above were verified on 26.11.11.13. With English stemming configured, searching for `running` also matched `run` and `runs`. The performance tables below exclude native phrase positions, stemming, and custom scoring.

### How `minmax` complements text search

A time-filtered text search can use `minmax` on `created_at` to skip granules outside the time range and `text` on `body` to accelerate the token predicate. The example below shows the combined query. The layout benchmark measures the time predicate separately to isolate `minmax`'s effect.

```sql
SELECT id FROM documents
WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC')
  AND created_at < toDateTime('2020-01-01 00:01:00', 'UTC')
  AND hasToken(body, 'amethyst');
```

The supplementary experiment holds the corpus, version, and granularity constant at one million rows, 26.11.11.13, and 8,192 rows per granule. It compares `ORDER BY id`, which tracks time in this corpus, with `ORDER BY (cityHash64(id), id)`, which scatters timestamps. Each p50 uses 60 samples.

| Layout and time window | No secondary index p50 (ms) | `minmax` p50 (ms) | Rows read with `minmax` | Granules kept |
|---|---:|---:|---:|---:|
| Timestamp-correlated, first minute | 1.393 | 0.904 | 8,192 | 1 / 123 |
| Timestamp-correlated, first half of table | 2.395 | 2.104 | 507,904 | 62 / 123 |
| Shuffled, first minute | 2.450 | 2.084 | 401,408 | 49 / 123 |
| Shuffled, first half of table | 3.542 | 3.589 | 1,000,000 | 123 / 123 |

All four baselines read one million rows. The index occupied 1,322 bytes in both layouts. Median build time was 56.522 ms on the timestamp-correlated layout and 58.954 ms on the shuffled layout. The first minute is at the edge of the corpus's time range, so the shuffled layout can still prune some granules. The wide shuffled query prunes none. [Query and pruning results](../../clickhouse-search/data/26.11.11.13/minmax-layout-comparison.csv) · [Build costs](../../clickhouse-search/data/26.11.11.13/minmax-layout-build-costs.csv) · [Raw runs](../../clickhouse-search/data/26.11.11.13/minmax-layout-runs.zip)

```sh
for layout in ordered shuffled; do
  python3 clickhouse-search/bench.py --version 26.11.11.13 --rows 1000000 \
    --time-only --layout "$layout" --output "search-results/clickhouse-26.11/minmax-$layout" || break
done
```


## Measured Results

One million rows, 8,192 table rows per granule. Each cell shows **p50 / p95 in ms** from 60 executions of the same SQL. A dash means that candidate was outside the query comparison.

| Query | Matches | No secondary index | Bloom comparator | Word `text` | Trigram `text` | `minmax` |
|---|---:|---:|---|---:|---:|---:|
| SKU `SKU-42` | 1 | 3.05 / 4.89 | `bloom_filter` 0.94 / 1.11 | 0.71 / 0.96 | — | — |
| Field prefix `postgresrare%` | 100 | 7.21 / 8.72 | `ngrambf_v1` 7.03 / 11.72 | 5.69 / 6.75 | 6.60 / 9.82 | — |
| Token prefix `needle` | 210,100 | 11.86 / 12.44 | `ngrambf_v1` 12.06 / 14.09 | 31.94 / 42.32 | 12.14 / 14.58 | — |
| Substring `%needleone%` | 100 | 4.78 / 5.55 | `ngrambf_v1` 4.95 / 8.53 | 22.64 / 24.18 | 4.65 / 5.79 | — |
| Short substring `%pg%` | 1,009 | 5.15 / 6.03 | `ngrambf_v1` 6.04 / 10.21 | 5.29 / 6.23 | 5.25 / 9.01 | — |
| Rare token `amethyst` | 100 | 14.02 / 15.81 | `tokenbf_v1` 11.90 / 13.63 | 2.90 / 3.16 | — | — |
| Common token `quartz` | 200,000 | 20.22 / 32.53 | `tokenbf_v1` 16.71 / 21.68 | 2.51 / 3.39 | — | — |
| Adjacent phrase `query planner` | 210,100 | 142.09 / 222.20 | `tokenbf_v1` 142.17 / 260.06 | 127.80 / 135.46 | — | — |
| One-minute range | 59 | 1.25 / 1.67 | — | — | — | 0.86 / 1.09 |


For `amethyst`, word `text` and token Bloom both recorded 811,584 rows read. Word `text` read **7.3 MB** versus **245.3 MB** with Bloom, and reduced p50 from **11.90 to 2.90 ms**. The plan shows a text-index-generated token filter and projects only `id`. Phrase verification still needs the body text and should be evaluated separately.

### Returning the Body Column

On the same one-million-row synthetic corpus, each query keeps the same `hasToken` predicate and compares `SELECT id` with `SELECT id, body`. Each cell shows server-side p50 in ms across 60 retained samples. Output is suppressed with `FORMAT Null`, so network transfer and client decoding are outside the measurement.

| Token | Projection | No secondary index | Token Bloom | Word `text` |
|---|---|---:|---:|---:|
| `amethyst` | `id` | 14.20 | 12.50 | 2.06 |
| `amethyst` | `id, body` | 13.78 | 11.99 | 11.44 |
| `quartz` | `id` | 16.09 | 17.27 | 2.68 |
| `quartz` | `id, body` | 18.17 | 18.55 | 10.94 |

Requesting the body reduced the advantage of word `text` for both terms. For `amethyst`, its p50 rose from 2.06 to 11.44 ms and reported bytes read rose from 7.30 MB to 161.21 MB. This experiment used the ID-ordered synthetic layout with scattered matches. Both projections reported 811,584 rows read. The clustered experiment returned IDs only, so the effect of clustering when returning the body remains unmeasured. For `quartz`, the index still helped, with p50 of 10.94 ms versus 18.17 ms without a secondary index. Use the projection your application actually sends. [Summary CSV](../../clickhouse-search/data/26.11.11.13/body-projection.csv) · [Raw samples and plans](../../clickhouse-search/data/26.11.11.13/body-projection-runs.zip)

```sh
python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity body --output search-results/ch-body-projection
```

### Build Costs

These are medians of three builds at one million rows and 8,192 rows per granule. Wall time includes index declaration, synchronous materialization, the client, and mutation wait. Size includes any packed skip-index file and the text index's physical files.

| Candidate | Build (ms) | Index files (bytes) |
|---|---:|---:|
| `sku TYPE bloom_filter(0.01)` | 86.30 | 1,250,862 |
| `sku TYPE text(tokenizer = 'splitByNonAlpha')` | 512.74 | 4,091,872 |
| `title TYPE ngrambf_v1(3, 8192, 3, 0)` | 181.11 | 121,359 |
| `title TYPE text(tokenizer = 'splitByNonAlpha')` | 512.69 | 4,502,553 |
| `title TYPE text(tokenizer = ngrams(3))` | 222.90 | 7,568,637 |
| `body TYPE tokenbf_v1(8192, 3, 0)` | 419.76 | 27,186 |
| `body TYPE text(tokenizer = 'splitByNonAlpha')` | 419.81 | 705,190 |
| `created_at TYPE minmax` | 53.43 | 1,322 |


### Sensitivity to Scale, Placement, and Granule Size

The 100 rare hits occur once per 10,000 IDs in the original order. At granularity 8,192, they occupy 100 of 123 granules. That distribution limits pruning. The controls below separate granule size from physical placement.

| Rows | Rare token Bloom p50 (ms) | Rare token native text p50 (ms) |
|---:|---:|---:|
| 10,000 | 0.53 | 0.50 |
| 200,000 | 4.87 | 1.03 |
| 500,000 | 7.68 | 1.53 |
| 800,000 | 10.39 | 2.04 |
| 1,000,000 | 11.90 | 2.90 |

| Query and index | 8,192 granule p50 / p95 (ms) | Rows read | 1,024 granule p50 / p95 (ms) | Rows read |
|---|---:|---:|---:|---:|
| Body token Bloom | 11.90 / 13.63 | 811,584 | 4.65 / 8.82 | 101,952 |
| Body word text | 2.90 / 3.16 | 811,584 | 1.84 / 2.99 | 101,952 |
| Title trigram Bloom | 4.95 / 8.53 | 811,584 | 4.00 / 6.21 | 101,952 |

The placement control uses exactly the same rows and matches at granularity 8,192. The clustered layout sorts on the rare-term flag and then ID. In this corpus, the 100 rare title and body hits are the same rows, so both collect in the last, short granule. This is an intentionally favorable layout. Sorting also changes compression, so read counts are the clearest measure of pruning.

| Query and index | Uniform p50 / p95 (ms) | Rows read | Clustered p50 / p95 (ms) | Rows read |
|---|---:|---:|---:|---:|
| Body token Bloom | 13.12 / 15.77 | 811,584 | 0.69 / 2.61 | 576 |
| Body word text | 2.01 / 2.92 | 811,584 | 0.54 / 0.75 | 576 |
| Title trigram Bloom | 5.55 / 7.51 | 811,584 | 0.68 / 0.89 | 576 |

The word-token `text` plan for `%needleone%` shows an index-generated LIKE filter despite retaining 100/123 granules. This release can evaluate substring patterns by scanning the inverted dictionary. On this corpus, the word-token dictionary contains ID tokens, and the index path took about 23 ms versus about 5 ms for the baseline. The plan identifies the access path. The benchmark did not isolate dictionary traversal as the sole cause.

Both the main matrix and the separate placement experiment read 811,584 rows for `amethyst` in ID order. Word `text` p50 was 2.90 and 2.01 ms, respectively, and token Bloom was 11.90 and 13.12 ms. Each index reported the same read bytes in both batches. The experiment did not isolate the cause of the latency variation. Use rows read to interpret pruning in the placement test. For close timings such as the title prefix, use repeated rounds within one experiment and paired intervals. The difference between these batches does not establish a universal threshold. [Main matrix CSV](../../clickhouse-search/data/26.11.11.13/query-comparison.csv) · [Placement CSV](../../clickhouse-search/data/26.11.11.13/sensitivity-comparison.csv) · [Paired title rounds](wikipedia-follow-up.md#title-index-paired-rounds)

### Native Phrase Search and the Cost of Positions

The two phrase tables use different predicates. The main matrix uses `hasToken` plus `hasSubstr(splitByNonAlpha(...))` and its no-secondary-index `query planner` p50 was 142.09 ms. The table below uses `hasPhrase` throughout and its corresponding baseline was 51.65 ms. Compare indexes within each table. The unpositioned `text` result for native `query planner` had a p95 of 104.32 ms versus a p50 of 52.71 ms.

For older results that explicitly check token adjacency in the body, use the corresponding table above. Those timings do not describe the position-enabled query.
Run the same SQL `hasPhrase(body, ...)` in all three groups: no secondary index, `text` without positions, and `text` with experimental `support_phrase_search=1`. The position-enabled plan generates an index filter for `hasPhrase`.

| Phrase | Matches | No secondary index p50 / p95 (ms) | Text without positions | Text with positions |
|---|---:|---:|---:|---:|
| `amethyst query planner` | 100 | 50.25 / 60.05 | 7.16 / 8.07 | 2.88 / 4.09 |
| `query planner` | 210,100 | 51.65 / 55.49 | 52.71 / 104.32 | 2.94 / 4.00 |

Median creation time and physical size for this phrase control:

| Index | Build (ms) | Bytes |
|---|---:|---:|
| `text` | 424.79 | 705,190 |
| `text(support_phrase_search = 1)` | 658.94 | 20,966,412 |

```sh
for layout in ordered clustered; do
  python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity placement \
    --layout "$layout" --output "search-results/clickhouse-placement/$layout" || break
done

python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity phrase \
  --output search-results/clickhouse-native-phrase
```

[Sensitivity results](../../clickhouse-search/data/26.11.11.13/sensitivity-comparison.csv) · [Build costs](../../clickhouse-search/data/26.11.11.13/sensitivity-build-costs.csv) · [Raw runs](../../clickhouse-search/data/26.11.11.13/sensitivity-runs.zip)

**Limits.** Index byte counts describe this highly repetitive corpus. A different per-granule vocabulary changes Bloom occupancy and compression, and also changes the text index dictionary and postings. The follow-up measures build and batch-insert costs on English Wikipedia and reports uncertainty from paired title-query rounds. The cache protocol requests guest file-cache eviction. The ClickHouse memory-limited read phase also disables swap, pauses target-table merges, and uses one query thread with smaller read blocks. Latency changes relative to the two-thread, 20,000-article experiment reflect both scale and configuration. Compare index candidates within each experiment. [Follow-up methodology and results](wikipedia-follow-up.md)

### Index Selection

- **Body token search.** Start with native word `text` for frequent term filters that return only IDs. Benchmark the actual projection when returning the body. Skipping gains depend on how many granules contain matches. Compare `tokenbf_v1` when storage and insert cost matter, and check granule pruning on representative queries.
- **Adjacent phrases in body text.** For frequent native `hasPhrase` queries on ClickHouse 26.11.11.13, compare `text` with experimental `support_phrase_search`, unpositioned `text`, and Bloom. On 456,867 English Wikipedia articles, repeated common-phrase p50 was **18 ms**, **3,971 ms**, and **4,473 ms**, respectively, versus **4,057 ms** with no secondary index. In the separate 20,000-article cost test, the position-enabled index used **28.18 MiB** versus **8.33 MiB** for unpositioned `text`. Median insertion time per 1,000 articles rose from **72 ms** with no secondary index to **171 ms** with positions. Enable positions when phrase-query savings justify the extra storage and write cost. Evaluate relevance ranking separately. [Real-corpus results](wikipedia-follow-up.md)
- **Bloom size and returning the body.** On 456,867 Wikipedia articles, increasing `tokenbf_v1` from 8 to 128 KiB cut the zero-match probe from 435,303 to 10,801 rows read. The common term still scanned the full table. For native phrase search, the position-enabled index took 12.52 ms returning IDs and 310.65 ms returning IDs and bodies, versus 1,920.64 ms with no secondary index for the latter projection. [Bloom and projection controls](wikipedia-follow-up.md#bloom-size-and-native-phrase-projection)
- **Title patterns:** match the tokenizer to the predicate. The anchored `postgresrare%` query showed a small p50 decrease with word `text` in this setup. The same index was much slower for `%needleone%`. Trigram `text` brought little p50 improvement over an unindexed scan for that substring at this layout, and its index was much larger than n-gram Bloom. In 12 paired rounds, the trigram `text` to n-gram Bloom p50 ratio was 0.845 for this prefix and 0.929 for this substring. Include index size and match distribution when selecting an index. [Paired comparison](wikipedia-follow-up.md)
- **SKU equality:** start with `bloom_filter` for low build cost and size. Word `text` reads fewer rows and can help a tight point-lookup latency target. In this run it took 512.74 ms to build versus 86.30 ms for Bloom.
- **Time windows:** use `minmax` when physical ordering correlates with the timestamp. The one-minute query read 8,192 rows versus one million in the baseline.

The paired [version comparison](../../clickhouse-search/data/26.11.11.13/version-comparison.csv) verifies equal result counts for 274 overlapping groups. It reports server-side latency and rows read for each version on the same corpus. A change in latency can reflect engine-wide changes as well as the index implementation.

[Five sizes and granularity sensitivity](../../clickhouse-search/data/26.11.11.13/query-comparison.csv) · [Build-cost CSV](../../clickhouse-search/data/26.11.11.13/build-costs.csv) · [Raw samples, plans, and metadata](../../clickhouse-search/data/26.11.11.13/benchmark-runs.zip)

[Wikipedia follow-up with representative text and write costs](wikipedia-follow-up.md).
