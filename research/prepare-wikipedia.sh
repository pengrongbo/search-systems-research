#!/usr/bin/env bash
set -euo pipefail
out=${1:?Usage: prepare-wikipedia.sh CORPUS_DIRECTORY}
mkdir -p "$out"
out=$(cd "$out" && pwd)
revision=b04c8d1ceb2f5cd4588862100d08de323dccfbaa
image=clickhouse/clickhouse-server:26.11.11.13

for shard in 00000 00001 00002; do
  file="train-$shard-of-00041.parquet"
  if [ ! -s "$out/$file" ]; then
    curl -fsSL --retry 2 "https://huggingface.co/datasets/wikimedia/wikipedia/resolve/$revision/20231101.en/$file" \
      -o "$out/$file.partial"
    mv "$out/$file.partial" "$out/$file"
  fi
done

# One physical CSV line per article. Preserve page IDs and article order.
{
  printf 'id,title,body\n'
  for shard in 00000 00001 00002; do
    docker run --rm --network none --hostname wiki-bench --add-host wiki-bench:127.0.0.1 \
      --entrypoint /usr/bin/clickhouse -v "$out:/corpus:ro" "$image" local --path /tmp/wiki-bench \
      --max_threads 1 --query "
        SELECT toUInt64(id),
               replaceRegexpAll(assumeNotNull(title), '[[:space:]]+', ' '),
               replaceRegexpAll(substringUTF8(replaceAll(assumeNotNull(text), char(0), ''), 1, 60000),
                                '[[:space:]]+', ' ')
        FROM file('/corpus/train-$shard-of-00041.parquet', Parquet)
        WHERE id IS NOT NULL AND title IS NOT NULL AND text IS NOT NULL
        FORMAT CSV"
  done
} | gzip -n -3 > "$out/wikipedia.csv.gz.partial"
gzip -t "$out/wikipedia.csv.gz.partial"
mv "$out/wikipedia.csv.gz.partial" "$out/wikipedia.csv.gz"
