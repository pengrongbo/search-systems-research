#!/usr/bin/env python3
import argparse
import csv
import json
import math
import random
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IMAGE = "postgres:18.6"
INDEXES = {
    "btree_sku": "btree (sku)",
    "hash_sku": "hash (sku)",
    "btree_title": "btree (title)",
    "btree_vector": "btree (search_vector)",
    "btree_prefix": "btree (title text_pattern_ops)",
    "gin_trgm": "gin (title gin_trgm_ops)",
    "gist_trgm": "gist (title gist_trgm_ops)",
    "gin_fts": "gin (search_vector)",
    "gist_fts": "gist (search_vector)",
    "btree_date": "btree (created_at)",
    "brin_date": "brin (created_at)",
}


def queries(table, rows):
    def select(clause):
        return f"SELECT id FROM {table} {clause}"

    for sku in ("SKU-42", "absent"):
        yield "sku", sku, select(f"WHERE sku = '{sku}'"), ("btree_sku", "hash_sku")
    for term in ("postgresrare", "postgresmid", "postgrescommon", "absent"):
        yield "prefix", term, select(f"WHERE title LIKE '{term}%'"), ("btree_title", "btree_prefix", "gin_trgm")
    for term in ("needleone", "needletwo", "needlethree", "absent"):
        yield "substring", term, select(f"WHERE title ILIKE '%{term}%'"), ("btree_title", "gin_trgm", "gist_trgm")
    yield "substring", "pg", select("WHERE title ILIKE '%pg%'"), ("btree_title", "gin_trgm", "gist_trgm")
    yield "similarity", "postgress", (
        f"SELECT id, title <-> 'postgress' AS distance FROM {table} ORDER BY distance LIMIT 10"
    ), ("btree_title", "gist_trgm")
    for term in ("amethyst", "cobalt", "quartz", "absent", '"amethyst query planner"', '"query planner"'):
        query = f"websearch_to_tsquery('english', '{term}')"
        match = f"WHERE search_vector @@ {query}"
        workload = "fts_phrase" if term.startswith('"') else "fts"
        yield workload, term, select(match), ("btree_vector", "gin_fts", "gist_fts")
        yield "fts_rank", term, select(
            f"{match} ORDER BY ts_rank_cd(search_vector, {query}) DESC, id LIMIT 20"
        ), ("btree_vector", "gin_fts", "gist_fts")
    yield from date_queries(table, rows)


