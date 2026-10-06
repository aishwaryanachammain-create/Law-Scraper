#!/usr/bin/env python3
"""
JS-site recrawl via headless Chromium  (stage 2b)
==================================================
enrich.py uses plain `requests`, which never executes JavaScript -- so
Wix/Squarespace/React-built firm sites came back empty and got parked in
lawfirms_js_only.csv with Status "unreachable / JS-only". This script
re-crawls exactly those sites with a real (headless) browser, so JS-only
content actually renders before extraction.

Reuses enrich.py's extraction logic verbatim (email/social/owner/team-count
parsing) -- only the fetch mechanism changes. Same crash-safe resume shape
as the rest of the pipeline: writes incrementally, skips Websites already
in the output file on a re-run.

Run:
  pip install playwright
  python -m playwright install chromium
  python enrich_playwright.py --limit 50            # test batch
  python enrich_playwright.py                        # full run, crash-safe resume
"""

import csv
import os
import sys
import time
import random
import asyncio
import argparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from enrich import (
    clean_emails, extract_socials, extract_owner, team_count,
    discover_subpages, TEAM_MIN, TEAM_MAX, EXTRA_COLS,
)

INPUT = "lawfirms_js_only.csv"
OUTPUT = "lawfirms_enriched_playwright.csv"
WORKERS = 16                  # concurrent browser pages -- I/O-bound (waiting on network), not CPU-bound
NAV_TIMEOUT = 9000             # ms -- a hanging/dead site shouldn't tie up a worker for 20s x 5 pages
SETTLE_MS = 700                # extra wait after domcontentloaded for SPA content to paint

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


async def fetch(context, url):
    page = await context.new_page()
    try:
        try:
            await page.goto(url, timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
        except Exception as e:
            # some small-firm sites run outdated TLS that Chromium refuses to
            # negotiate over https -- a plain http:// retry recovers a few of
            # these. Only worth the extra timeout for TLS-shaped failures --
            # a dead/unresolvable domain will fail http:// too, so don't make
            # it wait out a second full timeout for nothing.
            if url.startswith("https://") and "SSL" in str(e).upper():
                await page.goto("http://" + url[len("https://"):],
                                 timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
            else:
                raise
        await page.wait_for_timeout(SETTLE_MS)
        html = await page.content()
        return html
    except Exception:
        return None
    finally:
        await page.close()


def normalize_url(url):
    url = (url or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return url


async def enrich_site(browser, website):
    website = normalize_url(website)
    result = {"Emails_Generic": "", "Emails_Named": "", "LinkedIn": "",
              "Instagram": "", "Facebook": "", "Twitter": "", "YouTube": "",
              "Owner_Guess": "", "Team_Count": "", "Size_5_50": "",
              "Pages_Checked": 0, "Status": ""}

    context = await browser.new_context(user_agent=UA, ignore_https_errors=True)
    try:
        home = await fetch(context, website)
        if not home:
            result["Status"] = "unreachable (playwright)"
            return result

        soup = BeautifulSoup(home, "html.parser")
        pages_html = [home]
        for sub in discover_subpages(soup, website):
            h = await fetch(context, sub)
            if h:
                pages_html.append(h)
            await asyncio.sleep(random.uniform(0.2, 0.5))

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
            "Status": "ok (playwright)",
        })
    finally:
        await context.close()
    return result


def load_done(path):
    done = set()
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    w = (row.get("Website") or "").strip()
                    if w:
                        done.add(w)
        except Exception:
            pass
    return done


def summarize(path):
    total = ok = email = 0
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            total += 1
            if (r.get("Status") or "").startswith("ok"):
                ok += 1
            if r.get("Emails_Generic") or r.get("Emails_Named"):
                email += 1
    print(f"\n[done] {path} now holds {total} recrawled firms")
    print(f"   {ok} rendered successfully ({ok/total:.0%})" if total else "")
    print(f"   {email} have at least one email")


async def run(args):
    rows = list(csv.DictReader(open(args.input, encoding="utf-8")))
    if not rows:
        sys.exit(f"{args.input} is empty.")
    cols = list(rows[0].keys()) + [c for c in EXTRA_COLS if c not in rows[0].keys()]

    targets = [r for r in rows if r.get("Website", "").strip()]
    if args.region:
        wanted = [w.strip().lower() for w in args.region.split(",") if w.strip()]
        targets = [r for r in targets
                   if any(w in (r.get("Region", "") or "").lower() for w in wanted)]

    if args.fresh and os.path.exists(args.output):
        os.remove(args.output)
    done = load_done(args.output)
    if done:
        before = len(targets)
        targets = [r for r in targets if r["Website"].strip() not in done]
        print(f"resuming: {len(done)} already done, {before - len(targets)} skipped")

    if args.limit:
        targets = targets[:args.limit]

    print(f"{len(targets)} JS-only sites to recrawl, {args.workers} concurrent browser tabs.")
    if not targets:
        print("nothing left to do.")
        if os.path.exists(args.output):
            summarize(args.output)
        return

    file_exists = os.path.exists(args.output)
    lock = asyncio.Lock()
    done_ct = 0
    f = open(args.output, "a" if file_exists else "w", newline="", encoding="utf-8")
    writer = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
    if not file_exists:
        writer.writeheader()
        f.flush()

    sem = asyncio.Semaphore(args.workers)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        async def worker(row):
            nonlocal done_ct
            async with sem:
                try:
                    data = await enrich_site(browser, row["Website"].strip())
                except Exception as e:
                    data = {"Status": f"error: {e}"}
            async with lock:
                writer.writerow({**row, **data})
                f.flush()
                done_ct += 1
                if done_ct % 25 == 0 or done_ct == len(targets):
                    print(f"  {done_ct}/{len(targets)} recrawled")

        await asyncio.gather(*(worker(r) for r in targets))
        await browser.close()

    f.close()
    summarize(args.output)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--input", default=INPUT)
    ap.add_argument("--output", default=OUTPUT)
    ap.add_argument("--region", default="")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
