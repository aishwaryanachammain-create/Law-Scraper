#!/usr/bin/env python3
"""
Law-firm website enrichment
===========================
Stage 2 of the pipeline. Takes the Overpass discovery CSV (which has each
firm's Website) and visits that site to pull the data Overpass can't:

  - firm emails, split into generic (info@/admin@/contact@) and named
  - social links (LinkedIn, Instagram, Facebook, X/Twitter, YouTube)
  - owner / founder name (best-effort, from "Founding/Managing Partner" text)
  - attorney / team headcount  -> your 5-50 employee filter (a proxy)

It fetches the homepage, then auto-discovers and follows the site's own
contact / about / team / attorneys pages (no path guessing).

HONEST LIMITS:
  * It extracts emails the firm PUBLISHES. Owner + decision-maker emails
    that aren't on the site are NOT invented here — you get the person's
    NAME, then guess first.last@domain and verify separately (stage 3).
  * Owner name and team count are heuristics: good for triage/filtering,
    not gospel. Eyeball the high-value rows.
  * JS-only sites (Wix/Squarespace/React) may return little to 'requests';
    those show up with blank fields -> re-run just those with Playwright.

Run:
  pip install requests beautifulsoup4
  python enrich_lawfirms.py                      # full file
  python enrich_lawfirms.py --limit 50           # test on first 50 sites
"""

import csv
import os
import re
import sys
import time
import random
import argparse
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

INPUT = "lawfirms_overpass.csv"
OUTPUT = "lawfirms_enriched.csv"
WORKERS = 8                 # parallel sites; keep modest to stay polite
TIMEOUT = 12                # per-request seconds
MAX_SUBPAGES = 4            # contact/about/team pages to follow per site
TEAM_MIN, TEAM_MAX = 5, 50  # your employee-size gate

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; lead-research/1.0)"}

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
# junk that matches the email pattern but isn't a real inbox
EMAIL_JUNK = re.compile(r"(\.png|\.jpg|\.jpeg|\.gif|\.svg|\.webp|@2x|@3x|"
                        r"sentry|wixpress|example\.|godaddy|yourdomain|"
                        r"domain\.com|email\.com|sentry\.io)", re.I)
GENERIC_LOCALPARTS = {"info", "admin", "contact", "office", "hello", "mail",
                      "enquiries", "enquiry", "inquiries", "reception", "law",
                      "firm", "general", "support", "help", "team", "legal"}

OWNER_KEYWORDS = re.compile(
    r"(founding partner|founder|managing partner|managing attorney|"
    r"principal attorney|principal|owner|senior partner)", re.I)
# a person name: 2-3 capitalized words, allows middle initial
NAME_RE = re.compile(r"([A-Z][a-z]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z]+){1,2})")

SOCIAL_HOSTS = {
    "LinkedIn": "linkedin.com",
    "Instagram": "instagram.com",
    "Facebook": "facebook.com",
    "Twitter": "twitter.com",
    "YouTube": "youtube.com",
}
SOCIAL_SKIP = re.compile(r"(sharer|/share|intent/|/tweet|plugins/|/dialog/)", re.I)

SUBPAGE_HINT = re.compile(
    r"(contact|about|our[-\s]?team|team|attorney|attorneys|lawyer|lawyers|"
    r"our[-\s]?people|people|staff|our[-\s]?firm|meet)", re.I)
PROFILE_HINT = re.compile(
    r"/(attorney|attorneys|lawyer|lawyers|team|our[-\s]?team|people|profile|"
    r"bio|attorney-profile)/[a-z0-9\-]{3,}", re.I)


def fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        ctype = r.headers.get("content-type", "")
        if r.status_code == 200 and "html" in ctype.lower():
            return r.text
    except requests.RequestException:
        pass
    return None


def clean_emails(html):
    found = set()
    for m in EMAIL_RE.findall(html or ""):
        e = m.strip().strip(".").lower()
        if EMAIL_JUNK.search(e):
            continue
        found.add(e)
    generic, named = [], []
    for e in sorted(found):
        local = e.split("@", 1)[0]
        base = re.split(r"[.\-_+]", local)[0]
        (generic if base in GENERIC_LOCALPARTS else named).append(e)
    return generic, named


def extract_socials(soup):
    out = {k: "" for k in SOCIAL_HOSTS}
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if SOCIAL_SKIP.search(href):
            continue
        for label, host in SOCIAL_HOSTS.items():
            if host in href and not out[label]:
                out[label] = href.split("?")[0]
    return out


def extract_owner(text):
    for m in OWNER_KEYWORDS.finditer(text):
        # prefer a name right AFTER the role phrase, then just before it
        after = text[m.end(): m.end() + 70]
        before = text[max(0, m.start() - 70): m.start()]
        for chunk in (after, before):
            for nm in NAME_RE.finditer(chunk):
                cand = nm.group(1).strip()
                if not OWNER_KEYWORDS.search(cand) and len(cand.split()) >= 2:
                    return cand
    return ""


def team_count(soup):
    profiles = set()
    for a in soup.find_all("a", href=True):
        if PROFILE_HINT.search(a["href"]):
            profiles.add(a["href"].split("?")[0].rstrip("/"))
    return len(profiles)


def discover_subpages(soup, base):
    links, host = [], urlparse(base).netloc
    for a in soup.find_all("a", href=True):
        full = urljoin(base, a["href"])
        if urlparse(full).netloc != host:
            continue
        text = (a.get_text() or "") + " " + a["href"]
        if SUBPAGE_HINT.search(text) and full not in links:
            links.append(full)
    return links[:MAX_SUBPAGES]


