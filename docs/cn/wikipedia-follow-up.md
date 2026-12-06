# 英文维基百科语料补测

[English](../en/wikipedia-follow-up.md) · 简体中文

合成语料便于控制命中行的位置。这轮使用 Wikimedia **2023-11-01** 英文维基百科快照的前三个 Parquet 分片，固定版本为 `b04c8d1ceb2f5cd4588862100d08de323dccfbaa`。这是英文快照的一部分。脚本去除 NUL 字符，统一空白，并把每篇正文截到 60,000 个 Unicode 字符。保留文章 ID，按导出的分片顺序取样。原文与 Parquet 分片按需在本地重新下载和生成。 [数据源及许可证](https://huggingface.co/datasets/wikimedia/wikipedia/tree/b04c8d1ceb2f5cd4588862100d08de323dccfbaa/20231101.en)

## 复现

使用固定版本的 Docker 镜像，按顺序运行各组，避免候选之间争抢资源。

```sh
export PATH="$HOME/.rd/bin:$PATH"
export DOCKER_CONTEXT=rancher-desktop
bash research/prepare-wikipedia.sh /private/tmp/wiki-search-corpus

for engine in pg ch; do
  for profile in representative cache; do
    python3 research/wiki_bench.py --engine "$engine" --profile "$profile" \
      --corpus /private/tmp/wiki-search-corpus/wikipedia.csv.gz \
      --output "search-results/wikipedia/$engine-$profile" || exit 1
  done
done

python3 clickhouse-search/bench.py --rows 1000000 --text-sensitivity title \
  --rounds 12 --repeats 12 --output search-results/title-paired
python3 research/paired_rounds.py search-results/title-paired/samples.csv \
  search-results/title-paired/paired-ratios.csv
```


## 方法

- **真实语料。** 前 12,000 篇作为写入载荷，接着载入 20,000 篇作为初始表。同一个引擎内各组使用相同文档和查询。PostgreSQL 用英文 `tsvector` 和 `phraseto_tsquery`；ClickHouse 各组都用 `hasPhrase(lowerUTF8(body), …)`，候选索引也建在同一个小写表达式上。命中 ID 在同一引擎内核对，两边的短语归一化和计时口径仍有差异。
- **写入。** 三轮分别随机化索引组顺序，每个候选从同一初始快照重建目标表，再连续写入八个互不重叠的 1,000 行批次。PostgreSQL 还在每批插入后更新该批正文，覆盖向量和索引维护。ClickHouse 测后台合并开启时的前台插入。耗时包含从源表挑选批次，PG 更新也包含定位行。结果只说明这套批处理的成本。建索引每个候选测一次。
- **内存与缓存。** 缓存组载入除写入载荷以外的全部文章，要求基准表的物理体积超过读阶段的容器内存配额（PostgreSQL **768 MiB**，ClickHouse **896 MiB**）。表体积不能证明某条查询会读取同等大小的数据。每个首次查询样本之前停止数据库，对专用数据卷文件执行 `dd iflag=nocache count=0`，再启动数据库。这样重置数据库进程缓存，并请求 Linux 回收该卷的文件页缓存。无法保证宿主 macOS 或硬件缓存已清空。重复查询先预热两次，在相同内存配额下测量。
- **标题小差异。** 保留原合成语料，比较 n-gram Bloom 与三元组 `text` 在相同前缀和子串 SQL 上的延迟。按随机顺序跑 12 轮，先取各轮 p50 再计算配对比值，以轮为单位做 bootstrap。区间反映本次运行的变异，不能说明生产环境性能等效。

ClickHouse 受限内存组在 4 GiB 配额下导入和建索引。读阶段降至 896 MiB，禁用 swap，暂停目标表的合并，并使用单查询线程和较小的读取块。两个引擎的容器均限用两个 CPU。PostgreSQL 设置 `shared_buffers=64MB`、`work_mem=8MB`、`maintenance_work_mem=96MB`，并关闭 JIT 和 autovacuum。ClickHouse 建索引阶段仍可能合并 parts，各读组的底层 part 布局可能不同。

计时的短语查询只返回 `id`。PostgreSQL 的 Top 20 也只返回 `id`，按 `ts_rank_cd` 降序、`id` 升序排序。ClickHouse 在单独的合成语料实验中比较了词元查询返回 `id` 与返回 `id, body`。限内存组的原生短语只返回 ID。下方另有 4 GiB 下的全量语料原生短语投影对照。 [词元查询正文投影对照](clickhouse-search.md#返回正文列的对照)

受限内存组的基表分别约为读阶段配额的 3.52 倍（PostgreSQL）和 1.08 倍（ClickHouse）。首次查询和重复查询耗时接近，单凭耗时无法判断每次有多少物理磁盘读取。这些结果用于各引擎内部的限内存对照。

## 如何根据补测选索引

- **PostgreSQL。** 英文短语查询频繁时，优先在存储的 `tsvector` 上试 GIN。这组常见短语的 p50 从零索引的 51.77 ms 降到 24.09 ms。GiST 建得更快、占用空间更小，这条短语的延迟接近零索引。写入频繁时，把批量写入与 WAL 一并纳入选型。
- **ClickHouse。** 常见相邻短语是主要负载时，用原生 `hasPhrase` 试带位置的 `text`。在 20,000 篇上，常见短语 p50 从 175.36 ms 降至 0.70 ms，每千篇的插入 p50 从 72.35 ms 升至 170.93 ms。不带位置的 `text` 加速了零命中的探测，Bloom 则是有索引组中体积最小、插入耗时最低的方案。选型时同时验证低命中和零命中查询。
- **合成标题负载。** 配对轮次中，两个查询字面值都由三元组 `text` 取得更低延迟。这个对照针对固定的合成标题分布。

## 结果

### PostgreSQL 18.6

初始表 20,000 篇。`united states` 短语匹配 4,120 篇，`quantum entanglement` 匹配 0 篇。

| 索引 | 建索引（ms） | 成品（MiB） | 常见短语 p50 / p95（ms） | 插入 p50 / p95（ms） | 更新 p50 / p95（ms） |
|---|---:|---:|---:|---:|---:|
| `none` | 0.00 | 0.00 | 51.77 / 59.43 | 430.21 / 1,984.48 | 494.30 / 2,295.95 |
| `gin` | 1,247.34 | 37.01 | 24.09 / 28.87 | 681.24 / 2,488.08 | 740.76 / 2,918.78 |
| `gist` | 412.60 | 5.59 | 52.67 / 53.77 | 455.24 / 2,027.00 | 514.39 / 2,344.48 |

每 1,000 行插入的 WAL 中位数从零索引的 **7.07 MiB** 增至 GIN 的 **32.82 MiB**。更新耗时也包含定位目标行。

[读汇总](../../postgresql-search/data/wikipedia/representative-read-summary.csv) · [写汇总](../../postgresql-search/data/wikipedia/representative-write-summary.csv) · [原始记录](../../postgresql-search/data/wikipedia/representative-runs.zip)

受限内存组载入 456,867 篇。基表 **2,701.66 MiB**，超过 768 MiB 容器配额。下表对照重启及请求清理文件页缓存后的首次查询和重复查询的 p50。首次查询每组 3 个样本。

| 查询 | 索引 | 重启后首次 p50（ms） | 重复 p50（ms） |
|---|---|---:|---:|
| `united states` | `gin` | 884.89 | 923.84 |
| `united states top20` | `gin` | 1,103.37 | 1,157.36 |
| `united states` | `gist` | 1,594.87 | 1,670.69 |
| `united states top20` | `gist` | 1,050.91 | 1,122.87 |
| `united states` | `none` | 1,609.15 | 1,682.69 |
| `united states top20` | `none` | 1,058.66 | 1,122.18 |

[受限内存查询汇总](../../postgresql-search/data/wikipedia/cache-read-summary.csv) · [受限内存组建索引成本](../../postgresql-search/data/wikipedia/cache-builds.csv) · [原始记录](../../postgresql-search/data/wikipedia/cache-runs.zip)

### ClickHouse 26.11.11.13

初始表 20,000 篇。`united states` 短语匹配 4,122 篇，`quantum entanglement` 匹配 0 篇。

| 索引 | 建索引（ms） | 成品（MiB） | 常见短语 p50 / p95（ms） | 插入 p50 / p95（ms） | 更新 p50 / p95（ms） |
|---|---:|---:|---:|---:|---:|
| `none` | 0.00 | 0.00 | 175.36 / 181.84 | 72.35 / 99.31 | — |
| `text` | 800.19 | 8.33 | 174.60 / 182.66 | 139.27 / 222.30 | — |
| `token_bloom` | 391.51 | 0.01 | 177.18 / 182.01 | 113.08 / 144.47 | — |
| `positions` | 1,716.12 | 28.18 | 0.70 / 0.93 | 170.93 / 384.64 | — |


[读汇总](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-read-summary.csv) · [写汇总](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-write-summary.csv) · [原始记录](../../clickhouse-search/data/26.11.11.13/wikipedia/representative-runs.zip)

受限内存组载入 456,867 篇。基表 **968.29 MiB**，超过 896 MiB 容器配额。下表对照重启及请求清理文件页缓存后的首次查询和重复查询的 p50。首次查询每组 3 个样本。

| 查询 | 索引 | 重启后首次 p50（ms） | 重复 p50（ms） |
|---|---|---:|---:|
| `united states` | `none` | 4,063.84 | 4,057.27 |
| `united states` | `positions` | 29.61 | 18.02 |
| `united states` | `text` | 3,942.44 | 3,970.77 |
| `united states` | `token_bloom` | 4,494.98 | 4,472.53 |

[受限内存查询汇总](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-read-summary.csv) · [受限内存组建索引成本](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-builds.csv) · [原始记录](../../clickhouse-search/data/26.11.11.13/wikipedia/cache-runs.zip)

在 896 MiB 组，常见短语的重复查询 p50 从无二级索引的 4,057.27 ms 降到位置索引的 18.02 ms。两组都报告读取 456,867 行，但报告的读取字节从 1.71 GB 降至 4.11 MB。这组收益主要来自避免读取正文。

### Bloom 大小与原生短语投影

ClickHouse 26.11.11.13 在同一份 **456,867 篇英文维基语料**上测试，容器配额为 4 GiB，查询线程数为 2。完整词元用 `hasToken(lowerUTF8(body), …)`，原生短语用 `hasPhrase(lowerUTF8(body), 'united states')`，命中 89,990 篇。罕见词 `amethyst` 命中 97 篇，常见词 `united` 命中 118,746 篇，探测词 `zzzxqvvjbenchmissing` 零命中。Bloom 各档统一用 3 个哈希函数和种子 0。各组统一按 `intDiv(id, 100000)` 分区，普通合并大小上限为 128 MiB，以控制索引物化的内存。

查询单元格为 **p50（ms）/ 读取行数中位数**。每条查询预热两次后采样八次。Bloom 和 `text` 使用相同的索引表达式，查询用 `FORMAT Null` 消费结果，耗时不含发送正文给客户端。在全量表上每个候选建索引一次并记录体积。插入各组从同一份 20,000 行基表开始，三轮共采样 24 个批次。构建和插入数字用于比较这次实验的成本量级。

| 索引 | 罕见词 | 常见词 | 零命中 | 构建（ms） | 体积（MiB） | 每千篇插入 p50（ms） |
|---|---:|---:|---:|---:|---:|---:|
| `none` | 1,204.05 / 456,867 | 1,232.66 / 456,867 | 1,207.84 / 456,867 | — | — | 58.16 |
| `bloom_8k` | 1,142.95 / 454,525 | 1,159.39 / 456,867 | 1,108.69 / 435,303 | 8,797.23 | 0.53 | 106.61 |
| `bloom_32k` | 894.87 / 353,036 | 1,151.35 / 456,867 | 587.68 / 228,697 | 7,189.56 | 4.75 | 101.59 |
| `bloom_128k` | 576.62 / 227,403 | 1,205.00 / 456,867 | 44.19 / 10,801 | 7,134.25 | 18.08 | 79.38 |
| `text` | 4.97 / 227,403 | 6.22 / 456,867 | 3.35 / 0 | 13,497.79 | 217.28 | 135.14 |
| `positions` | 6.76 / 227,403 | 6.40 / 456,867 | 2.96 / 0 | 28,271.26 | 633.23 | 152.63 |

| 索引 | 短语返回 `id` | 短语返回 `id, body` |
|---|---:|---:|
| `none` | 1,805.22 / 456,867 | 1,920.64 / 456,867 |
| `bloom_8k` | 1,944.89 / 456,867 | 1,900.75 / 456,867 |
| `bloom_32k` | 1,927.14 / 456,867 | 1,938.38 / 456,867 |
| `bloom_128k` | 1,822.47 / 456,867 | 1,959.29 / 456,867 |
| `text` | 1,469.55 / 456,849 | 1,386.30 / 456,849 |
| `positions` | 12.52 / 456,849 | 310.65 / 456,849 |

- **Bloom。** 对这条零命中查询，任何保留下来的行都没有匹配。位图从 8 KiB 增至 128 KiB，读量从 435,303 行降到 10,801 行，索引体积从 0.53 MiB 增至 18.08 MiB。常见词仍需读全部 granule。调整大小时应跑代表性的罕见词和零命中词，并验证实际跳读量。单个缺失词无法估计整体误报率。
- **返回正文。** 位置索引只返回 ID 为 12.52 ms，返回正文为 310.65 ms，同样返回正文的零二级索引组为 1,920.64 ms。位置索引投影正文时报告读取约 1.71 GB。这是关闭输出后的服务端对照。

```sh
python3 research/wiki_clickhouse_controls.py --corpus /private/tmp/wiki-search-corpus/wikipedia.csv.gz --output search-results/wiki-ch-controls
```

[读测试](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-read-summary.csv) · [插入成本](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-write-summary.csv) · [建索引成本](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-builds.csv) · [采样及计划](../../clickhouse-search/data/26.11.11.13/wikipedia/bloom-projection-runs.zip)

### 标题索引配对轮次

每轮比值为三元组 `text` p50 除以 n-gram Bloom p50。低于 1 表示 `text` 较快。区间按轮重抽样。

| 查询 | 配对轮数 | 比值中位数 | 95% bootstrap 区间 |
|---|---:|---:|---:|
| `field_prefix: postgresrare` | 12 | 0.845 | 0.803–0.939 |
| `substring: needleone` | 12 | 0.929 | 0.916–0.980 |

[CSV](../../clickhouse-search/data/26.11.11.13/title-paired-ratios.csv) · [原始采样与计划](../../clickhouse-search/data/26.11.11.13/title-paired-runs.zip)
