"""
Summarise the page-load measurements the site records when it is opened with `?perf=1`.

Open the site with `?perf=1` a few times — on the device that feels slow, over the same
network it really uses — then run this by hand:

    python tools/perf_report.py

It reads `perf.jsonl` (the archive directory, next to the database) and prints where the time
of each page view went. Per kind of request it shows the median queue time, network+server
time, download time and the bytes:
  - `rx` large and `server` small  -> the bytes are the cost (there are no thumbnails: the
    originals are served as they are, so a smaller copy would be the win);
  - `ttfb` large with tiny `server` -> the network between the browser and the PC is the cost;
  - `server` close to `ttfb`        -> the server itself is the cost.
"""
from __future__ import annotations

import json
import os
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_NAME = "perf.jsonl"


def log_path() -> Path:
    """The file the server writes: PINSAVER_DATA_DIR wins, else the archive directory `data/`."""
    base = os.getenv("PINSAVER_DATA_DIR")
    return Path(base) / LOG_NAME if base else ROOT / "data" / LOG_NAME


def median(values: list[float]) -> float:
    """Median of the numbers, or 0 when there are none."""
    return round(statistics.median(values), 1) if values else 0


def main() -> None:
    path = log_path()
    if not path.exists():
        raise SystemExit(f"{path} does not exist yet: open the site with ?perf=1 first")

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    images: list[dict] = []

    for record in records:
        page = record["page"]
        nav = page.get("nav") or {}
        print(f"\n{record['at']}  {page['view']} @{page['dpr']}x  {page['pins']} pins")
        print(f"  page   ttfb {nav.get('ttfb', 0)}  dom {nav.get('dom', 0)}  "
              f"load {nav.get('load', 0)} ms  {nav.get('bytes', 0)} B")

        for kind in ("api", "img", "static"):
            items = [item for item in page["resources"] if item["kind"] == kind]
            if not items:
                continue
            if kind == "img":
                images += items
            print(f"  {kind:<6} n {len(items):<3} "
                  f"wait {median([i['wait'] for i in items]):>7}  "
                  f"ttfb {median([i['ttfb'] for i in items]):>7}  "
                  f"rx {median([i['rx'] for i in items]):>7}  "
                  f"server {median([s for i in items for s in i['srv']]):>7} ms  "
                  f"{sum(i['bytes'] for i in items) / 1024:.0f} KB")

    if images:
        download = median([i["rx"] for i in images])
        server = median([s for i in images for s in i["srv"]])
        network = median([i["ttfb"] for i in images])
        verdict = "bytes" if download >= network else "server" if server * 2 >= network else "network"
        print(f"\nall images: download {download} ms, server {server} ms, "
              f"network+server {network} ms -> {verdict} is the cost")

    similar = [item for record in records for item in record["page"].get("similar", [])]
    if similar:
        print("\nsimilar pins, the ranking by phase (median ms):")
        phases: dict[str, list[float]] = {}
        for item in similar:
            for part in item["timing"].split(","):
                name, _, value = part.strip().partition(";dur=")
                try:
                    phases.setdefault(name, []).append(float(value))
                except ValueError:
                    continue
        for name, values in phases.items():
            print(f"  {name:<8} {median(values):>8}")
        print("  (`pin`/`faces`/`rows`/`score` are the ranking's steps, `lookup` the pin)")


if __name__ == "__main__":
    main()
