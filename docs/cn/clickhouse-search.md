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

容器配额为 2 CPU、4 GiB 内存，查询设置 `max_threads=2`。每张实验表合并为一个活动 part，granule 按固定行数切分，关闭按字节自适应。

## 性能推荐速查表

100 万行合成语料，8,192 行 granule。每行的各组使用同一 SQL，耗时为服务端 p50（ms）。无二级索引组保留 MergeTree 稀疏主索引。短语行取自独立的原生 `hasPhrase` 实验。建索引和查询 SQL 见下方示例。

| 场景和实测输入 | 无二级索引 | 候选索引实测&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | 推荐及适用条件 |
|---|---:|---|---|
| SKU 等值 `SKU-42` | 3.05 | `bloom_filter` 0.94<br>词元 `text` 0.71 | 优先比较 `bloom_filter`，建索引更轻。 |
| 字段前缀 `LIKE 'postgresrare%'` | 7.21 | `ngrambf_v1` 7.03<br>词元 `text` 5.69<br>三元组 `text` 6.60 | 先测实际匹配分布与读量。本例差距小。 |
| 词元前缀 `needle` | 11.86 | `ngrambf_v1` 12.06<br>词元 `text` 31.94<br>三元组 `text` 12.14 | 本例从无二级索引开始。 |
| 包含 `LIKE '%needleone%'` | 4.78 | `ngrambf_v1` 4.95<br>词元 `text` 22.64<br>三元组 `text` 4.65 | 按查询验证三元组 Bloom 或 `text` 的体积和收益。 |
| 短子串 `LIKE '%pg%'` | 5.15 | `ngrambf_v1` 6.04<br>词元 `text` 5.29<br>三元组 `text` 5.25 | 本例从无二级索引开始，三元组无法缩小候选。 |
| 罕见词元 `amethyst` | 14.02 | `tokenbf_v1` 11.90<br>词元 `text` 2.90 | 只返回 ID 时优先比较词元 `text`。 |
| 常见词元 `quartz` | 20.22 | `tokenbf_v1` 16.71<br>词元 `text` 2.51 | 只返回 ID 时优先比较词元 `text`。 |
| 原生短语 `hasPhrase(body, 'query planner')` | 51.65 | 无位置 `text` 52.71<br>位置 `text` 2.94 | 短语频繁时试实验性位置索引，并计入写入和空间。 |
| 一分钟时间窗口 | 1.25 | `minmax` 0.86 | 物理顺序与时间相关时，评估 `minmax`。 |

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

主表的正文短语查询沿用旧实验的显式相邻校验，以保持跨版本 SQL 一致。下方另测原生 `hasPhrase` 和位置索引；词干处理与排名未计时。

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

### 返回正文列的对照

同一份 100 万行合成语料上，保持 `hasToken` 谓词不变，对照 `SELECT id` 与 `SELECT id, body`。每格为 60 个样本的服务端 p50（ms）。`FORMAT Null` 关闭结果输出，耗时不含网络传输和客户端解码。

| 词元 | 投影 | 无二级索引 | 词元 Bloom | 词元 `text` |
|---|---|---:|---:|---:|
| `amethyst` | `id` | 14.20 | 12.50 | 2.06 |
| `amethyst` | `id, body` | 13.78 | 11.99 | 11.44 |
| `quartz` | `id` | 16.09 | 17.27 | 2.68 |
| `quartz` | `id, body` | 18.17 | 18.55 | 10.94 |

返回正文后，两条查询中词元 `text` 的优势都缩小。查 `amethyst` 时，词元 `text` 的 p50 从 2.06 ms 增至 11.44 ms，报告的读取量从 7.30 MB 增至 161.21 MB。这组沿用按 ID 排序、命中分散的合成布局，投影正文前后都记录读取 811,584 行。成簇对照只返回 ID，返回正文时能减少多少读取尚未实测。查 `quartz` 并返回正文时，词元 `text` 仍有收益，p50 为 10.94 ms，无二级索引为 18.17 ms。选型时应采用应用实际请求的列。 [汇总 CSV](../../clickhouse-search/data/26.11.11.13/body-projection.csv) · [原始采样和计划](../../clickhouse-search/data/26.11.11.13/body-projection-runs.zip)

```sh
python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity body --output search-results/ch-body-projection
```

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


### 规模、分布与 granule 粒度的敏感性

