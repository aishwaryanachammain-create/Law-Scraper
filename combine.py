#!/usr/bin/env python3
"""
Combine per-region enrichment files
===================================
Stitches every enriched_*.csv (one per region) into a single
lawfirms_enriched.csv, deduplicated, ready for clean_and_tier.py.

Run in the folder holding your enriched_*.csv files:
    python combine.py

It skips lawfirms_enriched.csv itself (the output) so re-running is safe.
"""

import csv
import glob
import os
from urllib.parse import urlparse

OUTPUT = "lawfirms_enriched.csv"


def norm_domain(url):
    try:
        net = urlparse(url if "//" in url else "http://" + url).netloc
        return net.lower().replace("www.", "").strip()
    except Exception:
        return ""


def main():
    files = sorted(f for f in glob.glob("enriched_*.csv")
                   if os.path.basename(f) != OUTPUT)
    if not files:
        print("No enriched_*.csv files found in this folder.")
        return

    all_rows, cols = [], None
    for path in files:
        with open(path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if cols is None and reader.fieldnames:
                cols = reader.fieldnames
            n = 0
            for row in reader:
                all_rows.append(row)
                n += 1
        print(f"  {path}: {n} rows")

    # dedupe: prefer a real domain key; fall back to Firm+Address for no-website rows
    seen, deduped, dropped = set(), [], 0
    for r in all_rows:
        dom = norm_domain(r.get("Website", ""))
        key = dom or f"{r.get('Firm','')}|{r.get('Address','')}".lower()
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        deduped.append(r)

    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(deduped)

    print(f"\n[done] Merged {len(files)} files -> {len(all_rows)} rows, "
          f"{dropped} duplicates removed, {len(deduped)} written to {OUTPUT}")


if __name__ == "__main__":
    main()