# PostgreSQL 18.6 搜索索引基准

[English](../en/postgresql-search.md) · 简体中文

先读[实验设计（英文）](../../postgresql-search/DESIGN.md)，其中有具体的样例行、SQL 和索引用法。

需要 Docker Engine 和 Python 3。macOS 上可使用 Rancher Desktop，选择 **Moby (dockerd)** 并关闭 Kubernetes。从仓库根目录运行。

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop
docker info

# 验证协议与输出。小样本延迟仅用于试跑。
python3 postgresql-search/bench.py --rows 10000 --rounds 2 --repeats 2 --warmups 1 \
  --writes --output search-results/protocol-4/smoke

# 五档正式测量。默认 3 轮，每轮每查询预热 3 次、测量 20 次。
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --rows "$rows" \
    --output "search-results/protocol-4/$rows" || break
done
```

只测全文关键词、短语和相关性，并保留建索引成本：

```sh
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --fts-only --rows "$rows" \
    --output "search-results/fts-build/$rows" || break
done
```

只测各候选索引的创建成本，每个索引独立建三次：

```sh
for rows in 10000 200000 500000 800000 1000000; do
  python3 postgresql-search/bench.py --build-only --rows "$rows" \
    --output "search-results/all-build-costs/$rows" || break
done
```

## 数据、对照和环境

- 官方镜像 `postgres:18.6`，脚本校验服务端版本。每档启用独立的临时容器，无发布端口；配额固定为 2 CPU、4 GiB 内存、512 MiB 共享内存。固定 PostgreSQL 的缓冲区和缓存估计，关闭 JIT 与 autovacuum，读阶段统一手动 `VACUUM ANALYZE`。比较不同机器时须核对镜像 digest、架构和配置。
- 两张表包含相同的 ID、SKU、标题、正文、时间和已存储的英文全文向量，分别按时间、有意打乱的顺序装载。对照通过系统目录验证索引数为零。候选组同一时间只建一个待测索引；保留优化器实际选择的计划。
- 查询覆盖 SKU 精确匹配、B-tree 前缀、三元组子串和相似度 Top 10、全文词与短语、相关性 Top 20、时间范围及最近 20 条。常见词对应约 20% 的合成文档；`%pg%` 覆盖无法提取三元组的短子串。合成数据含周期性词频与重复文本，结果适用于这组分布，不能外推生产数据的绝对延迟。

## 索引选型，用同一条 SQL 对照

以下耗时是 PostgreSQL 18.6 在 **100 万行、有序装载**时测得的服务端 p50，单位为 **ms**。每次只建一项候选索引，查询和参数保持一致。示例表由 [setup.sql](../../postgresql-search/setup.sql) 创建。复现时先从零索引运行查询，再选择一条 `CREATE INDEX` 重跑；给 `SELECT` 加上 `EXPLAIN (ANALYZE, BUFFERS)` 可确认执行计划。标题三元组索引需要 `pg_trgm`，造数脚本已启用。

### 性能推荐速查表

先用下表看选型和实测差距，再到对应场景复制建索引和查询 SQL。各列均为同一查询的 p50，单位 ms。

| 场景和实测输入 | 零索引 | 普通 B-tree | 其他候选实测 | 推荐及适用条件 |
|---|---:|---:|---|---|
| SKU 等值 `SKU-42` | 57.070 | 0.007 | Hash 0.003 | 默认 B-tree，可支持唯一约束和范围查询；纯等值可比较 Hash |
| 固定前缀 `LIKE 'postgresrare%'` | 61.855 | 0.034 | B-tree `text_pattern_ops` 0.038；GIN trigram 2.970 | 本表为 `C` 排序规则，普通 B-tree 可用；确定性非 `C` 排序规则应评估 `text_pattern_ops` |
| 任意位置包含 `ILIKE '%needleone%'` | 107.539 | 117.020 | GIN trigram 1.489；GiST trigram 6.340 | 有可提取三元组时可评估 GIN；`'%pg%'` 无法靠它缩小候选 |
| 拼写相似 Top 10，`postgress` | 627.190 | 632.477 | GiST trigram 89.364 | 用 GiST trigram 支持按距离取 Top K |
| 全文罕见词 `amethyst` | 64.196 | 64.880 | GIN 0.038；GiST 2.426 | `tsvector` + GIN |
| 全文罕见短语 `"amethyst query planner"` | 68.698 | 68.704 | GIN 1.196；GiST 3.317 | 从 `tsvector` + GIN 开始，检查位置复查成本 |
| 全文常见短语 `"query planner"` | 116.168 | 115.327 | GIN 193.154；GiST 119.166 | 该合成场景下，GIN 在 4 和 64 MiB `work_mem` 都较慢，保留顺序扫描对照 |
| 常见词 `quartz` 相关性 Top 20 | 94.221 | 94.252 | GIN 154.631；GiST 96.855 | 比较完整排名查询；约 20 万候选的算分成本仍在 |
| 第一个 UTC 分钟，59 行 | 68.436 | 0.009 | BRIN 0.162 | 窄范围优先 B-tree；大表物理顺序与时间相关时可评估更小的 BRIN |
| 最新 20 条 | 90.585 | 0.006 | — | 用时间 B-tree 倒序扫描 |

短语选型先看位图索引给出的候选行占比、回表访问的堆页数、位置复查，以及读取全文向量的成本。合成组的 GIN 候选占全表约 41%，最终命中约 21%。正文长度和向量存储方式都可能影响成本，两份语料的对照没有单独测量文档长度或 TOAST 的影响。合成语料的 `query planner` 命中约 21%，GIN 为 193.15 ms，零索引为 116.17 ms。英文维基的 `united states` 同样命中约 21%，GIN 为 24.09 ms，零索引为 51.77 ms。英文长正文短语查询频繁时，从 GIN 开始，同时保留顺序扫描对照。每千篇插入的 p50 为零索引 430 ms、GiST 455 ms、GIN 681 ms。若建索引时间和体积是主要约束，可对照 GiST，但也要核对查询计划和复查成本。需要相关性 Top K 时，单独测完整排序查询。 [真实语料读写对照](wikipedia-follow-up.md)

### 完整编号查找：B-tree 或 Hash

查 `SKU-42` 只返回 ID 42。B-tree 还适合需要唯一性、范围查询或排序的 SKU；Hash 适用于只做等值匹配的负载。

```sql
CREATE INDEX demo_sku ON bench_ordered USING btree (sku);
-- 等值对照：CREATE INDEX demo_sku_hash ON bench_ordered USING hash (sku);