def enrich_site(website):
    """Crawl one firm's site; return the enrichment dict."""
    result = {"Emails_Generic": "", "Emails_Named": "", "LinkedIn": "",
              "Instagram": "", "Facebook": "", "Twitter": "", "YouTube": "",
              "Owner_Guess": "", "Team_Count": "", "Size_5_50": "",
              "Pages_Checked": 0, "Status": ""}

    home = fetch(website)
    if not home:
        result["Status"] = "unreachable / JS-only"
        return result

    soup = BeautifulSoup(home, "html.parser")
    pages_html = [home]
    for sub in discover_subpages(soup, website):
        h = fetch(sub)
        if h:
            pages_html.append(h)
        time.sleep(random.uniform(0.3, 0.8))

    combined = "\n".join(pages_html)
    combo_soup = BeautifulSoup(combined, "html.parser")

    generic, named = clean_emails(combined)
    socials = extract_socials(combo_soup)
    owner = extract_owner(combo_soup.get_text(" ", strip=True))
    count = team_count(combo_soup)

    result.update({
        "Emails_Generic": " | ".join(generic[:5]),
        "Emails_Named": " | ".join(named[:10]),
        "LinkedIn": socials["LinkedIn"], "Instagram": socials["Instagram"],
        "Facebook": socials["Facebook"], "Twitter": socials["Twitter"],
        "YouTube": socials["YouTube"],
        "Owner_Guess": owner,
        "Team_Count": count if count else "",
        "Size_5_50": ("yes" if TEAM_MIN <= count <= TEAM_MAX else
                      ("no" if count else "unknown")),
        "Pages_Checked": len(pages_html),
        "Status": "ok",
    })
    return result


EXTRA_COLS = ["Emails_Generic", "Emails_Named", "LinkedIn", "Instagram",
              "Facebook", "Twitter", "YouTube", "Owner_Guess", "Team_Count",
              "Size_5_50", "Pages_Checked", "Status"]


def load_done(path):
    """Websites already in the output file -> so a resumed run skips them."""
    done = set()
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    w = (row.get("Website") or "").strip()
                    if w:
                        done.add(w)
        except Exception:
            pass  # tolerate a partial last line from a hard crash
    return done


def summarize(path):
    total = email = owners = band = 0
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            total += 1
            if r.get("Emails_Generic") or r.get("Emails_Named"):
                email += 1
            if r.get("Owner_Guess"):
                owners += 1
            if r.get("Size_5_50") == "yes":
                band += 1
    print(f"\n[done] {path} now holds {total} enriched firms")
    print(f"   {email} have at least one email")
    print(f"   {owners} have an owner-name guess")
    print(f"   {band} in the 5-50 team-size band (rest 'unknown' need a look)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="only first N sites (testing)")
    ap.add_argument("--input", default=INPUT)
    ap.add_argument("--output", default=OUTPUT,
                    help="tip: use one file per region, e.g. enriched_US-CA.csv")
    ap.add_argument("--region", default="",
                    help="only crawl rows whose Region contains this "
                         "(comma-separated for several, e.g. 'US-CA,US-NY')")
    ap.add_argument("--workers", type=int, default=WORKERS,
                    help="parallel sites; 12-16 is fine across different domains")
    ap.add_argument("--fresh", action="store_true",
                    help="ignore/overwrite any existing output and start over")
    args = ap.parse_args()

    rows = list(csv.DictReader(open(args.input, encoding="utf-8")))
    cols = list(rows[0].keys()) + [c for c in EXTRA_COLS if c not in rows[0].keys()]

    targets = [r for r in rows if r.get("Website", "").strip()]
    if args.region:
        wanted = [w.strip().lower() for w in args.region.split(",") if w.strip()]
        targets = [r for r in targets
                   if any(w in (r.get("Region", "") or "").lower() for w in wanted)]
        print(f"region filter {wanted}: {len(targets)} firms match")

    # crash-safe resume: drop what's already been written
    if args.fresh and os.path.exists(args.output):
        os.remove(args.output)
    done = load_done(args.output)
    if done:
        before = len(targets)
        targets = [r for r in targets if r["Website"].strip() not in done]
        print(f"resuming: {len(done)} already done, {before - len(targets)} skipped")
    if args.limit:
        targets = targets[:args.limit]

    print(f"{len(targets)} sites to crawl now"
          f"{' (limited)' if args.limit else ''}, {args.workers} workers.")
    if not targets:
        print("nothing left to do.")
        if os.path.exists(args.output):
            summarize(args.output)
        return

    # open once, append if the file already exists (resume), write header if new
    file_exists = os.path.exists(args.output)
    lock = threading.Lock()
    done_ct = 0
    with open(args.output, "a" if file_exists else "w",
              newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
            f.flush()

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(enrich_site, r["Website"].strip()): r for r in targets}
            for fut in as_completed(futs):
                base = futs[fut]
                try:
                    data = fut.result()
                except Exception as e:
                    data = {"Status": f"error: {e}"}
                with lock:                       # one writer at a time
                    writer.writerow({**base, **data})
                    f.flush()                    # <- persisted immediately; crash-safe
                    done_ct += 1
                    if done_ct % 25 == 0 or done_ct == len(targets):
                        print(f"  {done_ct}/{len(targets)} crawled")

    summarize(args.output)


if __name__ == "__main__":
    main()