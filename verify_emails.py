#!/usr/bin/env python3
"""
Mailbox verification  (stage 3b)
================================
Confirms email addresses actually exist, beyond the MX check already done.

THREE MODES:
  --mode api          RELIABLE. Hunter.io verifier (free ~25-50/month total,
                      not recurring). Set HUNTER_KEY below. valid/invalid.
  --mode neverbounce  RELIABLE, separate free-credit pool from Hunter's --
                      NeverBounce gives ~1000 one-time free credits on signup.
                      Set NEVERBOUNCE_KEY below. valid/invalid/catchall.
  --mode smtp         BEST-EFFORT + FREE. Probes the mail server directly.
                      Often blocked (port 25) or deliberately misleading
                      (Google/MS), so treat 'unknown' as a weak signal, not
                      proof.

Stack api + neverbounce to cover more addresses for $0 before falling back
to smtp for the rest -- each provider's free credits are a separate pool.

Which emails it checks, in priority order per row:
  1. Owner_Email (the promoted candidate)   2. first Firm_Emails entry

Adds columns: Email_Verified (yes/no/unknown), Email_Verified_Which.
Rows whose owner email verifies keep tier 'ready'; invalids get flagged.

Checks run CONCURRENTLY (--workers) and every result is cached to
verify_progress.csv by email address as soon as it's known -- so an
interrupted run (or a deliberately small --limit batch) never re-checks an
address it already has an answer for, even across a regenerated final.csv.

Run:
  pip install requests dnspython
  python verify_emails.py --mode api --limit 100         # start small on free tier
  python verify_emails.py --mode neverbounce --limit 100 # separate free-credit pool
  python verify_emails.py --mode smtp                    # free, best-effort
"""

import csv
import os
import socket
import smtplib
import argparse
import threading
from concurrent.futures import ThreadPoolExecutor

try:
    import dns.resolver
    HAVE_DNS = True
except ImportError:
    HAVE_DNS = False

INPUT = "lawfirms_final.csv"
OUTPUT = "lawfirms_verified.csv"
PROGRESS_FILE = "verify_progress.csv"
WORKERS = 10

# ---- API config: put your free-tier key(s) here ----
HUNTER_KEY = "17490e1b245349e6000d101faaadf1b5134b22a2"  # https://hunter.io/api-keys  (free ~25-50/month)
NEVERBOUNCE_KEY = "private_ccf484c7a35c5e1fb8d2fcbf7e9d0f98"  # https://app.neverbounce.com/settings/api  (free ~1000 one-time)
# ------------------------------------------------------

FROM_ADDR = "verify@example.com"     # used only as SMTP MAIL FROM
_mx_cache = {}
_mx_lock = threading.Lock()

if HAVE_DNS:
    # This environment's DNS resolver has ~5s of round-trip latency even for a
    # normal, valid answer (see resolve_tier.py) -- a tighter timeout just
    # turns real domains into false negatives.
    _resolver = dns.resolver.Resolver()
    _resolver.timeout = 6
    _resolver.lifetime = 10


def pick_email(row):
    e = (row.get("Owner_Email", "") or "").strip()
    if e:
        return e, "owner"
    firm = [x.strip() for x in (row.get("Firm_Emails", "") or "").split("|") if x.strip()]
    return (firm[0], "firm") if firm else ("", "")


def mx_host(domain):
    with _mx_lock:
        if domain in _mx_cache:
            return _mx_cache[domain]
    host = None
    if HAVE_DNS:
        try:
            recs = sorted(_resolver.resolve(domain, "MX"),
                          key=lambda r: r.preference)
            host = str(recs[0].exchange).rstrip(".")
        except Exception:
            host = None
    with _mx_lock:
        _mx_cache[domain] = host
    return host


def verify_api(email):
    """Hunter.io email-verifier. Returns 'yes'/'no'/'unknown'/'quota'."""
    import requests
    try:
        r = requests.get("https://api.hunter.io/v2/email-verifier",
                         params={"email": email, "api_key": HUNTER_KEY},
                         timeout=25)
        if r.status_code == 429:      # rate/quota hit
            return "quota"
        status = (r.json().get("data", {}) or {}).get("status", "")
        # Hunter statuses: valid, invalid, accept_all, webmail, disposable,
        # unknown. Treat only 'valid' as yes, only 'invalid' as no.
        if status == "valid":
            return "yes"
        if status in ("invalid", "disposable"):
            return "no"
        return "unknown"     # accept_all / webmail / unknown -> not confirmable
    except Exception:
        return "unknown"


def verify_neverbounce(email):
    """NeverBounce v4 single-check. Returns 'yes'/'no'/'unknown'/'quota'."""
    import requests
    try:
        r = requests.get("https://api.neverbounce.com/v4/single/check",
                         params={"email": email, "key": NEVERBOUNCE_KEY},
                         timeout=25)
        data = r.json()
        status = data.get("status", "")
        if status in ("no_credits", "auth_fail", "throttle_triggered"):
            return "quota"
        if status != "success":
            return "unknown"
        result = data.get("result", "")
        # NeverBounce results: valid, invalid, disposable, catchall, unknown.
        # catchall means the domain accepts any address -- not confirmable,
        # same ceiling as Hunter's accept_all.
        if result == "valid":
            return "yes"
        if result in ("invalid", "disposable"):
            return "no"
        return "unknown"
    except Exception:
        return "unknown"