SELECT id FROM bench_ordered WHERE sku = 'SKU-42';
```

零索引 **57.070**，B-tree **0.007**，Hash **0.003**。两种索引组都用了索引扫描。

### 标题自动补全：B-tree 前缀匹配

本实验使用 **`C` 排序规则**，因此普通 B-tree 可以为 `LIKE 'postgresrare%'` 提供前缀范围扫描。对确定性的非 `C` 排序规则，例如 ICU `en-US`，应优先评估 `text_pattern_ops`，并检查执行计划。查询样例包括 `postgresrare needleone 10000`。 [PostgreSQL 操作符类](https://www.postgresql.org/docs/18/indexes-opclass.html)

```sql
CREATE INDEX demo_title ON bench_ordered USING btree (title);
-- 前缀对照：CREATE INDEX demo_title_prefix ON bench_ordered USING btree (title text_pattern_ops);
-- 三元组对照：CREATE INDEX demo_title_gin ON bench_ordered USING gin (title gin_trgm_ops);

SELECT id FROM bench_ordered WHERE title LIKE 'postgresrare%';
```

零索引 **61.855**，普通 B-tree **0.034**，`text_pattern_ops` **0.038**，GIN trigram **2.970**。

PostgreSQL 18.6 的 10 万行探针中，`C` 排序规则下普通 B-tree 走 Index Scan；确定性 ICU `en-US-x-icu` 下，普通 B-tree 走 Seq Scan，`text_pattern_ops` 恢复 Index Scan。三组均返回同样 10 行。这是每组执行一次的计划对照。 [探针 SQL](../../postgresql-search/prefix-collation.sql) · [实际计划](../../postgresql-search/data/prefix-collation-plans.txt)

### 标题任意位置包含：GIN trigram

查 `needleone` 出现在标题任意位置的文档。普通 B-tree 对照使用上一节的 `(title)`，查询保持相同。

```sql
CREATE INDEX demo_title_gin ON bench_ordered USING gin (title gin_trgm_ops);
-- 子串对照：CREATE INDEX demo_title_gist ON bench_ordered USING gist (title gist_trgm_ops);

