#!/usr/bin/env python3
"""
Cleanup + tiering  (stage 3)
============================
Turns the noisy enriched CSV into ONE ranked sheet n8n can route on.

Does five things:
  1. Domain-validate emails  -> keep only addresses on the firm's own domain;
     park third-party ones (web designers, findlaw, gmail placeholders).
  2. Deduplicate by domain, keeping the richest row.
  3. Score owner confidence  -> 'high' when the guessed surname shows up in
     the firm name or an on-domain email; else 'low'.
  4. Generate owner-email CANDIDATES from name + domain (first.last@, flast@,
     first@ ...). These are UNVERIFIED guesses — verify in stage 3b.
  5. Add two routing columns n8n reads:
       Tier      = ready | needs_verify | js_only | low_data
       Size_Gate = pass | review | fail   (unknown -> review, never dropped)

Run:  python clean_and_tier.py
In : lawfirms_enriched.csv     Out: lawfirms_clean.csv
"""

import csv
import re
from urllib.parse import urlparse

INPUT = "lawfirms_enriched.csv"
OUTPUT = "lawfirms_clean.csv"

# multi-part TLDs so co.uk / com.au etc. resolve to the right registrable domain
MULTI_TLD = {"co.uk", "org.uk", "gov.uk", "ac.uk", "com.au", "net.au",
             "co.in", "co.nz", "co.za", "com.br", "co.jp"}
NAME_PARTICLES = {"de", "la", "le", "van", "von", "der", "den", "el", "al",
                  "mc", "mac", "st", "jr", "sr", "esq", "mr", "ms", "mrs", "dr"}


def registrable(host: str) -> str:
    host = (host or "").lower().strip().replace("www.", "")
    parts = host.split(".")
    if len(parts) < 2:
        return host
    if ".".join(parts[-2:]) in MULTI_TLD and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def domain_of_url(url: str) -> str:
    try:
        netloc = urlparse(url if "//" in url else "http://" + url).netloc
        return registrable(netloc)
    except Exception:
        return ""


def split_emails(raw: str):
    return [e.strip().lower() for e in (raw or "").split("|") if e.strip()]


def clean_name(name: str):
    """Return (first, last) lowercased, particles stripped, or (None, None)."""
    toks = re.findall(r"[A-Za-z]+", name or "")
    toks = [t for t in toks if t.lower() not in NAME_PARTICLES and len(t) > 1]
    if len(toks) < 2:
        return None, None
    return toks[0].lower(), toks[-1].lower()


def owner_patterns(name: str, domain: str):
    first, last = clean_name(name)
    if not first or not domain:
        return []
    f, l = first, last
    locals_ = [f"{f}.{l}", f"{f}{l}", f"{f[0]}{l}", f"{f}", f"{f[0]}.{l}", f"{l}{f[0]}"]
    seen, out = set(), []
    for lp in locals_:
        if lp not in seen:
            seen.add(lp)
            out.append(f"{lp}@{domain}")
    return out


def richness(row):
    return sum(1 for v in row.values() if str(v).strip())


def main():
    rows = list(csv.DictReader(open(INPUT, encoding="utf-8")))

    # --- dedupe by domain, keep richest ---
    best = {}
    no_domain = []
    for r in rows:
        dom = domain_of_url(r.get("Website", ""))
        if not dom:
            no_domain.append(r)
            continue
        if dom not in best or richness(r) > richness(best[dom]):
            best[dom] = r
    deduped = list(best.values()) + no_domain

    out_rows = []
    for r in deduped:
        dom = domain_of_url(r.get("Website", ""))

        generic = split_emails(r.get("Emails_Generic", ""))
        named = split_emails(r.get("Emails_Named", ""))
        # keep only on-domain emails; park the rest
        on_named = [e for e in named if dom and e.split("@")[-1] == dom]
        off = [e for e in (generic + named)
               if dom and e.split("@")[-1] != dom]
        on_generic = [e for e in generic if dom and e.split("@")[-1] == dom]
        firm_emails = on_generic + on_named

        owner = (r.get("Owner_Guess", "") or "").strip()
        firm_lc = (r.get("Firm", "") or "").lower()
        _, owner_last = clean_name(owner)
        owner_conf = ""
        if owner:
            in_firm = owner_last and owner_last in firm_lc
            in_email = any(owner_last and owner_last in e.split("@")[0] for e in on_named) \
                or (owner.split()[0].lower() if owner.split() else "") in \
                   " ".join(e.split("@")[0] for e in on_named)
            owner_conf = "high" if (in_firm or in_email) else "low"

        candidates = owner_patterns(owner, dom) if (owner and dom) else []

        status = (r.get("Status", "") or "").lower()
        if firm_emails:
            tier = "ready"
        elif owner and dom:
            tier = "needs_verify"
        elif "js-only" in status or "unreachable" in status:
            tier = "js_only"
        else:
            tier = "low_data"

        size = (r.get("Size_5_50", "") or "").strip().lower()
        size_gate = {"yes": "pass", "no": "fail"}.get(size, "review")

        out_rows.append({
            "Firm": r.get("Firm", ""),
            "Website": r.get("Website", ""),
            "Domain": dom,
            "Phone": r.get("Phone", ""),
            "Firm_Emails": " | ".join(firm_emails),
            "Owner_Guess": owner,
            "Owner_Confidence": owner_conf,
            "Owner_Email_Candidates": " | ".join(candidates),
            "LinkedIn": r.get("LinkedIn", ""),
            "Instagram": r.get("Instagram", ""),
            "Facebook": r.get("Facebook", ""),
            "Twitter": r.get("Twitter", ""),
            "Address": r.get("Address", ""),
            "Region": r.get("Region", ""),
            "Team_Count": r.get("Team_Count", ""),
            "Size_5_50": r.get("Size_5_50", ""),
            "Size_Gate": size_gate,
            "Tier": tier,
            "OffDomain_Emails": " | ".join(sorted(set(off))),
            "Status": r.get("Status", ""),
        })

    cols = list(out_rows[0].keys())
    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(out_rows)

    # --- report ---
    from collections import Counter
    tiers = Counter(r["Tier"] for r in out_rows)
    gates = Counter(r["Size_Gate"] for r in out_rows)
    hi = sum(1 for r in out_rows if r["Owner_Confidence"] == "high")
    print(f"in: {len(rows)} rows -> deduped to {len(out_rows)}")
    print("\nTIER (how n8n routes):")
    for t in ("ready", "needs_verify", "js_only", "low_data"):
        print(f"  {t:13} {tiers.get(t,0)}")
    print("\nSIZE_GATE:")
    for g in ("pass", "review", "fail"):
        print(f"  {g:8} {gates.get(g,0)}")
    print(f"\nhigh-confidence owner names: {hi}")
    print(f"\n[done] wrote {OUTPUT}")


if __name__ == "__main__":
    main()