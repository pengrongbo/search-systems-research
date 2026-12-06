CREATE EXTENSION pg_trgm;

CREATE TABLE bench_ordered (
    id bigint NOT NULL,
    sku text NOT NULL,
    title text COLLATE "C" NOT NULL,
    body text NOT NULL,
    created_at timestamptz NOT NULL,
    search_vector tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') ||
        setweight(to_tsvector('english', body), 'B')
    ) STORED
);

INSERT INTO bench_ordered (id, sku, title, body, created_at)
SELECT id,
       'SKU-' || id,
       CASE WHEN title_bucket < 1 THEN 'postgresrare'
            WHEN title_bucket < 101 THEN 'postgresmid'
            WHEN title_bucket < 2101 THEN 'postgrescommon'
            ELSE 'document' END || ' ' ||
       CASE WHEN title_bucket < 1 THEN 'needleone '
            WHEN title_bucket < 101 THEN 'needletwo '
            WHEN title_bucket < 2101 THEN 'needlethree '
            ELSE '' END ||
       CASE WHEN id % 991 = 0 THEN 'pg ' ELSE '' END ||
       CASE WHEN id % 997 = 0 THEN 'postgress ' ELSE '' END || id,
       repeat('Storage and memory tuning. ', 1 + (id % 20)::integer) ||
       CASE WHEN body_bucket < 1 THEN ' amethyst query planner'
            WHEN body_bucket < 101 THEN ' cobalt query planner'
            WHEN body_bucket < 2101 THEN ' quartz query planner'
            WHEN body_bucket < 4101 THEN ' query storage memory planner'
            ELSE '' END,
       timestamptz '2020-01-01 00:00:00+00' + id * interval '1 second'
FROM (
    SELECT id, (id * 7919) % 10000 AS title_bucket,
               (id * 3571) % 10000 AS body_bucket
    FROM generate_series(1, :rows::bigint) AS g(id)
) AS source
ORDER BY id;

CREATE TABLE bench_shuffled (LIKE bench_ordered INCLUDING GENERATED);

INSERT INTO bench_shuffled (id, sku, title, body, created_at)
SELECT id, sku, title, body, created_at
FROM bench_ordered
ORDER BY md5(id::text), id;

VACUUM ANALYZE bench_ordered;
VACUUM ANALYZE bench_shuffled;
