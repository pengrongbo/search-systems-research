# ClickHouse 25.3.8 搜索基准

[English](../en/clickhouse-25.3.8.md) · 简体中文

原生 `text` 索引见 [26.11.11.13 基准](clickhouse-search.md)。

实验固定使用上游 Docker 镜像 **ClickHouse 25.3.8.23**。输入与 PostgreSQL 使用同一份[合成英文技术文档语料](../../postgresql-search/data/documents-1000000.csv.gz)，规模为 1 万、20 万、50 万、80 万和 100 万行。小档位取前 N 行。例如 ID 10,000 的标题是 `postgresrare needleone 10000`，正文以 `amethyst query planner` 结尾。预期命中、结果校验方法和计时口径见[实验设计（英文）](../../clickhouse-search/DESIGN.md)。

## 复现实验

从仓库根目录运行。macOS 上使用 Rancher Desktop 时，选择 Moby 引擎。

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop

for rows in 10000 200000 500000 800000 1000000; do
  python3 clickhouse-search/bench.py --version 25.3.8.23 --rows "$rows" \
    --output "search-results/clickhouse-25.3.8/$rows" || break
done

python3 clickhouse-search/bench.py --version 25.3.8.23 --rows 1000000 --granularity 1024 \
  --output search-results/clickhouse-25.3.8/1000000-g1024
```

[表结构](../../clickhouse-search/schema.sql)使用按 `id` 排序的 MergeTree。对照组没有**二级跳数索引**，保留 MergeTree 自带的稀疏主索引。主实验固定每个 granule 为 8,192 行，额外用 1,024 行做粒度对照。候选索引在同一张表逐个物化。每条查询分三轮保留共 60 个样本。延迟取单客户端、关闭结果输出时的服务端查询日志。

只需要建索引耗时和物理文件大小时，在同一命令后加 `--build-only`。

用下面的命令重跑百万行对照，包括新增的 SKU 和标题全文索引：

```sh
python3 clickhouse-search/bench.py --version 25.3.8.23 --rows 1000000 --extra-full-text \
  --output search-results/clickhouse-25.3.8/1000000-extra-full-text
```

## 为什么这样设置对照组

无二级索引组在相同的 MergeTree 数据布局上执行同一条 SQL。Bloom filter 对照随谓词选择：SKU 等值用普通 `bloom_filter`，标题模式用 `ngrambf_v1`，正文词元用 `tokenbf_v1`。正文词元与短语查询因此有三组：无二级索引、词元 Bloom filter、实验性 `full_text`。实际读取行数和保留的 granule 用来判断索引是否减少了扫描。

## `text` 索引的版本差异

新版 ClickHouse 提供 `TYPE text(tokenizer = 'splitByNonAlpha')`。在本实验固定的 **25.3.8.23** 镜像中，`TYPE text` 和 `TYPE text(0)` 实测都返回 `Unknown Index type 'text'`。该版本启用 `allow_experimental_full_text_index = 1` 后支持实验性的 `TYPE full_text(0)`，执行计划也证实 `hasToken` 查询用了它。下文实测对应这套实现。新版 `text` 索引在 25.9 进入实验阶段，25.12 进入 Beta，26.2 正式可用于生产。 [ClickHouse 25.12 发布说明](https://clickhouse.com/blog/clickhouse-release-25-12) · [ClickHouse 26.2 发布说明](https://clickhouse.com/blog/clickhouse-release-26-02)

### `text` 索引支持哪些全文查询

**支持。新版 ClickHouse 的 `text` 是用于词法全文搜索的倒排索引**，记录词元到行的映射。用 `hasToken` 查一个词，用 `hasAllTokens` 要求所有指定词都出现，用 `hasAnyTokens` 查任一指定词。 [ClickHouse 全文搜索 GA 说明](https://clickhouse.com/blog/full-text-search-ga-release)

以下示例使用 **26.2 的 `text` 语法**。它查找同时包含 `query` 和 `planner` 的文档，预期返回 ID 1、2。ID 2 的两个词不相邻，但符合 `hasAllTokens` 的匹配规则。

```sql
CREATE TABLE text_search_example (
    id UInt64,
    body String,
    INDEX body_text body TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1
)
ENGINE = MergeTree
ORDER BY id;

