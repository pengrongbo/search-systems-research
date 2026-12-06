#!/usr/bin/env python3
"""Measure ClickHouse search and data-skipping indexes in Docker."""

import argparse
import csv
import gzip
import hashlib
import itertools
import json
import math
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
CORPUS = ROOT.parent / "postgresql-search/data/documents-1000000.csv.gz"
LEGACY_VERSION = "25.3.8.23"
STABLE_VERSION = "26.11.11.13"
INDEXES = {
    "sku_bloom": "sku TYPE bloom_filter(0.01)",
    "title_ngram": "title TYPE ngrambf_v1(3, 8192, 3, 0)",
    "body_tokenbf": "body TYPE tokenbf_v1(8192, 3, 0)",
    "body_full_text": "body TYPE full_text(0)",
    "time_minmax": "created_at TYPE minmax",
}
EXTRA_FULL_TEXT = {
    "sku_full_text": "sku TYPE full_text(0)",
    "title_full_text": "title TYPE full_text(0)",
    "title_full_text_ngram": "title TYPE full_text(3)",
}
TEXT_INDEXES = {
    "body_full_text": "body TYPE text(tokenizer = 'splitByNonAlpha')",
    "sku_full_text": "sku TYPE text(tokenizer = 'splitByNonAlpha')",
    "title_full_text": "title TYPE text(tokenizer = 'splitByNonAlpha')",
    "title_full_text_ngram": "title TYPE text(tokenizer = ngrams(3))",
}


POSITIONAL_TEXT = {
    "body_text_positions": "body TYPE text(tokenizer = 'splitByNonAlpha', support_phrase_search = 1)",
}


class Case(NamedTuple):
    workload: str
    parameter: str
    clause: str
    candidates: tuple
    expected_rows: int
    projection: str = "id"

    @property
    def sql(self):
        return f"SELECT {self.projection} FROM documents {self.clause}"


