#!/usr/bin/env python3
"""Bootstrap paired round medians for ClickHouse title Bloom versus trigram text."""

import argparse
import csv
import random
import statistics
from collections import defaultdict
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    groups = defaultdict(list)
    with args.samples.open(newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["workload"], row["parameter"], int(row["round"]), row["index"]
            groups[key].append(int(row["elapsed_us"]) / 1000)
    workloads = sorted({(workload, parameter) for workload, parameter, _, _ in groups})
    results = []
    for workload, parameter in workloads:
        rounds = sorted({r for w, p, r, _ in groups if (w, p) == (workload, parameter)})
        if len(rounds) < 10:
            raise ValueError("Use at least 10 rounds for this descriptive bootstrap")
        ratios = []
        for round_number in rounds:
            bloom = statistics.median(groups[workload, parameter, round_number, "title_ngram"])
            text = statistics.median(groups[workload, parameter, round_number, "title_full_text_ngram"])
            ratios.append(text / bloom)
        rng = random.Random(2611)
        boot = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(10000))
        results.append(dict(workload=workload, parameter=parameter, paired_rounds=len(rounds),
                            median_text_over_bloom=statistics.median(ratios),
                            bootstrap_p025=boot[249], bootstrap_p975=boot[9749]))
    with args.output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(results[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)


if __name__ == "__main__":
    main()
