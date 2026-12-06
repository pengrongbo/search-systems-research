# ClickHouse 26.11.11.13 Search Benchmark Design

This benchmark uses the official upstream ClickHouse 26.11.11.13 Docker image. It fixes the patch version and records the image digest and SHA-256 of the shared [English synthetic corpus](../postgresql-search/data/documents-1000000.csv.gz). See the [corpus design](../postgresql-search/DESIGN.md) for field definitions, term frequencies, and example rows.

The [25.3.8.23 design](DESIGN.md) establishes the comparison protocol: the same MergeTree schema ordered by ID, the same 18 query inputs, and the same controls for rows, granules, CPU, memory, query concurrency, warmups, and sampling. The newer run applies the expanded comparison at all five sizes, plus the one-million-row, 1,024-row granularity sensitivity run. It replaces the experimental `full_text` candidates with native `text` candidates:

| Column | Native text candidate | Bloom or range comparator |
|---|---|---|
| SKU | `text(tokenizer = 'splitByNonAlpha')` | `bloom_filter(0.01)` |
| Title | `text(tokenizer = 'splitByNonAlpha')` and `text(tokenizer = ngrams(3))` | `ngrambf_v1(3, 8192, 3, 0)` |
| Body | `text(tokenizer = 'splitByNonAlpha')` | `tokenbf_v1(8192, 3, 0)` |
| Timestamp | Time ranges use the original DateTime column | `minmax` |

The two deprecated text Bloom types are included as upgrade comparators. The ordinary SKU Bloom filter is a separate index type. Each trial materializes one secondary index at a time. For the no-secondary-index baseline, the same MergeTree sparse primary index on ID remains present. Queries compare a count, sum of ID hashes, and XOR of ID hashes to the baseline as well as checking the expected cardinality. The SQL keeps `hasToken` and the explicit adjacent-token check so the version comparison tests the same query semantics. Native `hasPhrase` and a positional text index are covered separately by `--text-sensitivity phrase`; relevance ranking remains outside the timed matrix.

Timing uses default streaming index evaluation on the newer server. EXPLAIN diagnostics set `use_skip_indexes_on_data_read = 0` so plans show index analysis upfront. Use the timed query's actual `read_rows` to quantify reads; static granule counts do not necessarily equal actual rows read. Creation cost uses the same definition as in the prior design. Index bytes include the physical text-index files or the newer packed skip-index file, including its header.

[Upstream release](https://github.com/ClickHouse/ClickHouse/releases/tag/v26.11.11.13-stable) · [Native text index and Bloom alternatives](https://clickhouse.com/blog/clickhouse-full-text-search-object-storage)

The separate `--time-only` layout experiment keeps the same rows and tests only the narrow and wide timestamp predicates. Both layouts have one part and the same granule size. The `ordered` layout sorts by ID. The `shuffled` layout sorts by `(cityHash64(id), id)` to break timestamp locality. In each run, the sparse primary key uses the layout's sort key and the candidate index is `minmax` on `created_at`.

The placement control (`--text-sensitivity placement`) compares the same rare body term and title substring in ID order and in rare-term-clustered order. Both layouts contain identical rows. `ORDER BY (hasToken(body, 'amethyst'), id)` groups the rare matches at the end and deliberately favors skipping. Because the rare body and title matches coincide in this synthetic corpus, both are moved together. The native phrase control compares no secondary index, ordinary text, and experimental positional text using the same `hasPhrase` predicate. Both controls use one million rows and the default 8,192-row granularity.
