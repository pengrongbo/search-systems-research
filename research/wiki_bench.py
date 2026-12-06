#!/usr/bin/env python3
"""Benchmark full-text indexes on a pinned Wikimedia CSV in isolated Docker containers."""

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

IMAGES = {"pg": "postgres:18.6", "ch": "clickhouse/clickhouse-server:26.11.11.13"}
INDEXES = {
    "pg": {"none": "", "gin": "USING gin (vector)", "gist": "USING gist (vector)"},
    "ch": {
        "none": "",
        "token_bloom": "lowerUTF8(body) TYPE tokenbf_v1(8192, 3, 0)",
        "text": "lowerUTF8(body) TYPE text(tokenizer = 'splitByNonAlpha')",
        "positions": "lowerUTF8(body) TYPE text(tokenizer = 'splitByNonAlpha', support_phrase_search = 1)",
    },
}
PG_COLUMNS = """id bigint NOT NULL, title text NOT NULL, body text NOT NULL,
vector tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED"""
CH_COLUMNS = """id UInt64, title String, body String"""
CH_LAYOUT = """ENGINE = MergeTree ORDER BY id SETTINGS index_granularity = 8192,
allow_experimental_text_index_phrase_search = 1"""
TERMS = ("united states", "quantum entanglement")
COLD_TERM = TERMS[0]
COLD_HELPER = """find "$1" -type f -exec sh -ec '
    for file do dd if="$file" iflag=nocache count=0 status=none; done
' sh {} +"""


