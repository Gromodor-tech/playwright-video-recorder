#!/usr/bin/env python3
"""Generate, store, and print shareable /watch?id=<token> links (Task 6)."""

import argparse
import hashlib
import hmac
import os
import sys

import psycopg2.extras
from dotenv import load_dotenv

import db


def compute_token(secret: str, company_id: int) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        str(company_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def main() -> int:
    load_dotenv()

    secret = os.environ.get("VIDEO_LINK_SECRET", "").strip()
    if not secret:
        print("ERROR: VIDEO_LINK_SECRET is required", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(description="Generate shareable video links")
    parser.add_argument("--company", help="Only process a single company_name")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("VIDEO_BASE_URL", "http://localhost:8000"),
        help="Externally reachable base URL (default: VIDEO_BASE_URL or http://localhost:8000)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate and overwrite existing link_token values",
    )
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    db.wait_for_db()
    db.init_schema()

    sql = """
        SELECT c.id, c.company_name, c.link_token
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE v.video_url IS NOT NULL AND v.video_url <> ''
    """
    params = []
    if args.company:
        sql += " AND c.company_name = %s"
        params.append(args.company.strip())
    sql += " ORDER BY c.id"

    conn = db.connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

            updated = 0
            for row in rows:
                company_id = row["id"]
                token = row["link_token"]
                if not token or args.force:
                    token = compute_token(secret, company_id)
                    cur.execute(
                        """
                        UPDATE companies
                        SET link_token = %s, updated_at = NOW()
                        WHERE id = %s
                        """,
                        (token, company_id),
                    )
                    updated += 1
                print(f"{base_url}/watch?id={token}")
        conn.commit()
    finally:
        conn.close()

    print(f"Processed {len(rows)} companies (updated {updated} tokens).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())