#!/usr/bin/env python3
"""
Overpass law-firm discovery
===========================
Queries OpenStreetMap's Overpass API for law offices (office=lawyer)
across configured regions and writes one deduplicated CSV.

Why this instead of scraping a directory:
  - No API key, no login, no captcha, no IP blocking.
  - Overpass is *built* to be queried by machines.
  - Region filtering happens in the query, so you never scrape-then-filter.

What you get per firm: name, phone, email, website, address, coordinates,
OSM link. What you DON'T get: individual lawyers, owner names, headcount
(the 5-50 filter). Those come from the firm's own Website in the next
enrichment stage — this script's job is discovery.

Run:  pip install requests  &&  python overpass_lawfirms.py
Reuse in a pipeline: import fetch_region() and call it per region.
"""

import csv
import time
import random
import requests

# --- Config -----------------------------------------------------------------

# Overpass mirrors, tried in order if one is busy or rate-limited.
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

# Regions to pull. Use ISO 3166 codes (unambiguous, unlike place names):
#   ("ISO3166-1", "GB",    "label")  -> a whole country
#   ("ISO3166-2", "US-NY", "label")  -> a state / province / subdivision
# Add or remove freely. Start small to test, then expand.
REGIONS = (
    [("ISO3166-2", f"US-{s}", f"US-{s}") for s in
      "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
      "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV "
      "WI WY".split()]
    + [("ISO3166-2", f"CA-{p}", f"CA-{p}") for p in
      "AB BC MB NB NL NS NT NU ON PE QC SK YT".split()]
    + [("ISO3166-1", c, c) for c in
      "GB IE FR DE NL BE LU ES PT IT AT CH SE NO DK FI PL".split()]
)

# --- Bigger ready-made sets: paste any of these into REGIONS to go wide -----
#
# All US states (ISO3166-2):
#   [("ISO3166-2", f"US-{s}", f"US-{s}") for s in
#     "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
#     "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV "
#     "WI WY".split()]
#
# Canadian provinces:
#   [("ISO3166-2", f"CA-{p}", f"CA-{p}") for p in
#     "AB BC MB NB NL NS NT NU ON PE QC SK YT".split()]
#
# Western Europe (whole countries):
#   [("ISO3166-1", c, c) for c in
#     "GB IE FR DE NL BE LU ES PT IT AT CH SE NO DK FI PL".split()]

OUTPUT = "lawfirms_overpass.csv"
PAUSE_BETWEEN_REGIONS = (5, 12)  # random polite delay, seconds
TIMEOUT = 180                    # Overpass server-side timeout, seconds
MAX_RETRIES = 3

FIELDS = ["Firm", "Phone", "Email", "Website", "Address", "Lat", "Lon", "Region", "OSM"]

# --- Query ------------------------------------------------------------------

def build_query(tag_key: str, value: str) -> str:
    """Overpass QL: every office=lawyer inside the given ISO area."""
    return f"""[out:json][timeout:{TIMEOUT}];
area["{tag_key}"="{value}"]->.a;
(
  node["office"="lawyer"](area.a);
  way["office"="lawyer"](area.a);
  relation["office"="lawyer"](area.a);
);
out center tags;"""


def run_query(query: str):
    """POST the query, falling back across mirrors and retrying on 429/504."""
    for endpoint in ENDPOINTS:
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = requests.post(endpoint, data={"data": query}, timeout=TIMEOUT + 30)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (429, 504):
                    wait = attempt * 15
                    print(f"    {endpoint} busy ({r.status_code}); waiting {wait}s")
                    time.sleep(wait)
                    continue
                print(f"    {endpoint} -> HTTP {r.status_code}; trying next mirror")
                break
            except requests.RequestException as e:
                print(f"    {endpoint} error: {e}")
                time.sleep(5)
    return None


def extract(elements: list, region_label: str) -> list:
    """Map raw OSM elements to clean row dicts."""
    rows = []
    for el in elements:
        tags = el.get("tags", {})
        if not tags:
            continue
        lat = el.get("lat") or el.get("center", {}).get("lat")
        lon = el.get("lon") or el.get("center", {}).get("lon")
        street = " ".join(filter(None, [tags.get("addr:housenumber"),
                                         tags.get("addr:street")])).strip()
        address = ", ".join(filter(None, [
            street,
            tags.get("addr:city"),
            tags.get("addr:state"),
            tags.get("addr:postcode"),
            tags.get("addr:country"),
        ]))
        rows.append({
            "Firm": tags.get("name", ""),
            "Phone": tags.get("phone") or tags.get("contact:phone", ""),
            "Email": tags.get("email") or tags.get("contact:email", ""),
            "Website": tags.get("website") or tags.get("contact:website", ""),
            "Address": address,
            "Lat": lat,
            "Lon": lon,
            "Region": region_label,
            "OSM": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
        })
    return rows


def fetch_region(tag_key: str, value: str, label: str) -> list:
    """Discovery for a single region. Importable for your n8n/pipeline step."""
    data = run_query(build_query(tag_key, value))
    if not data:
        return []
    return extract(data.get("elements", []), label)


# --- Runner -----------------------------------------------------------------

def main():
    all_rows, seen = [], set()
    for tag_key, value, label in REGIONS:
        print(f"Querying {label} ({value})…")
        rows = fetch_region(tag_key, value, label)
        if not rows:
            print(f"    [x] nothing returned for {label} (no coverage, or mirror busy)")
        new = 0
        for row in rows:
            if row["OSM"] in seen:
                continue
            seen.add(row["OSM"])
            all_rows.append(row)
            new += 1
        print(f"    [ok] {label}: +{new} firms (total {len(all_rows)})")
        time.sleep(random.uniform(*PAUSE_BETWEEN_REGIONS))

    if not all_rows:
        print("\nNo data collected.")
        return

    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(all_rows)
    with_web = sum(1 for r in all_rows if r["Website"])
    with_email = sum(1 for r in all_rows if r["Email"])
    print(f"\n[done] Wrote {len(all_rows)} firms to {OUTPUT}")
    print(f"   {with_web} have a website, {with_email} have an email tagged.")


if __name__ == "__main__":
    main()