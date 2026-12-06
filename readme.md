# Search Systems Research

This repository studies search semantics, indexes, and performance across systems. It uses examples to define expected matches and reproducible benchmarks to compare implementations.

| Topic | English | Chinese |
|---|---|---|
| Search terminology | [Search modes and examples](docs/en/search-types.md) | [Search modes and examples (Chinese)](docs/cn/search-types.md) |
| PostgreSQL | [PostgreSQL 18.6 benchmarks and index selection](docs/en/postgresql-search.md) | [PostgreSQL 18.6 benchmarks and index selection (Chinese)](docs/cn/postgresql-search.md) |
| ClickHouse | [26.11 benchmark](docs/en/clickhouse-search.md) · [25.3.8 benchmark](docs/en/clickhouse-25.3.8.md) | [26.11 benchmark (Chinese)](docs/cn/clickhouse-search.md) · [25.3.8 benchmark (Chinese)](docs/cn/clickhouse-25.3.8.md) |
| Wikipedia follow-up | [Representative text, writes, and cache tests](docs/en/wikipedia-follow-up.md) | [Representative text, writes, and cache tests (Chinese)](docs/cn/wikipedia-follow-up.md) |

The PostgreSQL [experiment design](postgresql-search/DESIGN.md) and scripts live in `postgresql-search/`. Its [benchmark corpus and results](postgresql-search/data/) are stored alongside them. The [ClickHouse 26.11 experiment design](clickhouse-search/DESIGN-26.11.md), scripts, and results live in `clickhouse-search/`. Cross-system comparisons use the same inputs and expected matches, with the version, data layout, query latency, and index costs recorded.