def run(command, stdin=None):
    return subprocess.run(command, input=stdin, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


class Server:
    def __init__(self, args):
        self.engine = args.engine
        self.pg = args.engine == "pg"
        self.cache_profile = args.profile == "cache"
        self.image = IMAGES[args.engine]
        self.storage = "/var/lib/postgresql" if self.pg else "/var/lib/clickhouse"
        self.columns = PG_COLUMNS if self.pg else CH_COLUMNS
        self.layout = "" if self.pg else CH_LAYOUT
        self.budget_mib = (768 if self.pg else 896) if self.cache_profile else 4096
        self.build_budget_mib = 4096 if not self.pg else self.budget_mib
        self.current_budget_mib = self.build_budget_mib
        settings = (
            "-c", "shared_buffers=64MB", "-c", "work_mem=8MB",
            "-c", "maintenance_work_mem=96MB", "-c", "autovacuum=off", "-c", "jit=off",
        ) if self.pg else ()
        env = "POSTGRES_HOST_AUTH_METHOD=trust" if self.pg else "CLICKHOUSE_SKIP_USER_SETUP=1"
        self.container = run((
            "docker", "run", "-d", "--network", "none", "--hostname", "wiki-bench",
            "--add-host", "wiki-bench:127.0.0.1", "--cpus", "2", "--memory",
            f"{self.build_budget_mib}m", "--memory-swap", f"{self.build_budget_mib}m", "-v", self.storage, "-e", env, self.image, *settings,
        ))
        if self.pg:
            client = ("psql", "-XAtq", "-U", "postgres", "-v", "ON_ERROR_STOP=1")
        else:
            read_settings = ("--max_threads=1", "--max_block_size=256",
                             "--preferred_block_size_bytes=2097152") if self.cache_profile else ("--max_threads=2",)
            client = ("clickhouse-client", "--multiquery", *read_settings,
                      "--use_query_cache=0", "--use_query_condition_cache=0",
                      "--input_format_parallel_parsing=0", "--max_insert_block_size=2048",
                      "--max_insert_block_size_bytes=16777216",
                      "--min_insert_block_size_rows=4096", "--min_insert_block_size_bytes=33554432")
        self.client = ("docker", "exec", "-i", self.container, *client)

    def query(self, sql):
        return run(self.client, stdin=sql.rstrip(";\n ") + ";\n")

    def ready(self):
        for _ in range(90):
            result = subprocess.run(
                (*self.client, "-h", "127.0.0.1"), input="SELECT version();\n", text=True,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                return result.stdout.strip()
            time.sleep(1)
        raise RuntimeError("Database did not become ready")

    def load(self, corpus, rows):
        self.query(f"CREATE TABLE articles ({self.columns}) {self.layout}")
        self.query(f"CREATE TABLE payload ({self.columns}) {self.layout}")
        target, command, count = ("articles", self.client, 0)
        with gzip.open(corpus, "rb") as f:
            header = next(f)
            if header.strip() != b"id,title,body":
                raise RuntimeError("Expected id,title,body header")
            for table, portion in (("payload", itertools.islice(f, 12_000)),
                                   (target, f if rows is None else itertools.islice(f, rows))):
                sql = (f"COPY {table} (id, title, body) FROM STDIN WITH (FORMAT csv, HEADER)"
                       if self.pg else f"INSERT INTO {table} (id, title, body) FORMAT CSVWithNames")
                args = ("-c", sql) if self.pg else ("--query", sql)
                with subprocess.Popen((*command, *args), stdin=subprocess.PIPE) as proc:
                    proc.stdin.write(header)
                    for line in portion:
                        proc.stdin.write(line)
                        if table == target:
                            count += 1
                    proc.stdin.close()
                    if proc.wait():
                        raise RuntimeError(f"Import failed for {table}")
        if not count or (rows is not None and count != rows):
            raise RuntimeError(f"Expected requested corpus rows, loaded {count}")
        if self.pg:
            self.query("VACUUM ANALYZE articles; VACUUM ANALYZE payload")
        elif rows is not None:
            self.query("OPTIMIZE TABLE articles FINAL; OPTIMIZE TABLE payload FINAL")
        return count

    def add(self, table, index, populated=True):
        definition = INDEXES[self.engine][index]
        if self.pg:
            self.query(f"CREATE INDEX {table}_trial ON {table} {definition}")
        else:
            self.query(f"ALTER TABLE {table} ADD INDEX trial {definition} GRANULARITY 1")
            if populated:
                self.query(f"ALTER TABLE {table} MATERIALIZE INDEX trial SETTINGS mutations_sync=2")

    def drop(self, table):
        sql = (f"DROP INDEX {table}_trial" if self.pg
               else f"ALTER TABLE {table} DROP INDEX trial SETTINGS mutations_sync=2")
        self.query(sql)

    def size(self, table):
        if self.pg:
            return int(self.query(f"SELECT pg_table_size('{table}')"))
        return int(self.query(f"SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND table='{table}'"))

    def index_bytes(self, table):
        if self.pg:
            return int(self.query(f"SELECT pg_relation_size('{table}_trial')"))
        paths = self.query(f"SELECT path FROM system.parts WHERE active AND table='{table}'").splitlines()
        total = 0
        for path in paths:
            raw = run(("docker", "exec", self.container, "find", path, "-maxdepth", "1",
                       "(", "-name", "skp_idx_trial.*", "-o", "-name", "skp_idx.packed", ")",
                       "-type", "f", "-exec", "stat", "-c", "%s", "{}", "+"))
            total += sum(int(row) for row in raw.splitlines())
        return total

    def memory_limit(self, limit_mib):
        if limit_mib == self.current_budget_mib:
            return
        run(("docker", "stop", self.container))
        limit = f"{limit_mib}m"
        run(("docker", "update", "--memory", limit, "--memory-swap", limit, self.container))
        self.current_budget_mib = limit_mib
        self.restart()

    def restart(self):
        run(("docker", "start", self.container))
        self.ready()
        if not self.pg and self.cache_profile and self.current_budget_mib == self.budget_mib:
            self.query("SYSTEM STOP MERGES articles")

    def cold_restart(self):
        run(("docker", "stop", self.container))
        run(("docker", "run", "--rm", "--network", "none", "--volumes-from", f"{self.container}:ro",
             "--entrypoint", "sh", IMAGES["pg"], "-ec", COLD_HELPER, "--", self.storage))
        self.restart()

    def measure(self, sql, samples, tag, warmups=0, write=False):
        if self.pg:
            statement = f"EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, FORMAT JSON) {sql};\n"
            raw = self.query(statement * (samples + warmups))
            decoder = json.JSONDecoder()
            offset = 0
            values = []
            while raw[offset:].strip():
                offset += len(raw[offset:]) - len(raw[offset:].lstrip())
                value, offset = decoder.raw_decode(raw, offset)
                entry = value[0]
                plan = entry["Plan"]
                values.append(dict(ms=entry["Execution Time"], read_blocks=plan.get("Shared Read Blocks", 0),
                                   wal_bytes=plan.get("WAL Bytes", 0)))
        else:
            output = "" if write else " FORMAT Null"
            self.query(
                f"SET log_queries=1, log_queries_min_query_duration_ms=0, log_comment='{tag}';\n"
                + (f"{sql}{output};\n" * (samples + warmups))
            )
            log_query = f"""SELECT dateDiff('microsecond',query_start_time_microseconds,event_time_microseconds)/1000 AS ms,
              read_rows, read_bytes, written_rows FROM system.query_log
              WHERE type='QueryFinish' AND log_comment='{tag}' AND query_kind IN ('Select','Insert')
              ORDER BY query_start_time_microseconds, event_time_microseconds FORMAT JSONEachRow"""
            for _ in range(8):
                raw = self.query(f"SYSTEM FLUSH LOGS query_log; {log_query}")
                values = [json.loads(line) for line in raw.splitlines()]
                if len(values) >= samples + warmups:
                    break
                time.sleep(1)
        if len(values) != samples + warmups:
            raise RuntimeError(f"Expected {samples + warmups} samples for {tag}, found {len(values)}")
        return values[warmups:]

    def predicate(self, term):
        return (f"vector @@ phraseto_tsquery('english','{term}')" if self.pg
                else f"hasPhrase(lowerUTF8(body), '{term}')")

    def fingerprint(self, term):
        where = self.predicate(term)
        if self.pg:
            return self.query(f"SELECT count(*), coalesce(md5(string_agg(id::text, ',' ORDER BY id)), '') FROM articles WHERE {where}")
        return self.query(f"SELECT count(), sumWithOverflow(cityHash64(id)), groupBitXor(cityHash64(id)) FROM articles WHERE {where}")

    def close(self):
        subprocess.run(("docker", "rm", "-fv", self.container), stdout=subprocess.DEVNULL, check=False)


def stamp(samples, records, **metadata):
    for number, sample in enumerate(samples, 1):
        records.append(dict(**metadata, sample=number, **sample))


def reads(server, args):
    server.memory_limit(server.budget_mib)
    expected = {term: server.fingerprint(term) for term in TERMS}
    samples, builds = [], []
    indexes = list(INDEXES[server.engine])
    random.Random(181).shuffle(indexes)
    for index in indexes:
        print(f"{server.engine} {args.profile}: {index}", file=sys.stderr, flush=True)
        if index != "none":
            server.memory_limit(server.build_budget_mib)
            started = time.perf_counter()
            server.add("articles", index)
            builds.append(dict(index=index, build_wall_ms=(time.perf_counter()-started)*1000,
                               index_bytes=server.index_bytes("articles")))
            server.memory_limit(server.budget_mib)
        for term in TERMS:
            if server.fingerprint(term) != expected[term]:
                raise RuntimeError(f"Result fingerprint changed for {index}/{term}")
            condition = server.predicate(term)
            sql = f"SELECT id FROM articles WHERE {condition}"
            tag = f"read_{index}_{TERMS.index(term)}"
            if args.profile == "cache" and term == COLD_TERM:
                for trial in range(1, 4):
                    server.cold_restart()
                    stamp(server.measure(sql, 1, f"{tag}_cold_{trial}"), samples,
                          index=index, workload=term, cache="restart_fadvise", round=trial)
            stamp(server.measure(sql, 24, tag, warmups=2), samples, index=index, workload=term, cache="repeated", round=1)
            if server.pg and term == COLD_TERM:
                rank = "ts_rank_cd(vector, phraseto_tsquery('english','united states'))"
                ranked = f"{sql} ORDER BY {rank} DESC, id LIMIT 20"
                if args.profile == "cache":
                    for trial in range(1, 4):
                        server.cold_restart()
                        stamp(server.measure(ranked, 1, f"{tag}_ranked_cold_{trial}"), samples,
                              index=index, workload=f"{term} top20", cache="restart_fadvise", round=trial)
                stamp(server.measure(ranked, 24, tag, warmups=2), samples,
                      index=index, workload=f"{term} top20", cache="repeated", round=1)
        if index != "none":
            server.memory_limit(server.build_budget_mib)
            server.drop("articles")
    server.memory_limit(server.budget_mib)
    return samples, builds, expected


def writes(server, starting_rows=None):
    # In each round every candidate starts from the same loaded snapshot.
    # Measure a growing table with eight sequential, disjoint 1,000-row batches.
    samples=[]
    starting_query = "SELECT id,title,body FROM articles"
    if starting_rows is not None:
        starting_query += f" ORDER BY id LIMIT {starting_rows}"
    batch_source = """SELECT id, title, body, row_number() OVER (ORDER BY id) AS sequence FROM payload"""
    for round_number in range(1,4):
        indexes=list(INDEXES[server.engine])
        random.Random(300 + round_number).shuffle(indexes)
        for index in indexes:
            print(f"{server.engine} write round {round_number}: {index}",file=sys.stderr,flush=True)
            server.query(f"CREATE TABLE incoming ({server.columns}) {server.layout}; "
                         f"INSERT INTO incoming (id,title,body) {starting_query}")
            if not server.pg:
                server.query("OPTIMIZE TABLE incoming FINAL")
            if index != "none":
                server.add("incoming",index)
            for batch in range(8):
                offset=1_000_000_000
                chosen=(f"SELECT id, title, body FROM ({batch_source}) AS ordered "
                        f"WHERE sequence > {batch*1000} AND sequence <= {(batch+1)*1000} ORDER BY id")
                insert=f"""INSERT INTO incoming (id,title,body)
                    SELECT id + {offset}, title, body FROM ({chosen}) AS batch"""
                tag=f"write_{round_number}_{index}_{batch}"
                stamp(server.measure(insert,1,tag,write=True),samples,
                      round=round_number,index=index,batch=batch+1,workload="insert")
                if server.pg:
                    update=f"""UPDATE incoming SET body=body || ' checked'
                        WHERE id IN (SELECT id + {offset} FROM ({chosen}) AS batch)"""
                    stamp(server.measure(update,1,tag,write=True),samples,
                          round=round_number,index=index,batch=batch+1,workload="update")
            expected_count=server.query(f"SELECT count(*) + 8000 FROM ({starting_query}) AS starting")
            if server.query("SELECT count(*) FROM incoming") != expected_count:
                raise RuntimeError(f"Unexpected write count for {index}")
            server.query("DROP TABLE incoming" + ("" if server.pg else " SYNC"))
    return samples


def write_csv(path, rows):
    with path.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def summarize(rows, fields):
    groups={}
    for row in rows:
        groups.setdefault(tuple(row[field] for field in fields),[]).append(row)
    result=[]
    for key, items in sorted(groups.items()):
        values=sorted(float(row["ms"]) for row in items)
        io={field:statistics.median(int(row[field]) for row in items)
            for field in ("read_blocks","read_rows","read_bytes","wal_bytes","written_rows") if field in items[0]}
        result.append(dict(zip(fields,key),samples=len(values),p50_ms=statistics.median(values),
                           p95_ms=values[math.ceil(0.95*len(values))-1] if len(values)>=20 else "",**io))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine",choices=("pg","ch"),required=True)
    parser.add_argument("--profile",choices=("representative","cache"),required=True)
    parser.add_argument("--corpus",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    server=Server(args)
    try:
        version=server.ready()
        expected_version="18.6" if server.pg else "26.11.11.13"
        if not version.startswith(("PostgreSQL " if server.pg else "")+expected_version):
            raise RuntimeError(f"Unexpected version: {version}")
        rows=server.load(args.corpus, 20_000 if args.profile=="representative" else None)
        table_bytes=server.size("articles")
        print(f"{args.engine} {args.profile}: loaded {rows} rows, base table {table_bytes} bytes",flush=True)
        if args.profile=="cache" and table_bytes <= server.budget_mib*1024**2:
            raise RuntimeError("Base corpus does not exceed the container memory limit")
        reads_data, builds, matches=reads(server,args)
        args.output.mkdir(parents=True,exist_ok=True)
        write_csv(args.output/"reads.csv",reads_data)
        write_csv(args.output/"read-summary.csv",summarize(reads_data,("index","workload","cache")))
        write_csv(args.output/"builds.csv",builds)
        if args.profile=="representative":
            write_samples=writes(server)
            write_csv(args.output/"writes.csv",write_samples)
            write_csv(args.output/"write-summary.csv",summarize(write_samples,("index","workload")))
        metadata=dict(version=version,engine=args.engine,profile=args.profile,rows=rows,
                      table_bytes=table_bytes,corpus_sha256=digest(args.corpus),cpu_limit=2,
                      memory_mib=server.budget_mib,build_memory_mib=server.build_budget_mib,matches=matches,
                      image_id=run(("docker","inspect","--format","{{.Image}}",server.container)),
                      container_memory_bytes=int(run(("docker","inspect","--format","{{.HostConfig.Memory}}",server.container))))
        (args.output/"metadata.json").write_text(json.dumps(metadata,indent=2)+"\n")
    finally:
        server.close()


if __name__=="__main__":
    main()