def date_queries(table, rows):
    for label, width in (("narrow", 60), ("wide", rows // 2)):
        yield "date_range", label, (
            f"SELECT id FROM {table} WHERE created_at >= '2020-01-01 00:00:00+00' "
            f"AND created_at < timestamptz '2020-01-01 00:00:00+00' + interval '{width} seconds'"
        ), ("btree_date", "brin_date")
    yield "latest", "20", f"SELECT id FROM {table} ORDER BY created_at DESC LIMIT 20", ("btree_date",)


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, text=True, check=True, stdout=subprocess.PIPE).stdout.strip()


def explain_sql(sql):
    return f"EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, FORMAT JSON) {sql};"


def nodes(plan):
    yield plan["Node Type"]
    for child in plan.get("Plans", []):
        yield from nodes(child)


def measure(psql, sql, repeats, warmups):
    command = explain_sql(sql)
    output = psql("\n".join([command] * (warmups + repeats)))
    decoder = json.JSONDecoder()
    samples = []
    position = 0
    for _ in range(warmups + repeats):
        while position < len(output) and output[position].isspace():
            position += 1
        result, position = decoder.raw_decode(output, position)
        samples.append(result[0])
    if output[position:].strip():
        raise RuntimeError("Unexpected trailing EXPLAIN output")
    return samples[warmups:]


def fingerprint(psql, workload, sql):
    # Distance ties may return different rows while producing a valid nearest-neighbor result.
    key = "distance" if workload == "similarity" else "id"
    return psql(f"""
        SELECT count(*) || ':' ||
               coalesce(md5(string_agg({key}::text, ',' ORDER BY {key})), '')
        FROM ({sql}) AS matched;
    """)


def round_order(items, seed, round_number):
    shuffled = list(items)
    random.Random(seed + round_number).shuffle(shuffled)
    return shuffled


def build_index(psql, table, index):
    return json.loads(psql(f"""
        CREATE TEMP TABLE build_metrics (value json);
        DO $build$
        DECLARE
            start_lsn pg_lsn := pg_current_wal_insert_lsn();
            started timestamptz := clock_timestamp();
            elapsed_ms double precision;
            wal_bytes numeric;
        BEGIN
            CREATE INDEX trial_idx ON {table} USING {INDEXES[index]};
            elapsed_ms := extract(epoch FROM clock_timestamp() - started) * 1000;
            wal_bytes := pg_wal_lsn_diff(pg_current_wal_insert_lsn(), start_lsn);
            INSERT INTO build_metrics VALUES (json_build_object(
                'build_ms', elapsed_ms,
                'build_wal_bytes', wal_bytes,
                'index_bytes', pg_relation_size('trial_idx')
            ));
        END
        $build$;
        SELECT value FROM build_metrics;
    """))


def build_only_benchmark(psql, args):
    psql((ROOT / "setup.sql").read_text(), "-v", f"rows={args.rows}")
    results = []
    for table, indexes in (
        ("bench_ordered", tuple(INDEXES)),
        ("bench_shuffled", ("btree_date", "brin_date")),
    ):
        for round_number in range(1, args.rounds + 1):
            for position, index in enumerate(round_order(indexes, args.seed, round_number), 1):
                if psql(f"SELECT count(*) FROM pg_index WHERE indrelid = '{table}'::regclass;") != "0":
                    raise RuntimeError(f"{table} must start each build with zero indexes")
                print(f"Build {args.rows} {round_number}/{args.rounds}: {table} / {index}",
                      file=sys.stderr)
                result = build_index(psql, table, index)
                results.append(dict(rows_loaded=args.rows, layout=table, index=index,
                                    round=round_number, group_position=position, **result))
                psql("DROP INDEX trial_idx;")
    return results


def work_mem_benchmark(psql, args):
    psql((ROOT / "setup.sql").read_text(), "-v", f"rows={args.rows}")
    cases = [
        case for case in queries("bench_ordered", args.rows)
        if (case[0], case[1]) in {("fts_phrase", '"query planner"'), ("fts_rank", "quartz")}
    ]
    reference = {workload: fingerprint(psql, workload, sql) for workload, _, sql, _ in cases}
    samples, plans = [], []
    for round_number in range(1, args.rounds + 1):
        for index in round_order(("none", "gin_fts"), args.seed, round_number):
            if index == "gin_fts":
                build_index(psql, "bench_ordered", index)
            trials = [(memory, case) for memory in (4, 64) for case in cases]
            for memory, (workload, parameter, sql, _) in round_order(trials, args.seed + 200, round_number):
                def session(statement):
                    return psql(f"SET work_mem = '{memory}MB';\n{statement}")

                if fingerprint(session, workload, sql) != reference[workload]:
                    raise RuntimeError(f"Result changed for {index}/{memory}/{workload}")
                reports = measure(session, sql, args.repeats, args.warmups)
                group = dict(round=round_number, index=index, work_mem_mib=memory, workload=workload,
                             parameter=parameter)
                plans.append(dict(**group, sql=sql, plan=reports[-1]))
                for number, report in enumerate(reports, 1):
                    def bitmap_counts(plan):
                        yield (plan.get("Exact Heap Blocks", 0), plan.get("Lossy Heap Blocks", 0),
                               plan.get("Rows Removed by Index Recheck", 0))
                        for child in plan.get("Plans", []):
                            yield from bitmap_counts(child)

                    exact, lossy, rechecks = map(sum, zip(*bitmap_counts(report["Plan"])))
                    samples.append(dict(**group, sample=number, ms=report["Execution Time"],
                                        exact_blocks=exact, lossy_blocks=lossy, removed_by_recheck=rechecks))
            if index == "gin_fts":
                psql("DROP INDEX trial_idx;")
    save_csv(args.output / "samples.csv", samples)
    (args.output / "plans.json").write_text(json.dumps(plans, indent=2) + "\n")


def benchmark(psql, args):
    psql((ROOT / "setup.sql").read_text(), "-v", f"rows={args.rows}")
    results = {}
    samples = []
    plans = []
    builds = []
    layouts = (
        ("bench_ordered", list(queries("bench_ordered", args.rows))),
        ("bench_shuffled", list(date_queries("bench_shuffled", args.rows))),
    )
    if args.fts_only:
        table, cases = layouts[0]
        layouts = ((table, [case for case in cases if case[0].startswith("fts")]),)
    for table, cases in layouts:
        # Establish the reference result independently of the randomized timing order.
        if psql(f"SELECT count(*) FROM pg_index WHERE indrelid = '{table}'::regclass;") != "0":
            raise RuntimeError(f"{table} must have zero indexes for the reference results")
        reference = {
            (workload, parameter): fingerprint(psql, workload, sql)
            for workload, parameter, sql, _ in cases
        }
        candidates = ["none", *(index for index in INDEXES if any(index in case[3] for case in cases))]
        for round_number in range(1, args.rounds + 1):
            order = round_order(candidates, args.seed, round_number)
            query_order = round_order(cases, args.seed + 200, round_number)
            for group_position, index in enumerate(order, start=1):
                if psql(f"SELECT count(*) FROM pg_index WHERE indrelid = '{table}'::regclass;") != "0":
                    raise RuntimeError(f"{table} must start each group with zero indexes")
                selected = [case for case in query_order if index == "none" or index in case[3]]
                print(f"Read {round_number}/{args.rounds}: {table} / {index}", file=sys.stderr)
                size = 0
                build_ms = 0
                if index != "none":
                    build = build_index(psql, table, index)
                    build_ms, size = build["build_ms"], build["index_bytes"]
                    builds.append(dict(rows_loaded=args.rows, layout=table, index=index,
                                       round=round_number, group_position=group_position, **build))
                for workload, parameter, sql, _ in selected:
                    expected = reference[workload, parameter]
                    reports = measure(psql, sql, args.repeats, args.warmups)
                    actual = reports[-1]["Plan"]["Actual Rows"]
                    if actual != int(expected.split(":", 1)[0]) or fingerprint(
                        psql, workload, sql
                    ) != expected:
                        raise RuntimeError(f"Result changed for {table}, {index}, {workload}, {parameter}")
                    key = (table, workload, parameter, index)
                    result = results.setdefault(key, dict(timings=[], round_p50=[], build_ms=[], index_bytes=size,
                                                         result_rows=actual))
                    result["build_ms"].append(build_ms)
                    result["round_p50"].append(statistics.median(report["Execution Time"] for report in reports))
                    for sample_number, report in enumerate(reports, start=1):
                        plan = report["Plan"]
                        elapsed = report["Execution Time"]
                        result["timings"].append(elapsed)
                        samples.append(dict(
                            rows_loaded=args.rows, layout=table, workload=workload,
                            parameter=parameter, index=index, round=round_number,
                            group_position=group_position, sample=sample_number,
                            execution_ms=elapsed, planning_ms=report.get("Planning Time"),
                            shared_hit_blocks=plan.get("Shared Hit Blocks", 0),
                            shared_read_blocks=plan.get("Shared Read Blocks", 0),
                            temp_read_blocks=plan.get("Temp Read Blocks", 0),
                            temp_written_blocks=plan.get("Temp Written Blocks", 0),
                            plan=" / ".join(nodes(plan)),
                        ))
                    plans.append(dict(table=table, workload=workload, parameter=parameter,
                                      index=index, round=round_number, group_position=group_position,
                                      sql=sql, explain=reports[-1]))
                if index != "none":
                    psql("DROP INDEX trial_idx;")
    summary = []
    for (table, workload, parameter, index), result in results.items():
        timings = sorted(result["timings"])
        p50 = statistics.median(timings)
        baseline = results[table, workload, parameter, "none"]
        summary.append(dict(
            rows_loaded=args.rows, layout=table, workload=workload, parameter=parameter,
            index=index, result_rows=result["result_rows"], rounds=args.rounds, samples=len(timings),
            p50_ms=p50, p95_ms=timings[math.ceil(0.95 * len(timings)) - 1],
            round_p50_min_ms=min(result["round_p50"]), round_p50_max_ms=max(result["round_p50"]),
            speedup_p50=round(statistics.median(baseline["timings"]) / p50, 3) if p50 else "",
            index_bytes=result["index_bytes"], build_ms=round(statistics.median(result["build_ms"]), 1),
        ))
    return summary, samples, plans, builds


def compare_indexes(results):
    btree_for = {
        "sku": "btree_sku",
        "prefix": "btree_title",
        "substring": "btree_title",
        "similarity": "btree_title",
        "fts": "btree_vector",
        "fts_phrase": "btree_vector",
        "fts_rank": "btree_vector",
        "date_range": "btree_date",
        "latest": "btree_date",
    }
    columns = ("rows_loaded", "layout", "workload", "parameter")
    lookup = {}
    for result in results:
        key = tuple(result[column] for column in columns)
        lookup.setdefault(key, {})[result["index"]] = result
    for key, alternatives in sorted(lookup.items()):
        btree_name = btree_for[key[2]]
        baseline, btree = alternatives["none"], alternatives[btree_name]
        other_indexes = sorted(alternatives.keys() - {"none", btree_name}) or [btree_name]
        for index in other_indexes:
            other = alternatives[index]
            yield dict(
                zip(columns, key),
                result_rows=baseline["result_rows"],
                btree_index=btree_name, alternate_index=index,
                no_index_p50_ms=baseline["p50_ms"], btree_p50_ms=btree["p50_ms"],
                alternate_p50_ms=other["p50_ms"],
                no_index_p95_ms=baseline["p95_ms"], btree_p95_ms=btree["p95_ms"],
                alternate_p95_ms=other["p95_ms"],
            )


def write_benchmark(psql, args):
    rows = args.rows
    batch = min(1000, rows // 10)
    source = "SELECT id, sku, title, body, created_at FROM bench_ordered"
    # Stage the insert payload so every index receives the same batch without scanning the source.
    psql(f"""
        CREATE TABLE write_payload AS
        SELECT id + {rows} AS id, sku || '-new' AS sku, title, body,
               created_at + interval '1 day' AS created_at
        FROM ({source} WHERE id <= {batch} ORDER BY id) AS originals;
        VACUUM ANALYZE write_payload;
    """)
    workloads = {
        "insert": "INSERT INTO bench_write (id, sku, title, body, created_at) "
                  "SELECT id, sku, title, body, created_at FROM write_payload ORDER BY id",
        "update": "UPDATE bench_write SET title = title || ' revised', "
                  "body = body || ' Revised document.' "
                  f"WHERE id > {rows - batch} AND id <= {rows}",
    }
    results = []
    for round_number in range(1, args.rounds + 1):
        for position, index in enumerate(round_order(("none", *INDEXES), args.seed + 100, round_number), 1):
            print(f"Write {round_number}/{args.rounds}: {index}", file=sys.stderr)
            psql(f"""
                CREATE TABLE bench_write (LIKE bench_ordered INCLUDING GENERATED);
                INSERT INTO bench_write (id, sku, title, body, created_at) {source} ORDER BY id;
            """)
            if index != "none":
                psql(f"CREATE INDEX write_idx ON bench_write USING {INDEXES[index]};")
            psql("VACUUM ANALYZE bench_write;")
            for workload, sql in workloads.items():
                report = measure(psql, sql, repeats=1, warmups=0)[0]
                plan = report["Plan"]
                results.append(dict(
                    rows_loaded=rows, index=index, workload=workload, round=round_number,
                    group_position=position, batch_rows=batch, execution_ms=report["Execution Time"],
                    wal_bytes=plan.get("WAL Bytes", 0), wal_fpi=plan.get("WAL FPI", 0),
                ))
            psql("DROP TABLE bench_write;")
    return results


def save_csv(path, rows):
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Benchmark search indexes in PostgreSQL 18.6 Docker.")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--seed", type=int, default=186)
    parser.add_argument("--build-only", action="store_true", help="measure standalone creation of all candidate indexes")
    parser.add_argument("--fts-only", action="store_true", help="run keyword, phrase and rank workloads only")
    parser.add_argument("--work-mem-control", action="store_true", help="compare 4 and 64 MiB for common phrase and rank queries")
    parser.add_argument("--writes", action="store_true", help="also measure batch inserts and updates")
    parser.add_argument("--output", type=Path, default=Path("search-results"))
    args = parser.parse_args()
    if args.rows < 100 or args.repeats < 1 or args.rounds < 1 or args.warmups < 0:
        parser.error("require rows >= 100, repeats >= 1, rounds >= 1 and warmups >= 0")
    if args.work_mem_control and (args.build_only or args.fts_only or args.writes):
        parser.error("--work-mem-control is a standalone benchmark")
    if args.build_only and (args.fts_only or args.writes):
        parser.error("--build-only cannot be combined with --fts-only or --writes")
    if not shutil.which("docker"):
        parser.exit(1, "Docker CLI not found. Install and start Docker to run this benchmark.\n")
    engine = json.loads(run("docker", "info", "--format",
                            '{"server_version":{{json .ServerVersion}},"architecture":{{json .Architecture}},'
                            '"cpus":{{json .NCPU}},"memory_bytes":{{json .MemTotal}}}'))
    container = run(
        "docker", "run", "-d", "--rm", "--network", "none",
        "--cpus", "2", "--memory", "4g", "--shm-size", "512m",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", IMAGE,
        "-c", "autovacuum=off", "-c", "shared_buffers=256MB",
        "-c", "effective_cache_size=2GB", "-c", "jit=off",
    )
    try:
        for _ in range(60):
            ready = subprocess.run(
                ["docker", "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostgreSQL did not become ready within 60 seconds")

        def psql(sql, *options):
            return run("docker", "exec", "-i", container, "psql", "-XAtq", "-U", "postgres",
                       "-v", "ON_ERROR_STOP=1", *options, stdin=sql)

        version = psql("SHOW server_version_num;")
        if version != "180006":
            raise RuntimeError(f"Expected PostgreSQL 18.6, found server_version_num={version}")
        image_ref = run("docker", "inspect", "--format", "{{.Image}}", container)
        digests = json.loads(run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_ref))
        args.output.mkdir(parents=True, exist_ok=True)
        metadata = dict(
            protocol=4, image=IMAGE, image_id=image_ref, repo_digests=digests,
            engine=engine, container_cpus=2, container_memory="4g", container_shared_memory="512m",
            postgres_version=psql("SELECT version();"),
            postgres_settings=json.loads(psql(
                "SELECT json_object_agg(name, setting || coalesce(' ' || unit, '')) "
                "FROM pg_settings WHERE category <> 'Customized Options';"
            )),
            rows=args.rows, repeats=args.repeats, rounds=args.rounds, warmups=args.warmups, seed=args.seed, fts_only=args.fts_only,
        )
        metadata["build_only"] = args.build_only
        metadata["work_mem_control"] = args.work_mem_control
        (args.output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        if args.work_mem_control:
            work_mem_benchmark(psql, args)
            return
        if args.build_only:
            save_csv(args.output / "builds.csv", build_only_benchmark(psql, args))
            print(f"Wrote build results to {args.output}")
            return
        results, samples, plans, builds = benchmark(psql, args)
        save_csv(args.output / "builds.csv", builds)
        save_csv(args.output / "results.csv", results)
        save_csv(args.output / "comparison.csv", list(compare_indexes(results)))
        save_csv(args.output / "samples.csv", samples)
        (args.output / "plans.json").write_text(json.dumps(plans, indent=2) + "\n")
        if args.writes:
            save_csv(args.output / "writes.csv", write_benchmark(psql, args))
        print(f"Wrote results to {args.output}")
    finally:
        subprocess.run(["docker", "stop", container], stdout=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    main()