SELECT id FROM bench_ordered WHERE title ILIKE '%needleone%';
```

零索引 **107.539**，普通 B-tree **117.020**（并行顺序扫描），GIN trigram **1.489**，GiST trigram **6.340**。如果改查 `ILIKE '%pg%'`，这个模式没有完整三元组可筛候选，本实验零索引 **102.686**，普通 B-tree **104.005**，GIN **328.876**，GiST **271.881**。双侧通配符包围的两字符字面量（如 `'%pg%'`）没有可提取的三元组。若优化器仍选三元组索引，该模式会退化为全索引扫描。判断条件是模式能否提取三元组，带词边界的短模式和相似度运算有不同规则。 [PostgreSQL pg_trgm](https://www.postgresql.org/docs/18/pgtrgm.html#PGTRGM-INDEX)

### 按拼写距离取 Top 10：GiST trigram

找与 `postgress` 最接近的 10 个标题，例如 `document postgress 997` 是候选。同分行可以互换。

```sql
CREATE INDEX demo_title_gist ON bench_ordered USING gist (title gist_trgm_ops);

SELECT id, title <-> 'postgress' AS distance
FROM bench_ordered
ORDER BY distance
LIMIT 10;
```

零索引 **627.190**，普通 B-tree **632.477**，GiST trigram **89.364**。GiST 按距离做索引扫描，B-tree 组扫描后还要排序。

### 全文关键词、短语和相关性：GIN 与 GiST 对照

本节的 `@@` 负责筛出命中，GIN/GiST 加速这一阶段。数据库内置的 `ts_rank` 或 `ts_rank_cd` 负责对候选行算分，查询再用 `ORDER BY` 排序。以此处的相关性 Top 20 为例，即使指定 `LIMIT 20`，仍需对匹配候选算分。ClickHouse 26.11 的 `text` 同样可加速全文匹配，但相关性分数要由查询或应用定义。 [两套系统的评分对照](clickhouse-search.md#clickhouse-和-postgresql-如何算分)

三组索引都建在同一个生成列 `search_vector` 上。全文以 GIN 作为起点，用同一批输入评估 GiST；普通 B-tree 组用于观察建了索引但 `@@` 仍需顺序扫描的情况。

```sql
CREATE INDEX demo_fts_gin ON bench_ordered USING gin (search_vector);
-- GiST 对照：CREATE INDEX demo_fts_gist ON bench_ordered USING gist (search_vector);
-- B-tree 对照：CREATE INDEX demo_fts_btree ON bench_ordered USING btree (search_vector);

-- 单词，命中 100 篇。
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', 'amethyst');

-- 相邻短语，命中 100 篇。换成 '"query planner"' 后命中 210,100 篇。
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', '"amethyst query planner"');