原布局每隔 10,000 个 ID 有一条罕见命中。每个 granule 8,192 行时，100 条命中落在 123 个 granule 中的 100 个，留给索引的跳读空间本身就小。下面分别控制 granule 大小和物理分布。

| 行数 | 罕见词 Bloom p50（ms） | 罕见词原生 text p50（ms） |
|---:|---:|---:|
| 10,000 | 0.53 | 0.50 |
| 200,000 | 4.87 | 1.03 |
| 500,000 | 7.68 | 1.53 |
| 800,000 | 10.39 | 2.04 |
| 1,000,000 | 11.90 | 2.90 |

| 查询和索引 | 8,192 粒度 p50 / p95（ms） | 读取行数 | 1,024 粒度 p50 / p95（ms） | 读取行数 |
|---|---:|---:|---:|---:|
| 正文罕见词 · 词元 Bloom | 11.90 / 13.63 | 811,584 | 4.65 / 8.82 | 101,952 |
| 正文罕见词 · 词元 text | 2.90 / 3.16 | 811,584 | 1.84 / 2.99 | 101,952 |
| 标题罕见子串 · 三元组 Bloom | 4.95 / 8.53 | 811,584 | 4.00 / 6.21 | 101,952 |

成簇实验继续使用相同的行、相同命中集合和 8,192 行 granule，有序组按 ID，成簇组先按罕见词是否存在排序，再按 ID 排序。这份语料中罕见标题子串和正文词恰好命中相同的 100 行，因此两类命中都被移到末尾一个未填满的 granule。该布局是特意构造的有利条件。排序也会改变压缩，读取行数更能直接解释跳读差异。

| 查询和索引 | 均匀分布 p50 / p95（ms） | 读取行数 | 成簇分布 p50 / p95（ms） | 读取行数 |
|---|---:|---:|---:|---:|
| 正文罕见词 · 词元 Bloom | 13.12 / 15.77 | 811,584 | 0.69 / 2.61 | 576 |
| 正文罕见词 · 词元 text | 2.01 / 2.92 | 811,584 | 0.54 / 0.75 | 576 |
| 标题罕见子串 · 三元组 Bloom | 5.55 / 7.51 | 811,584 | 0.68 / 0.89 | 576 |

词元 `text` 查 `%needleone%` 的计划生成了索引 LIKE 过滤器，同时保留 100/123 个 granule。新版可通过扫倒排词典求值子串模式，而本语料每个标题还含 ID 词元。该路径约 23 ms，零二级索引约 5 ms。计划能确认访问路径，本实验没有把词典遍历单独计时，不能认定它是唯一原因。

