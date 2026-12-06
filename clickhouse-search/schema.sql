CREATE TABLE documents (
    id UInt64,
    sku String,
    title String,
    body String,
    created_at DateTime('UTC')
)
ENGINE = MergeTree
ORDER BY id
SETTINGS index_granularity = 8192, index_granularity_bytes = 0;