-- 约 20 万篇候选文档，按相关性取前 20 条。
SELECT id FROM bench_ordered
WHERE search_vector @@ websearch_to_tsquery('english', 'quartz')
ORDER BY ts_rank_cd(search_vector, websearch_to_tsquery('english', 'quartz')) DESC, id
LIMIT 20;
```

| 查询及命中例子 | 零索引 | 普通 B-tree | GIN | GiST |
|---|---:|---:|---:|---:|
| `amethyst`，命中 ID 10000 | 64.196 | 64.880 | 0.038 | 2.426 |
| `"amethyst query planner"`，命中 ID 10000，ID 997 缺少 `amethyst` | 68.698 | 68.704 | 1.196 | 3.317 |
| `"query planner"`，命中 ID 997、10000，词不相邻的 ID 1 不命中 | 116.168 | 115.327 | 193.154 | 119.166 |
| `quartz` 按相关性取前 20 条 | 94.221 | 94.252 | 154.631 | 96.855 |

常见短语的零索引组和 GiST 组都用了**单进程顺序扫描**，GIN 组用了单进程位图堆扫描。GIN 不存词的位置，位图索引扫描给出 **410,100 行候选**，最后只有 **210,100 行**满足相邻条件。该份末次执行计划中还有 **33,025 个 lossy heap blocks**，因此回表复查也会覆盖额外的行。罕见词的并行计划和相关性 Top 20 的计划不能替代这条查询的计划。相关性 Top 20 仍需算分和排序。 [全文复测原始计划](../../postgresql-search/data/full-text-rerun.zip)

这里测的是短而重复的英文文档上的预热查询。长文档、更大词表、不同的页命中率和 `work_mem` 都可能改变比较结果。没有单独测量 TOAST 对执行时间的影响，也没有验证冷缓存下的交叉点。

### `work_mem` 敏感性

仍使用同一份 100 万行合成语料，每格是三轮共 60 个样本的 p50。各组保持查询谓词和投影一致，使用规划器自行选择的执行计划。

| 查询 | `work_mem`（MiB） | 零索引（ms） | GIN（ms） | GIN 有损堆页 | GIN 复查排除行数 |
|---|---:|---:|---:|---:|---:|
| `"query planner"` | 4 | 107.33 | 186.95 | 33,025 | 493,372 |
| `"query planner"` | 64 | 119.85 | 159.45 | 0 | 200,000 |
| `quartz` Top 20 | 4 | 101.32 | 157.64 | 12,029 | 132,570 |
| `quartz` Top 20 | 64 | 100.88 | 141.98 | 0 | 0 |

调到 64 MiB 后，两条 GIN 查询的有损位图页都降为 0。常见短语仍要按位置排除 200,000 个词级候选，两条 GIN 查询在这份合成语料上仍慢于顺序扫描。在 64 MiB 的 `quartz` Top 20 归档计划中，两组的 `Gather Merge` 在三轮均实际启动了两个 worker。零索引使用并行顺序扫描，GIN 使用位图索引扫描和并行位图堆扫描。三轮末次计划中，GIN 的 `Shared Read Blocks` 都高于零索引组。这些计划显示两组的访问路径和缓冲区读量有差异，尚无法分解约 41 ms 的延迟差。64 MiB 是这次单客户端测试的敏感性设定。 [汇总 CSV](../../postgresql-search/data/work-mem-control.csv) · [采样、计划和环境配置](../../postgresql-search/data/work-mem-control-runs.zip)

```sh
python3 postgresql-search/bench.py --rows 1000000 --work-mem-control --output search-results/pg-work-mem
```

### 窄时间范围与最近记录：B-tree 或 BRIN

查第一个 UTC 分钟，返回 ID 1–59，恰好落在上界的 ID 60 不命中。B-tree 适合窄范围，也能按时间倒序取前 20 条；对按时间大致有序的大表，可用同一范围查询评估 BRIN 的小体积是否划算。

```sql
CREATE INDEX demo_created ON bench_ordered USING btree (created_at);
-- 范围对照：CREATE INDEX demo_created_brin ON bench_ordered USING brin (created_at);

SELECT id FROM bench_ordered
WHERE created_at >= timestamptz '2020-01-01 00:00:00+00'
  AND created_at < timestamptz '2020-01-01 00:01:00+00';