按 ID 排序的 `amethyst` 查询在主矩阵和独立分布对照中均读取 811,584 行。两批的词元 `text` p50 分别为 2.90 和 2.01 ms，词元 Bloom 分别为 11.90 和 13.12 ms。两批的读取字节也一致，实验没有单独定位延迟差异的原因。因此，成簇实验优先用读取行数解释跳读。对前缀等接近的耗时，查看同一批次的重复轮次和配对区间，避免从跨批次的 p50 差值推断固定阈值。 [主矩阵 CSV](../../clickhouse-search/data/26.11.11.13/query-comparison.csv) · [分布对照 CSV](../../clickhouse-search/data/26.11.11.13/sensitivity-comparison.csv) · [标题配对轮次](wikipedia-follow-up.md#标题索引配对轮次)

### 原生短语与位置索引成本

两张短语表的谓词不同。主矩阵用 `hasToken` 加 `hasSubstr(splitByNonAlpha(...))`，`query planner` 的无二级索引 p50 为 142.09 ms。下表各组统一用 `hasPhrase`，对应基线为 51.65 ms。索引延迟在同一张表内比较。原生 `query planner` 的无位置 `text` 组 p95 为 104.32 ms，p50 为 52.71 ms。

上方沿用旧版 SQL 的短语耗时仍对应回正文检查相邻词元的写法。下面的数字专门衡量原生短语和位置索引。
三组使用相同 SQL `hasPhrase(body, ...)`，比较无二级索引、无位置的 `text` 和开启实验性 `support_phrase_search=1` 的 `text`。带位置组的计划显示用索引生成的 `hasPhrase` 过滤器。

| 短语 | 命中行数 | 无二级索引 p50 / p95（ms） | text 无位置 | text 带位置 |
|---|---:|---:|---:|---:|
| `amethyst query planner` | 100 | 50.25 / 60.05 | 7.16 / 8.07 | 2.88 / 4.09 |
| `query planner` | 210,100 | 51.65 / 55.49 | 52.71 / 104.32 | 2.94 / 4.00 |

原生短语实验的三次建索引耗时与成品大小中位数：

| 索引 | 建索引（ms） | 成品字节 |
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

[敏感性结果 CSV](../../clickhouse-search/data/26.11.11.13/sensitivity-comparison.csv) · [建索引成本](../../clickhouse-search/data/26.11.11.13/sensitivity-build-costs.csv) · [原始采样及计划](../../clickhouse-search/data/26.11.11.13/sensitivity-runs.zip)

**适用边界。** 索引大小反映这份高度重复的语料。换词表会改变每个 granule 的 Bloom 占用率和压缩率，也会改变 `text` 的词典和倒排列表。补测用英文维基百科测量构建和批量插入成本，并报告标题查询配对轮次的区间。缓存对照采用数据库重启和来宾系统文件页缓存回收请求。ClickHouse 的受限内存读组还禁用了 swap、暂停目标表合并，并使用一个查询线程和较小的读取块。与两线程的 20,000 篇实验相比，延迟差同时包含规模和配置的变化，选型时应比较组内各索引。 [补测方法与结果](wikipedia-follow-up.md)

### 选型结论

- **正文词元搜索。** 频繁按词元过滤且只返回 ID 时，先测原生词元 `text`。返回正文时，用实际投影重新对照。跳读收益取决于命中集中在多少个 granule。空间和写入成本优先时，比较 `tokenbf_v1`，并用实际查询检查能跳过多少 granule。
- **正文相邻短语。** 在 ClickHouse 26.11.11.13 上，频繁执行原生 `hasPhrase` 时，比较开启实验性 `support_phrase_search` 的 `text`、无位置 `text` 和 Bloom。在 456,867 篇英文维基文章上，常见短语的重复查询 p50 分别为 **18 ms、3,971 ms、4,473 ms**，无二级索引为 **4,057 ms**。在单独的 20,000 篇成本测试中，位置索引占 **28.18 MiB**，无位置索引占 **8.33 MiB**。每千篇插入 p50 从无二级索引的 **72 ms** 增至位置索引的 **171 ms**。短语查询频繁且收益覆盖写入和空间成本时再启用。相关性排名单独评估。 [真实语料对照](wikipedia-follow-up.md)
- **Bloom 大小与正文返回。** 在 456,867 篇维基文章上，`tokenbf_v1` 从 8 KiB 增至 128 KiB 后，零命中探测从读 435,303 行降到 10,801 行。常见词仍读全表。原生短语用位置索引只返回 ID 为 12.52 ms，返回 ID 和正文为 310.65 ms，后者的无二级索引基线为 1,920.64 ms。 [Bloom 与正文投影对照](wikipedia-follow-up.md#bloom-大小与原生短语投影)
- **标题模式。** 根据查询选分词器。固定前缀 `postgresrare%` 的词元 `text` 组 p50 略低，现有轮次不足以把这点差距推广成选型结论。同一个索引查 `%needleone%` 则慢得多。在本次布局里，三元组 `text` 对该子串的 p50 与无二级索引接近，成品体积明显大于 n-gram Bloom。12 轮配对补测中，三元组 `text` 相对 n-gram Bloom 的 p50 比值在这个前缀为 0.845，子串为 0.929。选型时还要看体积和生产查询的命中分布。 [配对对照](wikipedia-follow-up.md)
- **SKU 等值。** 建索引时间和空间优先时，先用普通 `bloom_filter`。词元 `text` 读取行数更少，有严格点查延迟要求时可评估是否值得。两者建索引分别为 86.30 ms 和 512.74 ms。
- **时间范围。** 物理顺序与时间相关时用 `minmax`。一分钟窗口实际读取 8,192 行，对照组读取 100 万行。

[跨版本对照](../../clickhouse-search/data/26.11.11.13/version-comparison.csv)核对了 274 个重叠组合的命中数。延迟来自各版本在同一语料上的实际执行，版本间差异也可能来自查询引擎的其他变化。

[五档及粒度对照 CSV](../../clickhouse-search/data/26.11.11.13/query-comparison.csv) · [建索引成本 CSV](../../clickhouse-search/data/26.11.11.13/build-costs.csv) · [原始采样、计划和元数据](../../clickhouse-search/data/26.11.11.13/benchmark-runs.zip)

[英文维基百科语料与写入成本补测](wikipedia-follow-up.md)。
