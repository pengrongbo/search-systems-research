# 六种搜索方式与 PostgreSQL 示例

[English](../en/search-types.md) · 简体中文

## 用同一组数据对照六种搜索方式

下载[匹配对照原始数据 CSV](../../postgresql-search/data/match-examples.csv)。

| 原始数据 | Exact Match `fire` | Keyword `fire` | Prefix `fire` | Substring `fire` | Full-text `fire` | Free Text `fire wall` → Full-text |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| `fire` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `fire wall` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `firewall` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |
| `firewallrule` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |
| `myfirewall` | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ |
| `wildfire` | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ |
| `security firewall` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |

Exact Match 比较整个字段，Keyword 匹配一个完整词元，Prefix 匹配任意词元的开头，Substring 匹配任意位置的连续字符。Prefix 检查每个词元，因此 `security firewall` 会命中。

Full-text 列用英文词干配置查 `fire`。这七条数据里，它与 Keyword 的结果相同，后面的 `cat` 和 `Cats` 示例展示了词干提取带来的差别。最后一列展示自由输入 `fire wall` 经 PostgreSQL 的 `plainto_tsquery` 解析后做全文匹配的结果。该函数用 AND 连接两个词，因此只有同时包含独立词元 `fire` 和 `wall` 的行命中。 [PostgreSQL 18 · 查询解析](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

```sql
SELECT body,
       body = 'fire' AS exact_match,
       to_tsvector('simple', body) @@ plainto_tsquery('simple', 'fire') AS keyword_match,
       to_tsvector('simple', body) @@ to_tsquery('simple', 'fire:*') AS prefix_match,
       body ILIKE '%fire%' AS substring_match,
       to_tsvector('english', body) @@ to_tsquery('english', 'fire') AS full_text_match,
       to_tsvector('english', body) @@ plainto_tsquery('english', 'fire wall') AS free_input_fts_match
FROM (VALUES ('fire'), ('fire wall'), ('firewall'), ('firewallrule'),
             ('myfirewall'), ('wildfire'), ('security firewall')) AS demo(body);
```

### Exact Match · 整字段相等

用 `WHERE body = 'fire'` 查找字段值恰好为 `fire` 的行。结果只有第一行。`fire wall` 命中完整词元查询，整字段值则与 `fire` 不相等。整字段相等适合查询已知的 SKU、订单号或其他完整标识，例如 `WHERE sku = 'SKU-42'`。

## 用同一组数据对照

下载[五条样本文档 CSV](../../postgresql-search/data/search-demo.csv)。

| ID | 文档内容 |
|---:|---|
| 1 | `A cat drinks water.` |
| 2 | `Cats need fresh water.` |
| 3 | `The product catalog lists bowls.` |
| 4 | `Concatenate strings in SQL.` |
| 5 | `Fresh water helps dogs.` |

要运行下文的 SQL，先在同一个 PostgreSQL 会话里准备样本表：

```sql
CREATE TEMP TABLE search_demo (id integer, body text);

INSERT INTO search_demo VALUES
    (1, 'A cat drinks water.'),
    (2, 'Cats need fresh water.'),
    (3, 'The product catalog lists bowls.'),
    (4, 'Concatenate strings in SQL.'),
    (5, 'Fresh water helps dogs.');
```

## Keyword Search · 完整词元匹配

输入 `cat`，匹配分词后完整的 `cat`。本例用 `simple` 配置统一大小写并保留词形，所以只返回 **ID 1**。`cats` 和 `catalog` 都是不同的词元。适合按完整标签、术语或分类词筛选。

```sql
SELECT id, body
FROM search_demo
WHERE to_tsvector('simple', body) @@ plainto_tsquery('simple', 'cat');
```

## Prefix Search · 词元开头匹配

输入 `cat`，查找以这三个字符开头的词元。返回 **ID 1、2、3**，分别命中 `cat`、`Cats` 和 `catalog`。`Concatenate` 的 `cat` 位于词中间。适合输入一部分单词时做自动补全。

```sql
SELECT id, body
FROM search_demo
WHERE to_tsvector('simple', body) @@ to_tsquery('simple', 'cat:*');
```

这里检查文档中任意词元的开头。例如 `The product catalog lists bowls.` 会命中。直接对整个字段写 `body ILIKE 'cat%'` 则只检查字段开头，在这组数据里只命中 **ID 2**。 [PostgreSQL 18 的词元前缀语法](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

## Substring Search · 连续字符包含

输入 `cat`，在原始字符串中查找任意位置连续出现的这三个字符。用忽略大小写的 `ILIKE`，返回 **ID 1、2、3、4**。`Concatenate` 也命中，因为其中有连续的 `cat`。适合搜索标题、文件名或编号中记得的一段字符。

```sql
SELECT id, body
FROM search_demo
WHERE body ILIKE '%cat%';
```

## Full-text Search · 全文检索

全文检索可以对文档分词、提取词干、组合查询条件，并按相关性排列结果。例如用英文配置搜索 `cat & water`，要求两个归一化后的词都出现，返回 **ID 1、2**。英文配置把 `Cats` 归一为 `cat`，因此 ID 2 也命中。ID 5 只有 `water`，缺少 `cat`。

```sql
WITH q AS (
    SELECT to_tsquery('english', 'cat & water') AS query
)
SELECT d.id, d.body,
       ts_rank_cd(to_tsvector('english', d.body), q.query) AS score
FROM search_demo AS d
CROSS JOIN q
WHERE to_tsvector('english', d.body) @@ q.query
ORDER BY score DESC, d.id;
```

同一套机制也能组合 `OR`、排除词，或用短语查询检查词序和位置。匹配负责筛出文档，`ts_rank_cd` 在这里负责给匹配文档评分。 [PostgreSQL 18 的查询解析与相关性排名](https://www.postgresql.org/docs/18/textsearch-controls.html)

## Free Text Search · 自由文本查询

在信息检索中，**自由文本查询（free-text query）**由用户直接输入一个或多个词，词之间无需显式查询运算符，例如 `cats need water`。检索系统负责解释这些词。经典向量空间检索可按匹配程度给文档排序，具体实现也可以要求全部词都出现。这个术语描述查询的表达形式，搜索哪些字段或类别、怎样判定命中和怎样排序，由系统分别决定。 [Stanford《Introduction to Information Retrieval》](https://www-nlp.stanford.edu/IR-book/html/htmledition/vector-space-scoring-and-query-operator-interaction-1.html)

**自由文本输入可以搭配子串匹配。** 写产品或技术规格时，建议明确写成「自由文本输入 + 子串搜索」或「自由文本输入 + 全文检索」。单写 `Free Text Search` 容易让读者按信息检索语境理解为系统会先把输入解释成查询词。

例如，用户输入同一句 `cats need water`，应用只搜索正文 `body`。下面并排比较两种实现。**子串规则**要求这段文字连续出现，因此五条样本都不命中。**PostgreSQL 全文规则**通过 `plainto_tsquery('english', …)` 将保留的词元用 AND 连接，因此只有 **ID 2** 命中。它的正文是 `Cats need fresh water.`，插入的 `fresh` 不影响这个 AND 查询。要求全部词出现是这里选择的解析规则。 [PostgreSQL 18 · 查询解析](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

```sql
WITH input AS (SELECT 'cats need water'::text AS query)
SELECT d.id, d.body,
       d.body ILIKE '%' || input.query || '%' AS substring_match,
       to_tsvector('english', d.body)
           @@ plainto_tsquery('english', input.query) AS full_text_match
FROM search_demo AS d
CROSS JOIN input
ORDER BY d.id;
```

同一个输入框也可以额外支持结构化语法。用 `websearch_to_tsquery` 解析 `"fresh water" -dogs` 时，引号要求短语匹配，减号排除含 `dogs` 的文档，因此命中 **ID 2**，排除 **ID 5**。 [PostgreSQL 18 · 网页搜索式查询解析](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

如果正在评估这些查询的索引和性能，见 [PostgreSQL 18.6 搜索索引基准](postgresql-search.md)。