def cases(rows, extra_full_text=False):
    block = rows // 10_000
    sku_indexes = ("sku_bloom",)
    title_indexes = ("title_ngram",)
    if extra_full_text:
        sku_indexes += ("sku_full_text",)
        title_indexes += ("title_full_text", "title_full_text_ngram")
    yield Case("exact_sku", "SKU-42", "WHERE sku = 'SKU-42'", sku_indexes, 1)
    yield Case("exact_sku", "absent", "WHERE sku = 'absent'", sku_indexes, 0)
    for label, number in (("rare", 1), ("mid", 100), ("common", 2000)):
        term = f"postgres{label}"
        yield Case("field_prefix", term, f"WHERE title LIKE '{term}%'", title_indexes, block * number)
    yield Case(
        "token_prefix", "needle",
        "WHERE title LIKE '%needle%' "
        "AND arrayExists(word -> startsWith(word, 'needle'), splitByNonAlpha(title))",
        title_indexes, block * 2101,
    )
    for term, count in (("needleone", block), ("needlethree", block * 2000), ("pg", rows // 991)):
        yield Case("substring", term, f"WHERE title LIKE '%{term}%'", title_indexes, count)
    token_indexes = ("body_tokenbf", "body_full_text")
    for term, number in (("amethyst", 1), ("cobalt", 100), ("quartz", 2000), ("absent", 0)):
        yield Case("whole_token", term, f"WHERE hasToken(body, '{term}')", token_indexes, block * number)
    yield Case(
        "token_and", "query AND planner",
        "WHERE hasToken(body, 'query') AND hasToken(body, 'planner')", token_indexes, block * 4101,
    )
    for terms, number in ((("amethyst", "query", "planner"), 1), (("query", "planner"), 2101)):
        tokens = " AND ".join(f"hasToken(body, '{term}')" for term in terms)
        phrase = ", ".join(f"'{term}'" for term in terms)
        yield Case(
            "adjacent_phrase", " ".join(terms),
            f"WHERE {tokens} AND hasSubstr(splitByNonAlpha(body), [{phrase}])", token_indexes,
            block * number,
        )
    for name, width in (("narrow", 60), ("wide", rows // 2)):
        yield Case(
            "time_range", name,
            "WHERE created_at >= toDateTime('2020-01-01 00:00:00', 'UTC') "
            f"AND created_at < toDateTime('2020-01-01 00:00:00', 'UTC') + INTERVAL {width} SECOND",
            ("time_minmax",), width - 1,
        )


def sensitivity_cases(rows, profile):
    if profile == "body":
        return [
            case._replace(workload=workload, projection=projection)
            for case in cases(rows)
            if case.workload == "whole_token" and case.parameter in {"amethyst", "quartz"}
            for workload, projection in (("token_id", "id"), ("token_id_body", "id, body"))
        ]
    if profile == "title":
        return [
            case._replace(candidates=("title_ngram", "title_full_text_ngram"))
            for case in cases(rows)
            if (case.workload, case.parameter) in {
                ("field_prefix", "postgresrare"), ("substring", "needleone"),
            }
        ]
    if profile == "placement":
        return [
            case for case in cases(rows)
            if (case.workload, case.parameter) in {
                ("whole_token", "amethyst"), ("substring", "needleone"),
            }
        ]
    return [
        Case("native_phrase", term, f"WHERE hasPhrase(body, '{term}')",
             ("body_full_text", "body_text_positions"), count * (rows // 10_000))
        for term, count in (("amethyst query planner", 1), ("query planner", 2101))
    ]


def capture(*command):
    return subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def load_corpus(command, corpus, rows):
    with gzip.open(corpus, "rb") as source:
        with subprocess.Popen((*command, "--query", "INSERT INTO documents FORMAT CSVWithNames"),
                              stdin=subprocess.PIPE) as loader:
            for line in itertools.islice(source, rows + 1):
                loader.stdin.write(line)
            loader.stdin.close()
            if loader.wait():
                raise RuntimeError("ClickHouse corpus import failed")


def json_rows(query, sql):
    return [json.loads(row) for row in query(f"{sql} FORMAT JSONEachRow").splitlines()]


def fingerprint(query, case):
    hash_sql = "cityHash64(id, body)" if case.projection == "id, body" else "cityHash64(id)"
    row, = json_rows(
        query, f"SELECT count() AS matches, sumWithOverflow({hash_sql}) AS sum_hash, "
        f"groupBitXor({hash_sql}) AS xor_hash FROM ({case.sql})",
    )
    if int(row["matches"]) != case.expected_rows:
        raise RuntimeError(f"Unexpected row count for {case.workload}/{case.parameter}: {row}")
    return row


def measure(query, case, tag, repeats, warmups):
    repetitions = (f"{case.sql} FORMAT Null;\n") * (repeats + warmups)
    query(f"SET log_comment = '{tag}';\n{repetitions}SYSTEM FLUSH LOGS query_log;")
    samples = json_rows(query, f"""
        SELECT dateDiff('microsecond', query_start_time_microseconds, event_time_microseconds) AS elapsed_us,
               read_rows, read_bytes
        FROM system.query_log
        WHERE type = 'QueryFinish' AND query_kind = 'Select' AND log_comment = '{tag}'
        ORDER BY query_start_time_microseconds, event_time_microseconds
    """)
    if len(samples) != repeats + warmups:
        raise RuntimeError(f"Expected {repeats + warmups} query log rows for {tag}, found {len(samples)}")
    return samples[warmups:]


def summarize(samples):
    groups = {}
    for s in samples:
        key = (s["workload"], s["parameter"], s["index"])
        groups.setdefault(key, []).append(s)
    output = []
    for (workload, parameter, index), rows in groups.items():
        times = sorted(int(row["elapsed_us"]) / 1000 for row in rows)
        baseline = groups[workload, parameter, "none"]
        p50 = statistics.median(times)
        output.append(dict(
            rows_loaded=rows[0]["rows_loaded"], granularity=rows[0]["granularity"],
            workload=workload, parameter=parameter, index=index, matches=rows[0]["matches"],
            samples=len(times), p50_ms=p50, p95_ms=times[math.ceil(0.95 * len(times)) - 1],
            baseline_p50_ms=statistics.median(int(row["elapsed_us"]) / 1000 for row in baseline),
            read_rows_median=statistics.median(int(row["read_rows"]) for row in rows),
            read_bytes_median=statistics.median(int(row["read_bytes"]) for row in rows),
        ))
    return sorted(output, key=lambda row: (row["workload"], row["parameter"], row["index"]))


def build_candidate(query, index, definition, index_size, args, round_number, position):
    start = time.perf_counter()
    query(f"ALTER TABLE documents ADD INDEX trial {definition} GRANULARITY 1;"
          "ALTER TABLE documents MATERIALIZE INDEX trial SETTINGS mutations_sync = 2;")
    build_ms = (time.perf_counter() - start) * 1000
    path = query("SELECT path FROM system.parts WHERE active AND table = 'documents' FORMAT TSVRaw")
    return dict(rows_loaded=args.rows, granularity=args.granularity, round=round_number,
                index=index, group_position=position, materialize_wall_ms=round(build_ms, 3),
                index_bytes=index_size(path))


def experiment(query, index_size, args, candidates):
    workloads = [] if args.build_only else list(cases(args.rows, args.extra_full_text))
    if args.time_only:
        workloads = [case for case in workloads if case.workload == "time_range"]
    if args.text_sensitivity:
        workloads = sensitivity_cases(args.rows, args.text_sensitivity)
    reference = {case: fingerprint(query, case) for case in workloads}
    samples, builds, plans = [], [], []
    for round_number in range(1, args.rounds + 1):
        indexes = list(candidates) if args.build_only else ["none", *candidates]
        rng = random.Random(args.seed + round_number)
        rng.shuffle(indexes)
        ordered_cases = workloads.copy()
        rng.shuffle(ordered_cases)
        for position, index in enumerate(indexes, 1):
            print(f"{args.rows} rows, round {round_number}/{args.rounds}, {index}", file=sys.stderr)
            if query("SELECT count() FROM system.data_skipping_indices WHERE table = 'documents'") != "0":
                raise RuntimeError("Expected no secondary indexes at the start of a group")
            if index != "none":
                builds.append(build_candidate(query, index, candidates[index], index_size,
                                              args, round_number, position))
            for case_number, case in enumerate(ordered_cases, 1):
                if index != "none" and index not in case.candidates:
                    continue
                if fingerprint(query, case) != reference[case]:
                    raise RuntimeError(f"Index changed result IDs for {index}, {case}")
                context = dict(rows_loaded=args.rows, granularity=args.granularity, round=round_number,
                               index=index, group_position=position, workload=case.workload,
                               parameter=case.parameter, matches=case.expected_rows)
                explain_settings = "" if args.version == LEGACY_VERSION else " SETTINGS use_skip_indexes_on_data_read = 0"
                explanation = query(f"EXPLAIN indexes=1 {case.sql}{explain_settings}")
                plans.append(dict(**context, sql=case.sql, plan=explanation))
                tag = f"bench_{round_number}_{position}_{case_number}"
                for number, sample in enumerate(measure(query, case, tag, args.repeats, args.warmups), 1):
                    samples.append(dict(**context, sample=number, **sample))
            if index != "none":
                query("ALTER TABLE documents DROP INDEX trial SETTINGS mutations_sync = 2")
    return samples, builds, plans


def save_csv(path, values):
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(values[0]))
        writer.writeheader()
        writer.writerows(values)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=(LEGACY_VERSION, STABLE_VERSION), default=STABLE_VERSION,
                        help="pinned upstream ClickHouse version (default: %(default)s)")
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--granularity", type=int, default=8192)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--seed", type=int, default=25308)
    parser.add_argument("--build-only", action="store_true", help="measure only index creation time and size")
    parser.add_argument("--extra-full-text", action="store_true",
                        help="also compare full-text indexes on SKU and title")
    parser.add_argument("--time-only", action="store_true",
                        help="compare only the time ranges and minmax")
    parser.add_argument("--text-sensitivity", choices=("placement", "phrase", "title", "body"),
                        help="run rare-text placement, native phrase, paired title, or body projection controls")
    parser.add_argument("--layout", choices=("ordered", "shuffled", "clustered"), default="ordered",
                        help="sort by ID, a hash of ID, or group the rare text together")
    parser.add_argument("--corpus", type=Path, default=CORPUS, help="path to the shared corpus CSV.gz")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 10_000 <= args.rows <= 1_000_000 or args.rows % 10_000:
        parser.error("--rows must be a multiple of 10000 from 10000 to 1000000")
    if min(args.granularity, args.rounds, args.repeats) < 1 or args.warmups < 0:
        parser.error("granularity, rounds and repeats must be positive, and warmups nonnegative")
    if args.time_only and args.extra_full_text:
        parser.error("--time-only and --extra-full-text select different workloads")
    if args.text_sensitivity and (args.version != STABLE_VERSION or args.time_only
                                  or args.extra_full_text or args.build_only):
        parser.error("--text-sensitivity requires the stable version and a standalone query benchmark")
    if args.layout == "clustered" and args.text_sensitivity != "placement":
        parser.error("--layout clustered is available for the placement control")
    corpus_digest = hashlib.sha256(args.corpus.read_bytes()).hexdigest()
    image = f"clickhouse/clickhouse-server:{args.version}"
    legacy = args.version == LEGACY_VERSION
    # Newer clients resolve the container hostname even on local connections.
    # Keep that lookup local in the isolated network namespace.
    host_options = () if legacy else ("--hostname", "clickhouse-bench", "--add-host", "clickhouse-bench:127.0.0.1")
    container = capture(
        "docker", "run", "-d", "--rm", "--network", "none", "--cpus", "2", "--memory", "4g",
        *host_options, "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", image,
    )
    try:
        command = ("docker", "exec", "-i", container, "clickhouse-client", "--max_threads=2",
                   "--date_time_input_format=best_effort",
                   "--use_query_cache=0", "--use_query_condition_cache=0")
        if legacy:
            command += ("--allow_experimental_full_text_index=1",)

        def query(sql):
            return capture(*command, "--multiquery", "--query", sql)

        for _ in range(60):
            result = subprocess.run((*command, "--query", "SELECT version()"), text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("ClickHouse did not become ready")
        if result.stdout.strip() != args.version:
            raise RuntimeError(f"Expected ClickHouse {args.version}, found {result.stdout.strip()}")
        schema = (ROOT / "schema.sql").read_text()
        if args.layout == "shuffled":
            schema = schema.replace("ORDER BY id", "ORDER BY (cityHash64(id), id)")
        if args.layout == "clustered":
            schema = schema.replace("ORDER BY id", "ORDER BY (hasToken(body, 'amethyst'), id)")
        schema = schema.replace("index_granularity = 8192", f"index_granularity = {args.granularity}")
        if args.text_sensitivity == "phrase":
            schema = schema.rstrip().removesuffix(";") + ", allow_experimental_text_index_phrase_search = 1;"
        query(schema)
        load_corpus(command, args.corpus, args.rows)
        query("OPTIMIZE TABLE documents FINAL")
        part, = json_rows(query, """
            SELECT count() AS parts, sum(rows) AS rows, sum(marks) AS marks
            FROM system.parts WHERE active AND table = 'documents'
        """)
        if int(part["rows"]) != args.rows or int(part["parts"]) != 1:
            raise RuntimeError(f"Expected {args.rows} rows in one part: {part}")
        def index_size(path):
            sizes = capture(
                "docker", "exec", container, "find", path, "-maxdepth", "1", "-type", "f",
                "(", "-name", "skp_idx_trial.*", "-o", "-name", "skp_idx.packed", ")",
                "-exec", "stat", "-c", "%s", "{}", "+",
            )
            if not sizes:
                raise RuntimeError(f"No materialized index files found at {path}")
            return sum(int(size) for size in sizes.splitlines())

        candidates = {**INDEXES, **EXTRA_FULL_TEXT} if args.extra_full_text else INDEXES
        if args.time_only:
            candidates = {"time_minmax": INDEXES["time_minmax"]}
        if not legacy:
            candidates = {name: TEXT_INDEXES.get(name, definition)
                          for name, definition in candidates.items()}
        if args.text_sensitivity == "placement":
            candidates = {name: candidates[name] for name in ("title_ngram", "body_tokenbf", "body_full_text")}
        if args.text_sensitivity == "body":
            candidates = {name: candidates[name] for name in ("body_tokenbf", "body_full_text")}
        if args.text_sensitivity == "phrase":
            candidates = {"body_full_text": candidates["body_full_text"], **POSITIONAL_TEXT}
        if args.text_sensitivity == "title":
            candidates = {"title_ngram": candidates["title_ngram"],
                          "title_full_text_ngram": TEXT_INDEXES["title_full_text_ngram"]}
        samples, builds, plans = experiment(query, index_size, args, candidates)
        args.output.mkdir(parents=True, exist_ok=True)
        if not args.build_only:
            save_csv(args.output / "comparison.csv", summarize(samples))
            save_csv(args.output / "samples.csv", samples)
            (args.output / "plans.json").write_text(json.dumps(plans, indent=2) + "\n")
        save_csv(args.output / "builds.csv", builds)
        image_id = capture("docker", "inspect", "--format", "{{.Image}}", container)
        metadata = dict(
            version=args.version, image=image, image_id=image_id,
            image_digests=json.loads(capture("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id)),
            docker_engine=capture("docker", "info", "--format", "{{.ServerVersion}} {{.Architecture}}"),
            corpus_sha256=corpus_digest, rows=args.rows, granularity=args.granularity,
            rounds=args.rounds, repeats=args.repeats, warmups=args.warmups, seed=args.seed,
            cpus=2, memory="4g", max_threads=2, part=part, schema=query("SHOW CREATE TABLE documents FORMAT TSVRaw"),
            candidates=candidates, build_only=args.build_only, layout=args.layout, time_only=args.time_only,
            text_sensitivity=args.text_sensitivity, index_size_metric="sum_of_index_file_bytes",
        )
        (args.output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        print(f"Wrote ClickHouse results to {args.output}")
    finally:
        subprocess.run(("docker", "stop", container), stdout=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    main()
