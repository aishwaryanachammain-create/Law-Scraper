#!/usr/bin/env python3
"""
Resolve the leftover tiers  (stage 4)
=====================================
Takes lawfirms_clean.csv and cleans up the three non-'ready' tiers so you're
left with one lean sheet. Three passes, controlled by --do:

  needs_verify : rank the owner-email candidates, keep the single best, and
                 confirm the domain accepts mail (MX). Promotes rows that
                 pass to tier 'ready'. Optional real mailbox check via a
                 verifier API (hook left below).

  js_only      : write js_only rows to a separate file so you can re-crawl
                 just those with Playwright (rendered HTML). Nothing lost.

  low_data     : decide their fate — rows with a phone survive as
                 'phone_only' (still callable for the voice-AI phase);
                 the rest are dropped as dead weight.

Then it writes lawfirms_final.csv = everything worth keeping.

Run:
  pip install dnspython
  python resolve_tiers.py --do all
  python resolve_tiers.py --do needs_verify      # one pass at a time
"""

import csv
import re
import argparse
from collections import Counter

try:
    import dns.resolver
    HAVE_DNS = True
except ImportError:
    HAVE_DNS = False

INPUT = "lawfirms_clean.csv"
FINAL = "lawfirms_final.csv"
JS_FILE = "lawfirms_js_only.csv"          # feed this to the Playwright recrawl

# most law firms use one of these; order = how likely, best first
PATTERN_RANK = ["{f}.{l}", "{f}{l}", "{f}", "{f0}{l}", "{f0}.{l}"]

_mx_cache = {}


def has_mx(domain: str) -> bool:
    """True if the domain publishes mail servers. Cached. Needs dnspython."""
    if not domain or not HAVE_DNS:
        return False
    if domain in _mx_cache:
        return _mx_cache[domain]
    ok = False
    try:
        ok = len(dns.resolver.resolve(domain, "MX")) > 0
    except Exception:
        try:  # some domains accept mail on the A record with no MX
            ok = len(dns.resolver.resolve(domain, "A")) > 0
        except Exception:
            ok = False
    _mx_cache[domain] = ok
    return ok


def best_candidate(candidates_str: str):
    """From the pipe-joined candidates, return the highest-ranked pattern."""
    cands = [c.strip() for c in (candidates_str or "").split("|") if c.strip()]
    if not cands:
        return ""
    # candidates were generated in a known order; first is already first.last
    return cands[0]


# --- OPTIONAL: real mailbox verification -----------------------------------
# Free tiers ~100/day. Uncomment, add your key, and call verify_api() instead
# of has_mx() for true per-address confirmation.
#
# import requests
# ZEROBOUNCE_KEY = "your_key_here"
# def verify_api(email):
#     r = requests.get("https://api.zerobounce.net/v2/validate",
#                      params={"api_key": ZEROBOUNCE_KEY, "email": email}, timeout=20)
#     return r.json().get("status") == "valid"
# ---------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--do", choices=["all", "needs_verify", "js_only", "low_data"],
                    default="all")
    ap.add_argument("--input", default=INPUT)
    args = ap.parse_args()

    rows = list(csv.DictReader(open(args.input, encoding="utf-8")))
    cols = list(rows[0].keys())
    for extra in ("Owner_Email", "Owner_Email_Status"):
        if extra not in cols:
            cols.append(extra)

    do = args.do
    counts = Counter()

    # ---- pass 1: needs_verify ----
    if do in ("all", "needs_verify"):
        if not HAVE_DNS:
            print("⚠  dnspython not installed — run: pip install dnspython")
            print("   (needs_verify will mark candidates 'unverified' without MX)")
        for r in rows:
            r.setdefault("Owner_Email", "")
            r.setdefault("Owner_Email_Status", "")
            if r.get("Tier") != "needs_verify":
                continue
            pick = best_candidate(r.get("Owner_Email_Candidates", ""))
            if not pick:
                r["Owner_Email_Status"] = "no_candidate"
                continue
            dom = pick.split("@")[-1]
            if has_mx(dom):
                r["Owner_Email"] = pick
                r["Owner_Email_Status"] = "mx_ok"     # domain accepts mail
                r["Tier"] = "ready"                    # promote — now contactable
                counts["promoted"] += 1
            else:
                r["Owner_Email_Status"] = "no_mx"
                r["Tier"] = "low_data"                 # domain can't receive mail
                counts["demoted"] += 1
        print(f"needs_verify: promoted {counts['promoted']} to ready, "
              f"demoted {counts['demoted']} (no mail server)")

    # ---- pass 2: js_only ----
    if do in ("all", "js_only"):
        js_rows = [r for r in rows if r.get("Tier") == "js_only"]
        if js_rows:
            with open(JS_FILE, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                w.writerows(js_rows)
            print(f"js_only: wrote {len(js_rows)} rows to {JS_FILE} "
                  f"for the Playwright recrawl")

    # ---- pass 3: low_data ----
    if do in ("all", "low_data"):
        kept = dropped = 0
        for r in rows:
            if r.get("Tier") != "low_data":
                continue
            if (r.get("Phone", "") or "").strip():
                r["Tier"] = "phone_only"    # no email but callable -> voice-AI phase
                kept += 1
            else:
                r["Tier"] = "drop"
                dropped += 1
        print(f"low_data: kept {kept} as phone_only, marked {dropped} to drop")

    # ---- write final sheet: everything except js_only and drop ----
    if do == "all":
        keep = [r for r in rows if r.get("Tier") not in ("js_only", "drop")]
        with open(FINAL, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)
        tiers = Counter(r["Tier"] for r in keep)
        print(f"\n✅ {FINAL}: {len(keep)} firms kept")
        for t in ("ready", "phone_only"):
            print(f"   {t:12} {tiers.get(t,0)}")
        print(f"   ({JS_FILE} held separately for recrawl; 'drop' rows excluded)")


if __name__ == "__main__":
    main()