# Six Search Modes and PostgreSQL Examples

English · [简体中文](../cn/search-types.md)

## Compare the six examples on the same data

Download the [input rows as CSV](../../postgresql-search/data/match-examples.csv).

| Stored value | Exact Match `fire` | Keyword `fire` | Prefix `fire` | Substring `fire` | Full-text `fire` | Free Text `fire wall` → Full-text |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| `fire` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `fire wall` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `firewall` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |
| `firewallrule` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |
| `myfirewall` | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ |
| `wildfire` | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ |
| `security firewall` | ❌ | ❌ | ✅ | ✅ | ❌ | ❌ |

Exact Match compares the entire field. Keyword matches a whole token, Prefix matches the start of any token, and Substring matches consecutive characters at any position. Prefix matches `security firewall` because `firewall` begins with `fire`.

The Full-text column searches for `fire` with the English stemming configuration. It returns the same rows as Keyword on this dataset. The `cat` and `Cats` example below shows the effect of stemming. The final column sends the free-text input `fire wall` to PostgreSQL's `plainto_tsquery`. The function joins the two normalized terms with AND, so a row must contain both `fire` and `wall` as separate lexemes. [PostgreSQL 18 query parsing](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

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

### Exact Match

`WHERE body = 'fire'` returns only the first row. The value `fire wall` matches the keyword query, but its entire field differs from `fire`. Use exact equality to look up a known SKU, order number, or other complete identifier, for example `WHERE sku = 'SKU-42'`.

## Document examples

Download the [five documents as CSV](../../postgresql-search/data/search-demo.csv).

| ID | Document text |
|---:|---|
| 1 | `A cat drinks water.` |
| 2 | `Cats need fresh water.` |
| 3 | `The product catalog lists bowls.` |
| 4 | `Concatenate strings in SQL.` |
| 5 | `Fresh water helps dogs.` |

Create the sample table in the same PostgreSQL session in which you will run the queries below.

```sql
CREATE TEMP TABLE search_demo (id integer, body text);

INSERT INTO search_demo VALUES
    (1, 'A cat drinks water.'),
    (2, 'Cats need fresh water.'),
    (3, 'The product catalog lists bowls.'),
    (4, 'Concatenate strings in SQL.'),
    (5, 'Fresh water helps dogs.');
```

## Keyword Search

Search for the whole token `cat`. The `simple` configuration normalizes case and preserves word forms, so the query returns **ID 1**. The tokens `cats` and `catalog` are distinct. This is useful for term, tag, or category filters that use whole tokens.

```sql
SELECT id, body
FROM search_demo
WHERE to_tsvector('simple', body) @@ plainto_tsquery('simple', 'cat');
```

## Prefix Search

Find tokens starting with `cat`. The query returns **IDs 1, 2, and 3**, matching `cat`, `Cats`, and `catalog`. In `Concatenate`, the letters appear inside the token. Token prefix search is useful for autocomplete when the user has entered only part of a word.

```sql
SELECT id, body
FROM search_demo
WHERE to_tsvector('simple', body) @@ to_tsquery('simple', 'cat:*');
```

This query checks the beginning of any token, so it matches `The product catalog lists bowls.`. Applying `body ILIKE 'cat%'` checks only the beginning of the entire field and returns **ID 2** here. [PostgreSQL 18 token prefix syntax](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

## Substring Search

Find the consecutive letters `cat` anywhere in the original text. Case-insensitive `ILIKE` returns **IDs 1, 2, 3, and 4**, including `Concatenate`. This works well when someone remembers part of a title, filename, or identifier.

```sql
SELECT id, body
FROM search_demo
WHERE body ILIKE '%cat%';
```

## Full-text Search

Full-text search can tokenize documents, reduce words to stems, combine conditions, and rank results. In the English configuration, `cat & water` requires both normalized terms and returns **IDs 1 and 2**. The configuration reduces `Cats` to `cat`. ID 5 contains only `water` among the required terms.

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

The same mechanism supports OR, term exclusion, and phrase matching using token positions. Here `@@` selects matches and `ts_rank_cd` scores them. [PostgreSQL 18 query parsing and relevance ranking](https://www.postgresql.org/docs/18/textsearch-controls.html)

## Free Text Search

In information retrieval, a **free-text query** consists of words entered without explicit query operators between them, such as `cats need water`. The system interprets those words. Classical vector-space retrieval can rank documents by match strength, and a system can also require all terms to occur. Field and category scope, matching, and ranking are separate design choices. [Stanford's Introduction to Information Retrieval](https://www-nlp.stanford.edu/IR-book/html/htmledition/vector-space-scoring-and-query-operator-interaction-1.html)

**A product can accept free-text input and apply substring matching.** In a specification, describe the combination explicitly as “free-text input with substring matching” or “free-text input with full-text search.” In an information retrieval context, “Free Text Search” by itself can imply interpretation of the input as query terms.

For the same input, `cats need water`, both queries below search only `body`. The **substring rule** requires consecutive text, so none of the five documents match. The **PostgreSQL full-text rule** joins the retained lexemes with AND via `plainto_tsquery('english', …)`. Only **ID 2**, `Cats need fresh water.`, matches. The extra word `fresh` does not affect this AND query. Requiring every term is a property of this parser. [PostgreSQL 18 query parsing](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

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

The same input box can also accept structured operators. When `websearch_to_tsquery` parses `"fresh water" -dogs`, the quotes require a phrase and the minus sign excludes documents with `dogs`. It matches **ID 2** and excludes **ID 5**. [PostgreSQL 18 web search syntax](https://www.postgresql.org/docs/18/textsearch-controls.html#TEXTSEARCH-PARSING-QUERIES)

For index selection and performance measurements, see the [PostgreSQL 18.6 search benchmark](postgresql-search.md).