def verify_smtp(email):
    """Best-effort SMTP RCPT probe. 'yes'/'no'/'unknown' (often unknown)."""
    domain = email.split("@")[-1]
    host = mx_host(domain)
    if not host:
        return "unknown"
    try:
        server = smtplib.SMTP(timeout=15)
        server.connect(host, 25)
        server.helo("example.com")
        server.mail(FROM_ADDR)
        code, _ = server.rcpt(email)
        server.quit()
        if code in (250, 251):
            return "yes"
        if code in (550, 551, 553):
            return "no"
        return "unknown"
    except (smtplib.SMTPException, socket.error, OSError):
        return "unknown"       # blocked / greylisted / port 25 filtered


def load_progress():
    progress = {}
    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    progress[row["email"]] = (row["which"], row["result"])
        except Exception:
            pass
    return progress


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["api", "neverbounce", "smtp"], default="smtp")
    ap.add_argument("--limit", type=int, default=0, help="cap NEW addresses checked this run")
    ap.add_argument("--tier", default="ready",
                    help="only verify rows of this tier (default ready)")
    ap.add_argument("--owner-only", action="store_true",
                    help="verify ONLY guessed owner emails, skip firm inboxes")
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args()

    if args.mode == "api" and not HUNTER_KEY:
        print("[warn]  --mode api needs HUNTER_KEY set at the top of the file.")
        return
    if args.mode == "neverbounce" and not NEVERBOUNCE_KEY:
        print("[warn]  --mode neverbounce needs NEVERBOUNCE_KEY set at the top of the file.")
        return

    verifier = {"api": verify_api, "neverbounce": verify_neverbounce,
                "smtp": verify_smtp}[args.mode]

    rows = list(csv.DictReader(open(INPUT, encoding="utf-8")))
    cols = list(rows[0].keys())
    for c in ("Email_Verified", "Email_Verified_Which"):
        if c not in cols:
            cols.append(c)

    progress = load_progress()
    print(f"progress cache: {len(progress)} addresses already checked in a prior run")
    is_new_progress = not os.path.exists(PROGRESS_FILE) or os.path.getsize(PROGRESS_FILE) == 0
    progress_f = open(PROGRESS_FILE, "a", newline="", encoding="utf-8")
    progress_w = csv.writer(progress_f)
    if is_new_progress:
        progress_w.writerow(["email", "which", "result"])
        progress_f.flush()
    progress_lock = threading.Lock()

    todo = []          # (row, email, which) needing a fresh check this run
    from_cache = 0
    for r in rows:
        r.setdefault("Email_Verified", "")
        r.setdefault("Email_Verified_Which", "")
        if args.tier and r.get("Tier") != args.tier:
            continue
        email, which = pick_email(r)
        if not email:
            continue
        if args.owner_only and which != "owner":
            continue          # spend credits only on guessed owner emails
        if email in progress:
            cached_which, result = progress[email]
            r["Email_Verified"] = result
            r["Email_Verified_Which"] = f"{cached_which}:{email}"
            if result == "no" and cached_which == "owner":
                r["Owner_Email_Status"] = "invalid"
            from_cache += 1
            continue
        todo.append((r, email, which))

    if args.limit:
        todo = todo[:args.limit]

    print(f"{from_cache} rows filled from cache, {len(todo)} new addresses to check "
          f"now ({args.mode}, {args.workers} workers).")

    checked = yes = no = 0
    quota_hit = threading.Event()
    lock = threading.Lock()

    def worker(item):
        r, email, which = item
        if quota_hit.is_set():
            return
        result = verifier(email)
        if result == "quota":
            quota_hit.set()
            return
        with lock:
            r["Email_Verified"] = result
            r["Email_Verified_Which"] = f"{which}:{email}"
            if result == "no" and which == "owner":
                r["Owner_Email_Status"] = "invalid"
        with progress_lock:
            progress_w.writerow([email, which, result])
            progress_f.flush()
        nonlocal checked, yes, no
        with lock:
            checked += 1
            yes += result == "yes"
            no += result == "no"
            if checked % 25 == 0:
                print(f"  {checked} checked — {yes} valid, {no} invalid")

    if todo:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(worker, todo))
    progress_f.close()

    if quota_hit.is_set():
        print(f"[warn]  {args.mode} quota/rate limit hit — stopping. "
              "Re-run later to continue (already-checked rows are saved).")

    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"\n[done] {OUTPUT}: {from_cache + checked} addresses verified total "
          f"({checked} new this run) — {yes} valid, {no} invalid this run")


if __name__ == "__main__":
    main()
