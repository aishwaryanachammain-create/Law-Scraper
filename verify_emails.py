#!/usr/bin/env python3
"""
Mailbox verification  (stage 3b)
================================
Confirms email addresses actually exist, beyond the MX check already done.

TWO MODES:
  --mode api    RELIABLE. Uses a verifier service (ZeroBounce/NeverBounce
                free tier ~100/day). Set your key below. Returns valid/invalid.
  --mode smtp   BEST-EFFORT + FREE. Probes the mail server directly. Often
                blocked (port 25) or deliberately misleading (Google/MS), so
                treat 'smtp_ok' as a weak signal, not proof.

Which emails it checks, in priority order per row:
  1. Owner_Email (the promoted candidate)   2. first Firm_Emails entry

Adds columns: Email_Verified (yes/no/unknown), Email_Verified_Which.
Rows whose owner email verifies keep tier 'ready'; invalids get flagged.

Run:
  pip install requests dnspython
  python verify_emails.py --mode api --limit 100      # start small on free tier
  python verify_emails.py --mode smtp                 # free, best-effort
"""

import csv
import re
import time
import socket
import smtplib
import argparse

try:
    import dns.resolver
    HAVE_DNS = True
except ImportError:
    HAVE_DNS = False

INPUT = "lawfirms_final.csv"
OUTPUT = "lawfirms_verified.csv"

# ---- API config: put your free-tier key here for --mode api ----
ZEROBOUNCE_KEY = ""          # https://www.zerobounce.net  (free ~100/day)
# ----------------------------------------------------------------

FROM_ADDR = "verify@example.com"     # used only as SMTP MAIL FROM
_mx_cache = {}


def pick_email(row):
    e = (row.get("Owner_Email", "") or "").strip()
    if e:
        return e, "owner"
    firm = [x.strip() for x in (row.get("Firm_Emails", "") or "").split("|") if x.strip()]
    return (firm[0], "firm") if firm else ("", "")


def mx_host(domain):
    if domain in _mx_cache:
        return _mx_cache[domain]
    host = None
    if HAVE_DNS:
        try:
            recs = sorted(dns.resolver.resolve(domain, "MX"),
                          key=lambda r: r.preference)
            host = str(recs[0].exchange).rstrip(".")
        except Exception:
            host = None
    _mx_cache[domain] = host
    return host


def verify_api(email):
    """ZeroBounce validate. Returns 'yes'/'no'/'unknown'."""
    import requests
    try:
        r = requests.get("https://api.zerobounce.net/v2/validate",
                         params={"api_key": ZEROBOUNCE_KEY, "email": email},
                         timeout=25)
        status = r.json().get("status", "")
        if status == "valid":
            return "yes"
        if status in ("invalid", "spamtrap", "abuse"):
            return "no"
        return "unknown"       # catch-all, unknown, do_not_mail
    except Exception:
        return "unknown"


def verify_smtp(email):
    """Best-effort SMTP RCPT probe. 'yes'/'no'/'unknown' (often unknown)."""
    domain = email.split("@")[-1]
    host = mx_host(domain)
    if not host:
        return "unknown"
    try:
        server = smtplib.SMTP(timeout=12)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["api", "smtp"], default="smtp")
    ap.add_argument("--limit", type=int, default=0, help="cap addresses checked")
    ap.add_argument("--tier", default="ready",
                    help="only verify rows of this tier (default ready)")
    args = ap.parse_args()

    if args.mode == "api" and not ZEROBOUNCE_KEY:
        print("⚠  --mode api needs ZEROBOUNCE_KEY set at the top of the file.")
        return

    rows = list(csv.DictReader(open(INPUT, encoding="utf-8")))
    cols = list(rows[0].keys())
    for c in ("Email_Verified", "Email_Verified_Which"):
        if c not in cols:
            cols.append(c)

    checked = yes = no = 0
    for r in rows:
        r.setdefault("Email_Verified", "")
        r.setdefault("Email_Verified_Which", "")
        if args.tier and r.get("Tier") != args.tier:
            continue
        email, which = pick_email(r)
        if not email:
            continue
        if args.limit and checked >= args.limit:
            break
        result = verify_api(email) if args.mode == "api" else verify_smtp(email)
        r["Email_Verified"] = result
        r["Email_Verified_Which"] = f"{which}:{email}"
        checked += 1
        yes += result == "yes"
        no += result == "no"
        if result == "no" and which == "owner":
            r["Owner_Email_Status"] = "invalid"    # don't trust it downstream
        if checked % 25 == 0:
            print(f"  {checked} checked — {yes} valid, {no} invalid")
        if args.mode == "smtp":
            time.sleep(1.5)        # be gentle on mail servers

    with open(OUTPUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"\n✅ {OUTPUT}: {checked} addresses checked "
          f"({args.mode}) — {yes} valid, {no} invalid, "
          f"{checked - yes - no} unknown")


if __name__ == "__main__":
    main()