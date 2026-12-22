#!/usr/bin/env python3
"""Permission-based, zero-link plain-text Email 1 dispatcher for EGlobalTelcare RPM.

Usage:
  python3 scripts/send_permission_email1.py --csv data/leads_near_92845_with_email.csv --limit 30 --dry-run
  python3 scripts/send_permission_email1.py --csv data/leads_near_92845_with_email.csv --limit 30 --provider smtp --send
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import pathlib
import random
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from email.utils import make_msgid

SELLBIRD_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SELLBIRD_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import rpm_mail as mail

CAMPAIGN_ID = "eglobaltelcare-rpm-2027-perm-email1"
DEFAULT_POSTAL = "12062 Valley View St, Ste 225B, Garden Grove, CA 92845-1781"
DEFAULT_CSV = SELLBIRD_ROOT / "data" / "leads_near_92845_with_email.csv"
EMAIL_RE = re.compile(r"^[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+$", re.I)

COPY_BY_SITE = {
    "billing": {
        "subject": "2027 RPM CPT billing sheet",
        "intro": (
            "With CMS finalizing the CY2027 national adjustment for RPM device codes "
            "99454 and 99445 (-21.1%, $52.11 to $41.11), several billing teams are "
            "reviewing 2-15 day cohort rules and 99470 interactive time before submitting 2027 claims."
        ),
        "ask": "Would you like me to send over our 1-page CY2027 RPM billing & 14-rule audit checklist PDF?",
    },
    "california": {
        "subject": "California 2027 RPM rate brief",
        "intro": (
            "California clinics under Noridian JE and Medi-Cal have different locality "
            "adjustments heading into CY2027 alongside the national device-code update "
            "(CPT 99454/99445 down about 21.1%)."
        ),
        "ask": "Want me to send the 1-page California 2027 RPM locality & Medi-Cal overview PDF?",
    },
    "clinical": {
        "subject": "home bp triage workflow",
        "intro": (
            "Practices tracking home blood pressure often run into alert fatigue unless "
            "medical assistants sort routine readings before physician review."
        ),
        "ask": "Would it be helpful if I sent over a 1-page Green, Amber, and Red home BP escalation protocol PDF?",
    },
    "buyers": {
        "subject": "2027 RPM vendor scorecard",
        "intro": (
            "Clinic leaders evaluating RPM heading into CY2027 are comparing vendors on "
            "audit-ready time tracking, 2-15 day cohort reporting, and staff workload."
        ),
        "ask": "Would you like me to send our 1-page 2027 RPM vendor evaluation scorecard PDF?",
    },
}


def make_rid(email: str) -> str:
    return "dr_" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:12]


def extract_email(row: dict) -> str:
    for key in ("primary_email", "email", "work_email", "contact_email", "Email"):
        val = (row.get(key) or "").strip()
        if EMAIL_RE.match(val):
            return val.lower()
    raw_all = (row.get("all_emails") or "").strip()
    if raw_all:
        for part in raw_all.split(","):
            cand = part.strip()
            if EMAIL_RE.match(cand):
                return cand.lower()
    return ""


def extract_greeting(row: dict) -> str:
    for key in ("contact_person", "doctor_name", "contact_name", "first_name", "full_name"):
        val = (row.get(key) or "").strip()
        if val:
            first = val.removeprefix("Dr.").removeprefix("dr.").strip().split()[0]
            if first and first.isalpha():
                return f"Hi {first},"
    return "Hi team,"


def pick_site(row: dict) -> str:
    explicit = (row.get("site") or row.get("default_site") or "").strip().lower()
    if explicit in COPY_BY_SITE:
        return explicit
    cat = " ".join(str(row.get(k) or "") for k in ("category", "specialty", "title", "clinic_name", "company")).lower()
    if any(w in cat for w in ("billing", "revenue", "rcm", "coder")):
        return "billing"
    if any(w in cat for w in ("fqhc", "community", "california", "home health")):
        return "california"
    if any(w in cat for w in ("owner", "admin", "manager", "director", "mso", "ipa", "ceo")):
        return "buyers"
    return "clinical"


def build_plain_body(row: dict, site: str, postal: str) -> str:
    copy = COPY_BY_SITE[site]
    greeting = extract_greeting(row)
    return (
        f"{greeting}\n\n"
        f"{copy['intro']}\n\n"
        f"{copy['ask']}\n\n"
        f"EGlobalTelcare | {postal}\n"
        f'Reply "unsubscribe" to opt out of future emails.'
    )


def has_link(text: str) -> bool:
    return bool(re.search(r"https?://|www\.", text, re.I))


def is_blocked(db: sqlite3.Connection, email: str, rid: str) -> bool:
    if db.execute("SELECT 1 FROM rpm_email_state WHERE lower(email)=? OR rid=?", (email, rid)).fetchone():
        return True
    if db.execute("SELECT 1 FROM outbox WHERE lower(to_email)=?", (email,)).fetchone():
        return True
    parts = email.partition("@")[2].split(".")
    domains = [".".join(parts[i:]) for i in range(len(parts) - 1)]
    if domains and db.execute(
        f"SELECT 1 FROM suppressions WHERE (kind IN ('address','email') AND lower(value)=?) "
        f"OR (kind='domain' AND lower(value) IN ({','.join('?' for _ in domains)}))",
        (email, *domains),
    ).fetchone():
        return True
    return False


async def run_campaign(csv_path: pathlib.Path, limit: int, provider_name: str, send: bool, delay_min: float, delay_max: float) -> None:
    if not csv_path.is_file():
        raise SystemExit(f"CSV not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        raw_rows = list(csv.DictReader(fh))

    db_path = SELLBIRD_ROOT / "data" / "sellbird.db"
    env_map = mail.settings(SELLBIRD_ROOT / ".env")
    postal = (env_map.get("RPM_POSTAL_ADDRESS") or DEFAULT_POSTAL).strip()

    seen: set[str] = set()
    queue: list[tuple[str, str, str, str, str, dict]] = []
    with mail.connect_db(db_path, write=False) as db:
        for row in raw_rows:
            email = extract_email(row)
            if not email or email in seen:
                continue
            seen.add(email)
            rid = (row.get("rid") or "").strip() or make_rid(email)
            if is_blocked(db, email, rid):
                continue
            site = pick_site(row)
            subject = COPY_BY_SITE[site]["subject"]
            body = build_plain_body(row, site, postal)
            if has_link(body):
                raise RuntimeError(f"Zero-link guard tripped for {email}")
            queue.append((email, rid, site, subject, body, row))
            if len(queue) >= limit:
                break

    print(
        f"Permission Email 1 ({provider_name}, 0 links) | CSV={csv_path.name} | "
        f"unique_rows={len(seen)} | eligible={len(queue)} (limit={limit})"
    )
    for email, rid, site, subject, body, _ in queue[:5]:
        print(f"  - {email} | {rid} | site={site} | subject={subject!r} | has_link={has_link(body)}")
    if queue:
        print("\n--- SAMPLE BODY (0 links) ---")
        print(queue[0][4])
        print("--- END SAMPLE ---")

    if not send:
        print("\nDry-run complete: 0 emails sent.")
        return

    from sellbird.config import load_config, load_env
    from sellbird.integrations.gmail import GmailProvider
    from sellbird.mailboxes import build_provider
    from sellbird.secrets import SecretStore

    cfg = load_config(str(SELLBIRD_ROOT / "sellbird.local.yaml"))
    cfg.channels.email.signature.logo = ""
    sb_env = load_env()

    if provider_name == "smtp":
        with mail.connect_db(db_path, write=False) as db:
            mb_row = db.execute("SELECT * FROM mailboxes WHERE id=?", ("rikkei-info",)).fetchone()
            if not mb_row:
                raise SystemExit("Mailbox 'rikkei-info' not found in sellbird.db")
            mb = dict(mb_row)
        provider = build_provider(mb, config=cfg, env=sb_env, secrets=SecretStore())
        sender_addr = mb["address"]
        mailbox_id = mb["id"]
    else:
        cfg.persona.company = "EGlobalTelcare"
        cfg.persona.email = "work2307.contact@gmail.com"
        provider = GmailProvider(cfg, sb_env)
        ok_g, detail_g = await provider.test_connection()
        if not ok_g:
            raise SystemExit(f"Gmail OAuth check failed: {detail_g}")
        sender_addr = cfg.persona.email
        mailbox_id = ""

    headers = (
        ("Reply-To", mail.REPLY_TO),
        ("List-Unsubscribe", f"<mailto:{mail.REPLY_TO}?subject=unsubscribe>"),
    )

    sent = 0
    failed = 0
    with mail.connect_db(db_path, write=True) as db:
        if mail.workspace_paused(db):
            raise SystemExit("Sellbird sending is paused; 0 sent.")
        for idx, (email, rid, site, subject, body, row) in enumerate(queue, 1):
            if is_blocked(db, email, rid):
                continue
            if idx > 1 and delay_max > 0:
                await asyncio.sleep(random.uniform(delay_min, delay_max))
            pending_id = make_msgid(domain=sender_addr.partition("@")[2])
            if not mail.claim(db, email, rid, 1, pending_id):
                continue
            res = await provider.send_email(email, subject, body, headers=headers)
            if not res.ok or not res.message_id:
                failed += 1
                print(f"[{idx}/{len(queue)}] FAIL ({email}): {res.error}")
                continue
            now_ca = datetime.now(mail.CA)
            mail.record_sent(db, email, 1, now_ca, res.message_id)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            prow = db.execute("SELECT id FROM prospects WHERE lower(email)=?", (email,)).fetchone()
            pid = prow["id"] if prow else uuid.uuid4().hex[:12]
            if not prow:
                company = (row.get("clinic_name") or row.get("company") or "").strip()
                with db:
                    db.execute(
                        """INSERT INTO prospects
                           (id, company_id, first_name, last_name, email, email_verified, phone, phone_verified,
                            linkedin_url, title, seniority, department, source, source_url, status, score,
                            personalization_notes, company, industry, company_size, created_at, updated_at,
                            email_status, timezone, stage, stage_changed_at, lead_source, deal_value, next_step, deal_notes)
                           VALUES (?, '', '', '', ?, 1, '', 0, '', '', '', '', 'import', '', 'contacted', 0,
                                   ?, ?, '', '', ?, ?, 'verified', '', 'new', NULL, 'import', 0, '', '')""",
                        (pid, email, f"Permission Email 1 ({site})", company, now_utc, now_utc),
                    )
            with db:
                db.execute(
                    """INSERT OR IGNORE INTO outbox
                       (id, campaign_id, prospect_id, conversation_id, step, kind, to_email, subject, body,
                        status, send_at, sent_at, provider, message_id, thread_ref, in_reply_to, error,
                        created_at, updated_at, approved_by, mailbox_id)
                       VALUES (?, ?, ?, '', 1, 'sequence', ?, ?, ?, 'sent', ?, ?, ?, ?, ?, '', '', ?, ?, 'user', ?)""",
                    (uuid.uuid4().hex[:12], CAMPAIGN_ID, pid, email, subject, body,
                     now_utc, now_utc, provider_name, res.message_id, res.thread_ref or res.message_id,
                     now_utc, now_utc, mailbox_id),
                )
            sent += 1
            print(f"[{idx}/{len(queue)}] SENT ({provider_name} -> {email}) site={site}")
    print(f"Done. Sent={sent}, Failed={failed}.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Send permission-based, zero-link Email 1 via SMTP or Gmail.")
    ap.add_argument("--csv", type=pathlib.Path, default=DEFAULT_CSV)
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--provider", choices=["smtp", "gmail"], default="smtp")
    ap.add_argument("--delay-min", type=float, default=6.0)
    ap.add_argument("--delay-max", type=float, default=14.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    args = ap.parse_args()

    asyncio.run(
        run_campaign(
            csv_path=args.csv,
            limit=max(1, args.limit),
            provider_name=args.provider,
            send=bool(args.send and not args.dry_run),
            delay_min=args.delay_min,
            delay_max=args.delay_max,
        )
    )


if __name__ == "__main__":
    main()
