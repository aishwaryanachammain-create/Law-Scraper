#!/usr/bin/env python3
"""
Load the pipeline output into hosted Postgres for n8n  (stage 5)
==================================================================
n8n Cloud can't read a local file or run community/shell nodes, so the
final CSV needs to live somewhere n8n's native Postgres node can reach.
This loads lawfirms_verified.csv into a free managed Postgres (Supabase/
Neon/etc via DATABASE_URL) with the indexes n8n actually needs:

  idx_tier_status   -- the main query: "next pending firms in this tier"
  idx_domain        -- lookups/joins by domain
  idx_primary_email -- matching an inbound reply back to its firm row
  idx_region        -- per-region batching

Adds a `workflow_status` column (default 'pending') that n8n owns --
this script only ever INSERTs new rows or refreshes DATA columns on
existing ones; it never touches workflow_status, so a rebuild after
scraping more regions never resets send-progress n8n has already made.

Setup:
  1. Create a free Postgres project (Supabase or Neon.tech).
  2. Copy .env.example to .env and set DATABASE_URL to its connection string.
  3. pip install psycopg2-binary python-dotenv   (already installed here)

Run:
  python build_postgres.py                       # lawfirms_verified.csv -> Postgres
  python build_postgres.py --input other.csv
"""

import csv
import os
import argparse

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

INPUT = "lawfirms_verified.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms (
    id                      BIGSERIAL PRIMARY KEY,
    dedupe_key              TEXT NOT NULL UNIQUE,
    firm                    TEXT,
    website                 TEXT,
    domain                  TEXT,
    phone                   TEXT,
    firm_emails             TEXT,
    owner_guess             TEXT,
    owner_confidence        TEXT,
    owner_email_candidates  TEXT,
    owner_email             TEXT,
    owner_email_status      TEXT,
    primary_email           TEXT,
    linkedin                TEXT,
    instagram               TEXT,
    facebook                TEXT,
    twitter                 TEXT,
    address                 TEXT,
    region                  TEXT,
    team_count              TEXT,
    size_5_50               TEXT,
    size_gate               TEXT,
    tier                    TEXT,
    offdomain_emails        TEXT,
    crawl_status            TEXT,
    email_verified          TEXT,
    email_verified_which    TEXT,
    workflow_status         TEXT NOT NULL DEFAULT 'pending',
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tier_status     ON firms(tier, workflow_status);
CREATE INDEX IF NOT EXISTS idx_region          ON firms(region);
CREATE INDEX IF NOT EXISTS idx_domain          ON firms(domain);
CREATE INDEX IF NOT EXISTS idx_primary_email   ON firms(primary_email);
CREATE INDEX IF NOT EXISTS idx_workflow_status ON firms(workflow_status);

-- pre-filtered views so n8n's SQL stays a one-liner
CREATE OR REPLACE VIEW v_ready_email AS
    SELECT * FROM firms WHERE tier = 'ready' AND primary_email <> '';
CREATE OR REPLACE VIEW v_phone_only AS
    SELECT * FROM firms WHERE tier = 'phone_only';
"""

DATA_COLUMNS = [
    "dedupe_key", "firm", "website", "domain", "phone", "firm_emails",
    "owner_guess", "owner_confidence", "owner_email_candidates", "owner_email",
    "owner_email_status", "primary_email", "linkedin", "instagram", "facebook",
    "twitter", "address", "region", "team_count", "size_5_50", "size_gate",
    "tier", "offdomain_emails", "crawl_status", "email_verified",
    "email_verified_which",
]

UPSERT = f"""
INSERT INTO firms ({", ".join(DATA_COLUMNS)}, updated_at) VALUES %s
ON CONFLICT (dedupe_key) DO UPDATE SET
    {", ".join(f"{c}=EXCLUDED.{c}" for c in DATA_COLUMNS if c != "dedupe_key")},
    updated_at = now()
    -- workflow_status is deliberately absent: n8n owns it, a rebuild never resets it
"""

ROW_TEMPLATE = "(" + ",".join(["%s"] * len(DATA_COLUMNS)) + ", now())"


def dedupe_key(row):
    dom = (row.get("Domain") or "").strip().lower()
    if dom:
        return dom
    return f"{(row.get('Firm') or '').strip().lower()}|{(row.get('Address') or '').strip().lower()}"


def primary_email(row):
    owner = (row.get("Owner_Email") or "").strip()
    if owner:
        return owner
    firm_emails = [e.strip() for e in (row.get("Firm_Emails") or "").split("|") if e.strip()]
    return firm_emails[0] if firm_emails else ""


def row_tuple(r):
    return (
        dedupe_key(r), r.get("Firm", ""), r.get("Website", ""), r.get("Domain", ""),
        r.get("Phone", ""), r.get("Firm_Emails", ""), r.get("Owner_Guess", ""),
        r.get("Owner_Confidence", ""), r.get("Owner_Email_Candidates", ""),
        r.get("Owner_Email", ""), r.get("Owner_Email_Status", ""), primary_email(r),
        r.get("LinkedIn", ""), r.get("Instagram", ""), r.get("Facebook", ""),
        r.get("Twitter", ""), r.get("Address", ""), r.get("Region", ""),
        r.get("Team_Count", ""), r.get("Size_5_50", ""), r.get("Size_Gate", ""),
        r.get("Tier", ""), r.get("OffDomain_Emails", ""), r.get("Status", ""),
        r.get("Email_Verified", ""), r.get("Email_Verified_Which", ""),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=INPUT)
    args = ap.parse_args()

    load_dotenv()
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("[error] DATABASE_URL not set. Copy .env.example to .env and fill it in.")
        return

    rows = list(csv.DictReader(open(args.input, encoding="utf-8")))
    if not rows:
        print(f"{args.input} is empty.")
        return

    data = [row_tuple(r) for r in rows]

    conn = psycopg2.connect(db_url)
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute("SELECT COUNT(*) FROM firms")
            before = cur.fetchone()[0]

            psycopg2.extras.execute_values(cur, UPSERT, data, template=ROW_TEMPLATE)

            cur.execute("SELECT COUNT(*) FROM firms")
            after = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    print(f"[done] {after} total rows in Postgres "
          f"({after - before} new, {len(data) - (after - before)} refreshed in place)")


if __name__ == "__main__":
    main()
