#!/usr/bin/env python3
"""Compare Bloom sizes and native phrase projections on the pinned Wikipedia corpus."""
import argparse
import json
import random
import time
from pathlib import Path

from wiki_bench import CH_LAYOUT, INDEXES, Server, digest, stamp, summarize, write_csv, writes

BASE = "lowerUTF8(body)"
PHRASE = f"hasPhrase({BASE}, 'united states')"
WORKLOADS = {
    "rare_token": ("id", f"hasToken({BASE}, 'amethyst')"),
    "common_token": ("id", f"hasToken({BASE}, 'united')"),
    "missing_token": ("id", f"hasToken({BASE}, 'zzzxqvvjbenchmissing')"),
    "phrase_id": ("id", PHRASE),
    "phrase_id_body": ("id, body", PHRASE),
}
BLOOM = {
    f"bloom_{size}k": f"{BASE} TYPE tokenbf_v1({size * 1024}, 3, 0)"
    for size in (8, 32, 128)
}


def fingerprint(server, projection, predicate):
    return server.query(
        f"SELECT count(), sumWithOverflow(cityHash64({projection})), "
        f"groupBitXor(cityHash64({projection})) FROM articles WHERE {predicate}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.engine, args.profile = "ch", "controls"
    existing = INDEXES["ch"]
    INDEXES["ch"] = {"none": "", **BLOOM, "text": existing["text"], "positions": existing["positions"]}
    server = Server(args)
    server.layout = CH_LAYOUT.replace("ORDER BY id", "PARTITION BY intDiv(id, 100000) ORDER BY id")
    server.layout += ", max_bytes_to_merge_at_max_space_in_pool = 134217728"
    try:
        version = server.ready()
        if version != "26.11.11.13":
            raise RuntimeError(f"Unexpected version: {version}")
        rows = server.load(args.corpus, None)
        print(f"Loaded {rows:,} articles", flush=True)
        expected = {
            name: fingerprint(server, projection, predicate)
            for name, (projection, predicate) in WORKLOADS.items()
        }
        counts = {name: int(value.split("\t")[0]) for name, value in expected.items()}
        if not 0 < counts["rare_token"] < counts["common_token"] or counts["missing_token"]:
            raise RuntimeError(f"Unexpected term frequencies: {counts}")
        samples, builds, plans = [], [], {}
        indexes = list(INDEXES["ch"])
        random.Random(119).shuffle(indexes)
        args.output.mkdir(parents=True, exist_ok=True)
        for index in indexes:
            print(index, flush=True)
            if index != "none":
                started = time.perf_counter()
                server.add("articles", index)
                elapsed = (time.perf_counter() - started) * 1000
                builds.append(dict(index=index, build_wall_ms=elapsed, index_bytes=server.index_bytes("articles")))
            cases = list(WORKLOADS.items())
            random.Random(620).shuffle(cases)
            plans[index] = {}
            for name, (projection, predicate) in cases:
                if fingerprint(server, projection, predicate) != expected[name]:
                    raise RuntimeError(f"Result changed for {index}/{name}")
                sql = f"SELECT {projection} FROM articles WHERE {predicate}"
                plans[index][name] = server.query(f"EXPLAIN indexes = 1 {sql}")
                stamp(server.measure(sql, 8, f"control_{index}_{name}", warmups=2),
                      samples, index=index, workload=name)
            if index != "none":
                server.drop("articles")
        write_csv(args.output / "reads.csv", samples)
        write_csv(args.output / "read-summary.csv", summarize(samples, ("index", "workload")))
        write_csv(args.output / "builds.csv", builds)
        (args.output / "plans.json").write_text(json.dumps(plans, indent=2) + "\n")
        write_samples = writes(server, starting_rows=20_000)
        write_csv(args.output / "writes.csv", write_samples)
        write_csv(args.output / "write-summary.csv", summarize(write_samples, ("index", "workload")))
        metadata = dict(version=version, rows=rows, match_counts=counts, fingerprints=expected,
                        corpus_sha256=digest(args.corpus), memory_mib=server.budget_mib, max_threads=2,
                        container_cpus=2, index_definitions=INDEXES["ch"], index_order=indexes,
                        workloads=WORKLOADS, table_layout=server.layout, write_starting_rows=20_000)
        (args.output / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    finally:
        server.close()


if __name__ == "__main__":
    main()