SELECT id FROM bench_ordered ORDER BY created_at DESC LIMIT 20;
```

| 查询 | 零索引 | 普通 B-tree | BRIN |
|---|---:|---:|---:|
| UTC 第一分钟，59 行 | 68.436 | 0.009 | 0.162 |
| 最近 20 条，ID 1,000,000 到 999,981 | 90.585 | 0.006 | 未测，B-tree 提供有序扫描 |

### BRIN 的有序与乱序对照

| 物理布局 | 窗口 | 零索引 p50（ms） | B-tree | BRIN |
|---|---|---:|---:|---:|
| 按时间 | 第一个分钟 | 68.436 | 0.009 | 0.162 |
| 按时间 | 前半张表 | 123.870 | 101.213 | 69.525 |
| 乱序 | 第一个分钟 | 70.025 | 0.024 | 7.463 |
| 乱序 | 前半张表 | 131.791 | 132.062 | 132.103 |

相同的 UTC 一分钟查询在两种布局都命中 59 行。乱序将时间分散到各页范围，削弱 BRIN 的跳读能力。乱序宽窗口的 p50 基本没有改善。这些数字来自已有的五档实验。

### 五档规模的查询延迟

| 行数 | SKU 等值：零索引 → B-tree（ms） | `amethyst`：零索引 → GIN（ms） |
|---:|---:|---:|
| 10,000 | 0.295 → 0.005 | 0.606 → 0.005 |
| 200,000 | 9.086 → 0.006 | 10.925 → 0.012 |
| 500,000 | 33.641 → 0.005 | 32.216 → 0.022 |
| 800,000 | 48.243 → 0.006 | 53.195 → 0.034 |
| 1,000,000 | 57.070 → 0.007 | 64.196 → 0.038 |

这些 p50 只描述本语料上的点查和已存储向量的罕见词查询。索引体积和查询耗时不能估算生产场景中的持续插入、更新维护成本或 p95。

### 复核查询结果

SKU、标题和日期来自完整矩阵，全文来自增加罕见短语的复测。可在下方汇总中按 `workload`、`parameter` 和 `layout` 比较 p50 和 p95。

## 创建索引的开销

下表是 **100 万行、PostgreSQL 18.6** 上普通 `CREATE INDEX` 的独立测量。每个组合从零索引状态建立三次，顺序按轮打乱。建索引时间取中位数，括号里是三轮的最小值和最大值。成品大小和 WAL 都是三轮中位数。另有 [五档实测汇总 CSV](../../postgresql-search/data/build-costs.csv)，含 1 万、20 万、50 万、80 万和 100 万行。

| 待建索引 | 物理装载 | 建索引时间 ms（范围） | 成品 MiB | 建索引期间 WAL MiB |
|---|---|---:|---:|---:|
| 零索引 | 有序或乱序 | 0，无建索引操作 | 0 | 0 |
| B-tree · `sku` | 按时间 | 1,017.0（955.4–1,037.0） | 30.10 | 27.18 |
| Hash · `sku` | 按时间 | 609.0（584.4–612.9） | 32.02 | 69.24 |
| B-tree · `title` | 按时间 | 242.0（240.9–248.3） | 35.47 | 32.08 |
| B-tree · `title text_pattern_ops` | 按时间 | 250.3（244.0–253.7） | 35.47 | 32.08 |
| GIN · `title gin_trgm_ops` | 按时间 | 1,129.2（1,117.4–1,146.3） | 30.20 | 25.45 |
| GiST · `title gist_trgm_ops` | 按时间 | 6,790.7（6,786.7–6,812.1） | 105.64 | 77.12 |
| B-tree · `search_vector` | 按时间 | 573.1（517.2–585.2） | 190.19 | 172.66 |
| GIN · `search_vector` | 按时间 | 1,651.3（1,647.8–1,670.6） | 59.53 | 33.05 |
| GiST · `search_vector` | 按时间 | 9,529.3（9,515.0–9,545.1） | 57.73 | 47.00 |
| B-tree · `created_at` | 按时间 | 156.0（138.1–165.3） | 21.45 | 19.39 |
| BRIN · `created_at` | 按时间 | 71.6（70.9–73.2） | 0.03 | 0.08 |
| B-tree · `created_at` | 乱序 | 197.0（195.6–202.7） | 21.45 | 19.38 |
| BRIN · `created_at` | 乱序 | 91.8（80.0–93.8） | 0.03 | 0.07 |

计时从服务端执行 DDL 开始，到索引创建命令结束。原表和 `tsvector` 已准备好，计时不包含造数、分词回填、客户端启动、事务提交或上线期间的锁等待。WAL 是测量窗口内的插入位置增量，可能包含少量后台记录。**MiB 是索引成品大小**，排序临时空间和峰值内存未测量。此结果不能用于估算 `CREATE INDEX CONCURRENTLY` 或写入维护成本。

## 测量和判读

- **实测环境**：`shared_buffers=256 MiB`、`work_mem=4 MiB`、`effective_cache_size=2 GiB`、`max_parallel_workers_per_gather=2`、`max_parallel_workers=8`，容器为 2 CPU、4 GiB 内存。并行上限是配置，实际使用的 worker 数从每条计划核对。
- **读测试**按轮打乱索引组和查询顺序，记录种子和组位置。每个查询在同一连接内预热后连续运行 `EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF)`。这是预热后的单客户端、带 EXPLAIN 采样的服务端执行时间。它不包含规划、网络传输或客户端耗时，也不代表冷缓存和并发吞吐量。同一轮内连续采样可能相关，判读时同时看跨轮 p50 范围与执行计划。
- **正确性**用零索引结果建立参考。逐组比对返回行数，以及排序后 ID 的摘要；相似度 Top 10 比对距离，允许边界同分行互换。相关性 Top 20 用 ID 打破同分。若结果有差异，脚本报错。
- **写测试**每轮打乱索引组顺序，每组用新版表从相同快照重新装载，先插入同一份预置的最多 1,000 行，再更新固定的一批旧行的标题和正文。报告单批执行时间、WAL 字节和 full-page image 数。更新包含目标行定位成本；写入仅对这组批处理负责，三轮原始结果不足以估计写入 p95。
- 正式测试期间保持 Docker VM 资源配置及机器负载稳定。旧协议的单轮结果和本协议结果分别存档，勿拼接比较。

## 实验语料与结果

[下载 100 万行原始语料（CSV.gz）](../../postgresql-search/data/documents-1000000.csv.gz)。这是合成的英文技术文档，包含 `id`、`sku`、`title`、`body` 和 UTC 时间 `created_at`，按 ID 排序。例如，ID 10,000 的标题是 `postgresrare needleone 10000`，正文以 `amethyst query planner` 结尾。这一行能同时验证罕见标题子串和罕见全文短语的命中。[实验设计（英文）](../../postgresql-search/DESIGN.md) 说明了词频、短语相邻关系和拼写变体的生成规则。

CSV 按实验所用的确定性 [setup.sql](../../postgresql-search/setup.sql) 在 PostgreSQL 18.6 中重新生成。1 万、20 万、50 万和 80 万行档分别取同一语料的前 N 行。PostgreSQL 从标题和正文生成 `search_vector`，乱序表则将相同的行按另一种物理顺序装载。

| 实验 | 汇总 | 分档原始记录 |
|---|---|---|
| 完整查询矩阵 | [查询对照 CSV](../../postgresql-search/data/full-query-comparison.csv) | [执行计划、采样和运行配置](../../postgresql-search/data/full-query-matrix.zip) |
| 加入罕见短语的全文复测 | [全文对照 CSV](../../postgresql-search/data/full-text-comparison.csv) | [执行计划、采样和运行配置](../../postgresql-search/data/full-text-rerun.zip) |
| 独立建索引测量 | [建索引成本 CSV](../../postgresql-search/data/build-costs.csv) | [建索引原始采样](../../postgresql-search/data/index-build-samples.csv)和[分档运行配置](../../postgresql-search/data/index-build-runs.zip) |

[英文维基百科语料与写入成本补测](wikipedia-follow-up.md)。