INSERT INTO text_search_example VALUES
    (1, 'query planner'),
    (2, 'query storage memory planner'),
    (3, 'query execution');

SELECT id FROM text_search_example
WHERE hasAllTokens(body, ['query', 'planner'])
ORDER BY id;
```

- **相邻短语。** 26.2 可先用多词过滤缩小候选，再单独检查词序和相邻关系。26.4 加入 `hasPhrase`；26.7 引入可选的实验性索引词元位置支持。 [26.2 全文搜索说明](https://clickhouse.com/blog/full-text-search-ga-release) · [26.4 发布演示](https://presentations.clickhouse.com/2026-release-26.4/) · [26.7 发布说明](https://clickhouse.com/blog/clickhouse-release-26-07)
- **词干提取。** 上面的分词器按非字母数字字符切分。26.6 可用显式的词元后处理配置词干提取。 [ClickHouse 功能版本记录](https://clickhouse.com/clickhouse/feature-journey)
- **相关性排序。** 26.2 的 `text` 索引负责筛选匹配行。需要 BM25 或其他相关性评分时，需另外定义评分逻辑。 [ClickHouse 全文搜索 GA 说明](https://clickhouse.com/blog/full-text-search-ga-release)

下文查询和实测数据仍以 **25.3.8.23 的 `full_text(0)`** 为准。

## 查询与索引示例

已装载的表上每次只启用一组候选。`ADD INDEX` 声明索引，`MATERIALIZE INDEX` 为现有数据建立索引。给同一条 `SELECT` 加上 `EXPLAIN indexes = 1` 可以查看保留了多少 granule。

### SKU 等值

同时测命中 1 行和不存在的 SKU，因为 Bloom filter 有机会排除整批数据。

```sql
ALTER TABLE documents ADD INDEX sku_idx sku TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX sku_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents WHERE sku = 'SKU-42';
```

### 标题前缀和子串

第一条查询检查字段开头，第二条匹配任意连续片段，第三条检查**任意词元**的开头。第三条的子串条件为 n-gram 索引提供必要的预过滤条件，最终命中由词元前缀判断。

```sql
ALTER TABLE documents ADD INDEX title_idx title TYPE ngrambf_v1(3, 8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX title_idx SETTINGS mutations_sync = 2;

SELECT id FROM documents WHERE title LIKE 'postgresrare%';
SELECT id FROM documents WHERE title LIKE '%needleone%';
SELECT id FROM documents
WHERE title LIKE '%needle%'
  AND arrayExists(word -> startsWith(word, 'needle'), splitByNonAlpha(title));
```

### 正文词元和相邻短语

用这个具体版本支持的实验性全文跳数索引和词元 Bloom filter 对照。每轮只执行其中一条 `ADD INDEX`。第二个查询用词元数组判断相邻关系。这些查询按词元匹配，未应用 PostgreSQL 的词干提取或相关性排序。

```sql
SET allow_experimental_full_text_index = 1;
ALTER TABLE documents ADD INDEX body_idx body TYPE full_text(0) GRANULARITY 1;
-- Alternative: ALTER TABLE documents ADD INDEX body_idx body TYPE tokenbf_v1(8192, 3, 0) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX body_idx SETTINGS mutations_sync = 2;

SELECT id FROM documents WHERE hasToken(body, 'amethyst');
SELECT id FROM documents
WHERE hasToken(body, 'query')
  AND hasToken(body, 'planner')
  AND hasSubstr(splitByNonAlpha(body), ['query', 'planner']);
```

### SKU 与标题的全文候选

启用实验开关后，每次只物化一个候选索引，执行上面完全相同的 SKU 或标题查询。

```sql
SET allow_experimental_full_text_index = 1;
ALTER TABLE documents ADD INDEX sku_ft sku TYPE full_text(0) GRANULARITY 1;
-- Title token alternative: ALTER TABLE documents ADD INDEX title_ft title TYPE full_text(0) GRANULARITY 1;
-- Title trigram alternative: ALTER TABLE documents ADD INDEX title_ft3 title TYPE full_text(3) GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX sku_ft SETTINGS mutations_sync = 2;
```

测试标题候选时，物化命令中的索引名与对应的声明一致。

### 时间范围

语料时间随 ID 递增，每个 granule 的最小和最大时间可以排除窗口以外的整批数据。

```sql
ALTER TABLE documents ADD INDEX time_idx created_at TYPE minmax GRANULARITY 1;
ALTER TABLE documents MATERIALIZE INDEX time_idx SETTINGS mutations_sync = 2;
SELECT id FROM documents
WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC')
  AND created_at < toDateTime('2020-01-01 00:01:00', 'UTC');
```

## 实测结果

百万行扩展复测，每个 granule 8,192 行。每格为相同 SQL 的 **p50 / p95（ms）**，每组 60 个样本。两列全文索引均为 25.3.8.23 的实验实现，索引建在该行实际查询的列上。

| 查询 | 命中行数 | 无二级索引 | Bloom 索引（p50 / p95） | `full_text(0)` | `full_text(3)` | `minmax` |
|---|---:|---:|---|---:|---:|---:|
| SKU `SKU-42` | 1 | 5.32 / 7.44 | `bloom_filter` 0.87 / 0.96 | 0.62 / 0.71 | — | — |
| 不存在的 SKU `absent` | 0 | 5.75 / 7.84 | `bloom_filter` 0.66 / 0.73 | 0.36 / 0.46 | — | — |
| 字段前缀 `postgresrare%` | 100 | 10.02 / 12.34 | `ngrambf_v1` 8.32 / 10.25 | 9.68 / 10.71 | 7.65 / 10.43 | — |
| 词元前缀 `needle` | 210,100 | 16.98 / 19.10 | `ngrambf_v1` 16.65 / 18.66 | 16.73 / 19.20 | 16.91 / 21.75 | — |
| 子串 `%needleone%` | 100 | 9.17 / 10.99 | `ngrambf_v1` 8.22 / 9.94 | 9.61 / 11.05 | 8.06 / 14.00 | — |
| 短子串 `%pg%` | 1,009 | 15.07 / 18.15 | `ngrambf_v1` 14.89 / 16.92 | 15.40 / 16.81 | 14.54 / 19.02 | — |
| 罕见词元 `amethyst` | 100 | 31.52 / 33.99 | `tokenbf_v1` 26.12 / 29.91 | 25.79 / 28.87 | — | — |
| 常见词元 `quartz` | 200,000 | 35.12 / 38.92 | `tokenbf_v1` 35.22 / 39.12 | 35.39 / 37.47 | — | — |
| 相邻短语 `query planner` | 210,100 | 172.13 / 197.20 | `tokenbf_v1` 171.63 / 197.50 | 169.55 / 180.61 | — | — |
| 一分钟时间窗口 | 59 | 1.40 / 1.66 | — | 不支持 | 不支持 | 0.66 / 0.79 |


横线表示该组合未纳入对照。直接在 `created_at DateTime('UTC')` 上创建两种实验性全文索引都被拒绝。时间范围使用 `minmax`，等值用的 Bloom 对照未纳入这个范围查询。 [DateTime 探针原始报错](../../clickhouse-search/data/expanded-full-text-runs.zip)

### 建索引成本

同一百万行表上各建三次，表中为中位数。计时包含 `ADD INDEX`、同步 `MATERIALIZE INDEX`、客户端开销和等待 mutation。大小按实际文件计，包含全文字典和倒排列表。无二级索引组的二级索引创建耗时和大小均为零。

| 列与索引 | 建索引（ms） | 索引文件（字节） |
|---|---:|---:|
| `sku TYPE bloom_filter(0.01)` | 80.09 | 1,255,798 |
| `sku TYPE full_text(0)` | 458.69 | 3,985,799 |
| `title TYPE ngrambf_v1(3, 8192, 3, 0)` | 195.66 | 125,067 |
| `title TYPE full_text(0)` | 457.84 | 4,031,367 |
| `title TYPE full_text(3)` | 586.09 | 3,689,835 |
| `body TYPE tokenbf_v1(8192, 3, 0)` | 465.32 | 23,410 |
| `body TYPE full_text(0)` | 802.28 | 36,246 |
| `created_at TYPE minmax` | 49.23 | 1,227 |


### 什么情况下加什么索引

| 负载 | 根据本次语料给出的建议 |
|---|---|
| SKU 精确查找 | 优先考虑普通 `bloom_filter`。查 `SKU-42` 时它读 25,152 行，`full_text(0)` 则读 8,192 行。后者把 p50 从 0.87 ms 降到 0.62 ms，但建索引从 80 ms 增到 459 ms，空间约为 3.2 倍。读多、且对点查延迟有严格要求时，再实测权衡。 |
| 命中较少的标题前缀或子串 | 索引空间优先时比较 `ngrambf_v1`。罕见前缀和子串下，它和 `full_text(3)` 都读了 811,584 行。`full_text(3)` 的 p50 略低，但罕见子串 p95 从 9.94 ms 增到 14.00 ms，索引从 125,067 增到 3,689,835 字节。标题 `full_text(0)` 组读取了整张表。 |
| 很短的子串或命中很多行的词元前缀 | 保留无二级索引对照。`%pg%` 和 `needle` 词元前缀的所有标题索引组都读了 100 万行。 |
| 命中较少的正文词元及相邻短语 | 先测 `tokenbf_v1` 能否缩小候选。罕见词 `amethyst` 下，两种正文索引都读 811,584 行，p50 都约 26 ms。词元 Bloom 建得更快、体积也更小。前次 1,024 行粒度对照中，两者都只读了 101,952 行。常见词元和短语仍读取整张表，选型同时看命中量和命中行在 granule 中的分布。 |
| 时间与物理顺序相关的范围查询 | 用 `minmax`。本实验一分钟窗口只读 8,192 行，索引约 49 ms 建成。 |

在 1,024 行 granule 下，下表各索引均读取 101,952 行，命中 100 行。数据来自按 ID 排序的 25.3.8.23 实验。成簇对照的实测版本为 26.11.11.13。 [旧版原始数据](../../clickhouse-search/data/query-comparison.csv) · [新版成簇对照](clickhouse-search.md)

| 查询与索引 | 无二级索引 p50 / p95（ms） | 候选索引 p50 / p95（ms） |
|---|---:|---:|
| `postgresrare%` · `ngrambf_v1` | 9.45 / 11.62 | 7.10 / 7.45 |
| `%needleone%` · `ngrambf_v1` | 9.62 / 11.93 | 7.09 / 8.48 |
| `amethyst` · `tokenbf_v1` | 33.30 / 41.95 | 11.26 / 12.08 |
| `amethyst` · `full_text` | 33.30 / 41.95 | 10.57 / 11.54 |

[扩展复测 p50、p95 和读取行数](../../clickhouse-search/data/expanded-full-text-comparison.csv) · [扩展复测建索引成本](../../clickhouse-search/data/expanded-full-text-build-costs.csv) · [扩展复测原始采样、计划和 DateTime 探针](../../clickhouse-search/data/expanded-full-text-runs.zip)

[前次五档及粒度对照](../../clickhouse-search/data/query-comparison.csv) · [前次建索引成本](../../clickhouse-search/data/build-costs.csv) · [前次分档原始记录](../../clickhouse-search/data/benchmark-runs.zip)。前次五档各与 PostgreSQL 核对了 14 个重叠查询的命中数。两套实验的计时口径和文本归一化方式不同。
