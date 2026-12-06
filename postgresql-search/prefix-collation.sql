\set ON_ERROR_STOP on
-- Run after setup.sql. This probe compares plans, not latency distributions.
BEGIN;
CREATE TEMP TABLE prefix_probe (
    id bigint NOT NULL,
    title_c text COLLATE "C" NOT NULL,
    title_icu text COLLATE "en-US-x-icu" NOT NULL
);
INSERT INTO prefix_probe SELECT id, title, title FROM bench_ordered ORDER BY id;
ANALYZE prefix_probe;

\echo 'C collation, ordinary B-tree'
CREATE INDEX prefix_c_btree ON prefix_probe (title_c);
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)
SELECT id FROM prefix_probe WHERE title_c LIKE 'postgresrare%';

\echo 'Deterministic en-US ICU collation, ordinary B-tree'
CREATE INDEX prefix_icu_btree ON prefix_probe (title_icu);
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)
SELECT id FROM prefix_probe WHERE title_icu LIKE 'postgresrare%';

\echo 'Deterministic en-US ICU collation, text_pattern_ops'
DROP INDEX prefix_icu_btree;
CREATE INDEX prefix_icu_pattern ON prefix_probe (title_icu text_pattern_ops);
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)
SELECT id FROM prefix_probe WHERE title_icu LIKE 'postgresrare%';
ROLLBACK;
