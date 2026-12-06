# Search Index Benchmark Design

## Dataset

The benchmark uses a synthetic English technical-document catalog at five sizes: 10,000, 200,000, 500,000, 800,000, and 1,000,000 rows. Each size uses the same generation rules and a prefix of the same generated rows. All index groups for a given layout use the same table.

| Column | Data |
|---|---|
| `id bigint`, `sku text` | IDs run from 1 to N. A SKU consists of `SKU-` followed by the ID, for example `SKU-42`. Values are distinct by construction. The zero-index group has no primary key or unique constraint. |
| `title text` | Titles start with `document`, `postgresrare`, `postgresmid`, or `postgrescommon`. The latter three groups contain `needleone`, `needletwo`, and `needlethree` respectively, at 0.01%, 1%, and 20%. Every 991st row adds `pg`, every 997th adds the spelling variant `postgress`, and every title ends in its ID. |
| `body text` | Repeats `Storage and memory tuning.` 1–20 times. Deterministic buckets append `amethyst query planner` (0.01%), `cobalt query planner` (1%), or `quartz query planner` (20%). Another 20% append `query storage memory planner` to test term adjacency. |
| `created_at timestamptz` | One second per ID from 2020-01-01 00:00:00 UTC. The same data is loaded in timestamp order and in hash-of-ID order for BRIN comparisons. |
| `search_vector tsvector` | Stored generated vector using the `english` configuration, with weight A for the title and B for the body. Every full-text group, including the zero-index group, uses the same vector. |

Title and body buckets use `(id * 7919) % 10000` and `(id * 3571) % 10000`. Each complete 10,000-row block therefore contains one `amethyst` document and 2,101 documents with the adjacent phrase `query planner`. The [data generator](setup.sql) produces the following examples. The body column shows excerpts.

| ID | SKU | Title | Body excerpt |
|---:|---|---|---|
| 1 | `SKU-1` | `document 1` | `query storage memory planner` |
| 42 | `SKU-42` | `document 42` | `Storage and memory tuning.` repeated 3 times |
| 997 | `SKU-997` | `document postgress 997` | `quartz query planner` |
| 10,000 | `SKU-10000` | `postgresrare needleone 10000` | `Storage and memory tuning. amethyst query planner` |

## Query cases

The clauses below apply to `SELECT id FROM bench_ordered`. The similarity query also returns distance. In full-text examples, `q` comes from `websearch_to_tsquery('english', input)`. The date range and latest-document queries also run on the shuffled layout.

| Scenario | Input and SQL | Expected matches and purpose |
|---|---|---|
| Exact SKU | `WHERE sku = 'SKU-42'` | Returns only ID 42. A separate `absent` case tests a lookup with zero matches. |
| Title prefix | `WHERE title LIKE 'postgresrare%'` | Matches ID 10,000 only if the input is at the beginning of the title. The suite also tests 1%, 20%, and zero-hit prefixes. |
| Title substring | `WHERE title ILIKE '%needleone%'` | Matches ID 10,000 with the input inside its title. The suite also tests common strings, zero hits, and short input `%pg%`. |
| 10 closest titles | `ORDER BY title <-> 'postgress' LIMIT 10` | Returns the 10 smallest distances. Titles containing `postgress` are examples of candidates. Equal-distance rows may swap places. |
| Full-text term | `WHERE search_vector @@ q` with `amethyst` | Matches ID 10,000 and one row per 10,000. Other cases use `cobalt`, `quartz`, and a zero-hit term. |
| Full-text phrase | Same `@@` predicate with `"query planner"` or `"amethyst query planner"` | ID 10,000 matches both, ID 997 matches the first, and ID 1 matches neither. These test adjacent phrases at 21.01% and 0.01% selectivity. |
| Top 20 by relevance | `WHERE search_vector @@ q ORDER BY ts_rank_cd(search_vector, q) DESC, id LIMIT 20` with `quartz` | At one million rows, scores 200,000 matches and returns 20. ID breaks score ties. |
| Date range | `WHERE created_at >= '2020-01-01 00:00:00+00' AND created_at < '2020-01-01 00:01:00+00'` | Returns IDs 1–59. A wider range covers roughly half the table to test the effect of range width and physical layout. |
| Latest 20 | `ORDER BY created_at DESC LIMIT 20` | Returns IDs 1,000,000 through 999,981 at one million rows. |

The dataset controls term frequency and adjacency. Documents are short and repetitive, and the test terms occur in the body. The benchmark isolates matching and ranking costs. Relevance quality, tokenization on real corpora, Chinese-language performance, and production latency require separate evaluation. The execution plans store the full SQL for each case.

## Build-cost measurement

Each round executes ordinary `CREATE INDEX` on the same table, one index at a time. Record server-side DDL time, final index size, and the change in WAL insert position during the build. DDL time excludes client startup and commit. The WAL interval comes from an isolated container and can include background records. The generated column is already populated, so the build omits tokenization, generated-column backfill, and concurrent production writes. Build order is randomized, and three rounds provide the median and range. Ordinary builds block table writes. Measure `CREATE INDEX CONCURRENTLY` separately.

## Index examples

Each statement illustrates a candidate for a different workload. The benchmark builds them individually.

```sql
CREATE INDEX docs_sku_btree ON docs (sku);
CREATE INDEX docs_title_prefix ON docs (title text_pattern_ops);

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX docs_title_contains ON docs USING gin (title gin_trgm_ops);
CREATE INDEX docs_title_nearest ON docs USING gist (title gist_trgm_ops);

-- Choose between full-text candidates using the workload results.
CREATE INDEX docs_fts_gin ON docs USING gin (search_vector);
CREATE INDEX docs_fts_gist ON docs USING gist (search_vector);

CREATE INDEX docs_created_btree ON docs (created_at);
CREATE INDEX docs_created_brin ON docs USING brin (created_at);
```

Use the same `english` configuration for the search query and the stored vector.

```sql
SELECT id
FROM docs
WHERE search_vector @@ websearch_to_tsquery('english', '"query planner"');
```

- Start with B-tree for SKUs, anchored prefixes, narrow date ranges, and latest records. The benchmark's `C` collation supports anchored prefix scans with an ordinary B-tree. Compare `text_pattern_ops` under other collations.
- For arbitrary substrings, try `pg_trgm` with GIN. For top-K distance ordering, use GiST. Evaluate short inputs separately.
- For term-driven full-text search, start with `tsvector` and GIN. When comparing GiST, measure build time, size, and candidate rechecks on the same queries. GiST signatures can introduce false positives. GIN filters by lexeme and still needs to verify positions for phrases. Include a sequential-scan baseline for broad matches and relevance ranking.
- Evaluate BRIN for very large tables loaded in roughly chronological order. Start with B-tree for narrow windows or time-ordered top-K queries, and test BRIN with the table's actual layout.

See the [benchmark guide](../docs/en/postgresql-search.md) for the complete matrix and full-text-only commands.
