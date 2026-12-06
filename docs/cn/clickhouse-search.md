# ClickHouse 26.11 搜索基准

[English](../en/clickhouse-search.md) · 简体中文

本次固定使用截至 2026 年 12 月 5 日选定的官方稳定版 **26.11.11.13**。输入与 PostgreSQL 和 [ClickHouse 25.3.8 实验](clickhouse-25.3.8.md)使用同一份[合成英文技术文档语料](../../postgresql-search/data/documents-1000000.csv.gz)。例如 ID 10,000 的标题是 `postgresrare needleone 10000`，正文以 `amethyst query planner` 结尾。五档实验分别取同一份语料的前 N 行。 [官方发布](https://github.com/ClickHouse/ClickHouse/releases/tag/v26.11.11.13-stable)

## 复现实验

从仓库根目录运行。macOS 上使用 Rancher Desktop 时，选择 Moby 引擎。查询语义、结果校验和计时口径见[实验设计（英文）](../../clickhouse-search/DESIGN-26.11.md)。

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

## 索引与查询示例

基线没有二级跳数索引，保留 MergeTree 按 ID 建立的稀疏主索引。每次只建立一个候选，`MATERIALIZE INDEX` 为现有数据建索引。测试下一个候选前移除当前索引。已弃用的词元和 n-gram Bloom 索引在这里用于升级对照。 [ClickHouse 原生全文索引与 Bloom 对照](https://clickhouse.com/blog/clickhouse-full-text-search-object-storage)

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

正文短语查询沿用旧实验的显式相邻校验，两个版本可以用相同 SQL 比较。原生短语运算符、词干提取和相关性排序不在本次计时矩阵内。

## 词法全文搜索与相关性排序

ClickHouse **26.11.11.13** 的 `text` 是词法全文搜索的倒排索引。它可以用词元或短语找出候选行。**查询需要另行定义相关性分数**。索引没有内置 BM25 或 TF-IDF 排名函数。 [ClickHouse 全文搜索说明](https://clickhouse.com/blog/full-text-search-ga-release)

### ClickHouse 和 PostgreSQL 如何算分

| 步骤 | ClickHouse 26.11.11.13 | PostgreSQL 18.6 |
|---|---|---|
| 匹配 | `hasToken` 等谓词返回是否匹配，`text` 索引加速找出匹配行 | `@@` 返回是否匹配，`tsvector` 上的 GIN 或 GiST 加速查找 |
| 评分 | 原生全文查询没有自带的相关性评分。查询或应用定义 `score`，例如计算匹配词的出现次数 | 数据库提供内置 `ts_rank` 和 `ts_rank_cd`。前者以匹配词频为基础，后者还考虑匹配词之间的距离 |
| 排序 | 显式写 `ORDER BY score DESC` | 显式写 `ORDER BY ts_rank_cd(search_vector, q) DESC`，也可以按 `ts_rank` 的结果排序 |

PostgreSQL 的评分函数属于数据库的全文检索功能，GIN 和 GiST 都不负责按相关性返回行。这里的 ClickHouse 词频示例和 PostgreSQL 内置评分也不是同一个算法。 [PostgreSQL 18 相关性评分](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-RANKING) · [PostgreSQL 排名实验](postgresql-search.md)

### 词元、短语和词干示例

| 能力 | 写法与语义 |
|---|---|
| 单个词元 | `hasToken(body, 'planner')`，匹配完整词元 `planner` |
| 所有或任一词元 | `hasAllTokens(body, ['query', 'planner'])` 要求两个词都出现，`hasAnyTokens` 要求至少一个 |
| 相邻短语 | `hasPhrase(body, 'query planner')` 要求按顺序相邻。启用实验设置并设 `support_phrase_search = 1` 可在索引中保存位置 |
| 英文词干 | 配置 `postprocessor = stem(body, 'en')`，使 `running`、`runs` 和 `run` 归一为同一词干 |
| 相关性排序 | 可先用词元索引过滤，再计算自己的 `score` 并执行 `ORDER BY score DESC` |

[ClickHouse 词元后处理与短语位置文档](https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/textindexes)

下面用同一批数据分别演示匹配和评分。按所有词元查询返回 **1、2**，相邻短语只匹配 **1**。按自定义的 `planner` 出现次数排序则返回 **2、1**，分数为 **2、1**，这里的评分规则是词频。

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

在 26.11.11.13 上验证了上述返回结果，也验证了配置英文词干后，查 `running` 能同时命中 `run`、`running` 和 `runs`。下方性能表没有计入原生短语位置、词干处理或自定义评分的成本。

### `minmax` 和文本搜索如何配合

搜索带时间范围的文本时，可以用 `minmax` 在 `created_at` 上跳过时间窗以外的 granule，再用 `body` 上的 `text` 加速词元条件。下面展示组合查询。为了单独测 `minmax` 的贡献，布局对照只测时间条件。

```sql
SELECT id FROM documents
WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC')
  AND created_at < toDateTime('2020-01-01 00:01:00', 'UTC')
  AND hasToken(body, 'amethyst');
```

补充实验固定同一份百万行语料、26.11.11.13 和每个 granule 8,192 行。有序组按 `id` 排序，本语料的时间随 ID 递增。乱序组按 `(cityHash64(id), id)` 排序，将时间打散。每个 p50 基于 60 次采样。

| 物理布局与时间窗口 | 无二级索引 p50（ms） | `minmax` p50（ms） | `minmax` 读取行数 | 保留 granule |
|---|---:|---:|---:|---:|
| 时间有序，第一个 UTC 分钟 | 1.393 | 0.904 | 8,192 | 1 / 123 |
| 时间有序，前半表时间范围 | 2.395 | 2.104 | 507,904 | 62 / 123 |
| 时间乱序，第一个 UTC 分钟 | 2.450 | 2.084 | 401,408 | 49 / 123 |
| 时间乱序，前半表时间范围 | 3.542 | 3.589 | 1,000,000 | 123 / 123 |

四组基线都读了 100 万行。两种布局的索引均为 1,322 字节，建索引中位数分别为 56.522 和 58.954 ms。第一个分钟位于语料时间范围的边缘，所以乱序后仍能跳过部分 granule。乱序表的宽范围查询没有跳过任何 granule。 [查询与跳读结果](../../clickhouse-search/data/26.11.11.13/minmax-layout-comparison.csv) · [建索引成本](../../clickhouse-search/data/26.11.11.13/minmax-layout-build-costs.csv) · [原始记录](../../clickhouse-search/data/26.11.11.13/minmax-layout-runs.zip)

```sh
for layout in ordered shuffled; do
  python3 clickhouse-search/bench.py --version 26.11.11.13 --rows 1000000 \
    --time-only --layout "$layout" --output "search-results/clickhouse-26.11/minmax-$layout" || break
done
```


## 实测结果

100 万行、表的 granule 为 8,192 行。每格为同一条 SQL 执行 60 次后的 **p50 / p95（ms）**。横线表示该候选未纳入对应查询的对照。

| 查询 | 命中行数 | 无二级索引 | Bloom 对照 | 词元 `text` | 三元组 `text` | `minmax` |
|---|---:|---:|---|---:|---:|---:|
| SKU `SKU-42` | 1 | 3.05 / 4.89 | `bloom_filter` 0.94 / 1.11 | 0.71 / 0.96 | — | — |
| 字段前缀 `postgresrare%` | 100 | 7.21 / 8.72 | `ngrambf_v1` 7.03 / 11.72 | 5.69 / 6.75 | 6.60 / 9.82 | — |
| 词元前缀 `needle` | 210,100 | 11.86 / 12.44 | `ngrambf_v1` 12.06 / 14.09 | 31.94 / 42.32 | 12.14 / 14.58 | — |
| 子串 `%needleone%` | 100 | 4.78 / 5.55 | `ngrambf_v1` 4.95 / 8.53 | 22.64 / 24.18 | 4.65 / 5.79 | — |
| 短子串 `%pg%` | 1,009 | 5.15 / 6.03 | `ngrambf_v1` 6.04 / 10.21 | 5.29 / 6.23 | 5.25 / 9.01 | — |
| 罕见词元 `amethyst` | 100 | 14.02 / 15.81 | `tokenbf_v1` 11.90 / 13.63 | 2.90 / 3.16 | — | — |
| 常见词元 `quartz` | 200,000 | 20.22 / 32.53 | `tokenbf_v1` 16.71 / 21.68 | 2.51 / 3.39 | — | — |
| 相邻短语 `query planner` | 210,100 | 142.09 / 222.20 | `tokenbf_v1` 142.17 / 260.06 | 127.80 / 135.46 | — | — |
| 一分钟时间窗口 | 59 | 1.25 / 1.67 | — | — | — | 0.86 / 1.09 |


查询罕见词 `amethyst` 时，词元 `text` 和 Bloom 都记录读取 811,584 行，但 `text` 只读 **7.3 MB**，Bloom 读 **245.3 MB**，p50 从 **11.90 降到 2.90 ms**。执行计划显示用索引生成的词元过滤器，只投影 `id`。相邻短语还要读正文验证，需单独看成本。

### 建索引成本

以下为百万行、8,192 行粒度下三次建索引的中位数。耗时包含声明索引、同步物化、客户端和等待 mutation。大小包含打包的跳数索引文件以及 `text` 的实际文件。

| 候选索引 | 建索引（ms） | 索引文件（字节） |
|---|---:|---:|
| `sku TYPE bloom_filter(0.01)` | 86.30 | 1,250,862 |
| `sku TYPE text(tokenizer = 'splitByNonAlpha')` | 512.74 | 4,091,872 |
| `title TYPE ngrambf_v1(3, 8192, 3, 0)` | 181.11 | 121,359 |
| `title TYPE text(tokenizer = 'splitByNonAlpha')` | 512.69 | 4,502,553 |
| `title TYPE text(tokenizer = ngrams(3))` | 222.90 | 7,568,637 |
| `body TYPE tokenbf_v1(8192, 3, 0)` | 419.76 | 27,186 |
| `body TYPE text(tokenizer = 'splitByNonAlpha')` | 419.81 | 705,190 |
| `created_at TYPE minmax` | 53.43 | 1,322 |


### 选型结论

- **正文词元搜索。** 高频使用词元过滤时，先测原生词元 `text`。本语料上它与 `tokenbf_v1` 建索引耗时相近，但占空间更多。短语验证和相关性排序要分别测。
- **标题模式。** 根据查询选分词器。词元 `text` 加速了固定前缀 `postgresrare%`，但同一个索引查 `%needleone%` 反而慢得多。在本次布局里，三元组 `text` 对该子串的 p50 与无二级索引接近，成品体积明显大于 n-gram Bloom。短输入或高命中率模式先测收益。
- **SKU 等值。** 建索引时间和空间优先时，先用普通 `bloom_filter`。词元 `text` 读取行数更少，有严格点查延迟要求时可评估是否值得。两者建索引分别为 86.30 ms 和 512.74 ms。
- **时间范围。** 物理顺序与时间相关时用 `minmax`。一分钟窗口实际读取 8,192 行，对照组读取 100 万行。

[跨版本对照](../../clickhouse-search/data/26.11.11.13/version-comparison.csv)核对了 274 个重叠组合的命中数。延迟来自各版本在同一语料上的实际执行，版本间差异也可能来自查询引擎的其他变化。

[五档及粒度对照 CSV](../../clickhouse-search/data/26.11.11.13/query-comparison.csv) · [建索引成本 CSV](../../clickhouse-search/data/26.11.11.13/build-costs.csv) · [原始采样、计划和元数据](../../clickhouse-search/data/26.11.11.13/benchmark-runs.zip)
