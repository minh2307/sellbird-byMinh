#!/usr/bin/env python3
"""Dual-mailbox 60-lead warmup & RPM Email 1 dispatcher (30 Gmail + 30 Brevo SMTP)."""

import argparse
import asyncio
import csv
import json
import pathlib
import random
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from email.utils import make_msgid

import aiosmtplib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import rpm_mail as mail
from rpm_email2_followup import LEADS_CSV_OUT, LEADS_MAP_PATH, SELLBIRD_ROOT, SITE_META

BATCH_CSV = SELLBIRD_ROOT / "data" / "warmup_batch_60_clean.csv"
CAMPAIGN_ID = "eglobaltelcare-rpm-2027-email1"


def sync_leads_registry(rows: list[dict]) -> None:
    existing = json.loads(LEADS_MAP_PATH.read_text("utf-8")) if LEADS_MAP_PATH.exists() else {}
    for row in rows:
        rid = row["rid"]
        email = row["email"].strip().lower()
        site = row["site"] if row["site"] in SITE_META else "clinical"
        if rid in existing:
            continue
        existing[rid] = {
            "rid": rid,
            "name": row["company"],
            "email": email,
            "category": row["specialty"] or "Medical clinic",
            "phone": "",
            "source_csv": BATCH_CSV.name,
            "default_site": site,
            "email1_link": row["link"],
            "billing_link": f"{SITE_META['billing']['url']}?rid={rid}",
            "california_link": f"{SITE_META['california']['url']}?rid={rid}",
            "clinical_link": f"{SITE_META['clinical']['url']}?rid={rid}",
            "buyers_link": f"{SITE_META['buyers']['url']}?rid={rid}",
        }
    LEADS_MAP_PATH.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    cols = ["rid", "name", "email", "category", "phone", "source_csv", "default_site",
            "email1_link", "billing_link", "california_link", "clinical_link", "buyers_link"]
    with LEADS_CSV_OUT.open("w", encoding="utf-8", newline="") as out_fh:
        w = csv.DictWriter(out_fh, fieldnames=cols)
        w.writeheader()
        for rec in existing.values():
            w.writerow({k: rec.get(k, "") for k in cols})


async def verify_smtp_only(smtp_provider) -> None:
    client = aiosmtplib.SMTP(
        hostname=smtp_provider.smtp_host,
        port=smtp_provider.smtp_port,
        start_tls=(smtp_provider.smtp_port == 587),
        use_tls=(smtp_provider.smtp_port == 465),
        timeout=20,
    )
    await client.connect()
    try:
        await client.login(smtp_provider.smtp_user, smtp_provider.smtp_pass)
    finally:
        try:
            await client.quit()
        except Exception:
            pass


def already_blocked(db: sqlite3.Connection, email: str, rid: str) -> bool:
    if db.execute("SELECT 1 FROM rpm_email_state WHERE lower(email)=? OR rid=?", (email, rid)).fetchone():
        return True
    if db.execute("SELECT 1 FROM outbox WHERE lower(to_email)=?", (email,)).fetchone():
        return True
    parts = email.partition("@")[2].split(".")
    domains = [".".join(parts[i:]) for i in range(len(parts) - 1)]
    if db.execute(
        f"SELECT 1 FROM suppressions WHERE (kind='address' AND lower(value)=?) "
        f"OR (kind='domain' AND lower(value) IN ({','.join('?' for _ in domains)}))",
        (email, *domains),
    ).fetchone():
        return True
    return False


async def run_dispatch(send: bool, delay_min: float, delay_max: float) -> None:
    from sellbird.config import load_config, load_env
    from sellbird.integrations.gmail import GmailProvider
    from sellbird.integrations.mail_provider import MailIdentity
    from sellbird.integrations.smtp_mail import SmtpImapProvider

    rows = list(csv.DictReader(BATCH_CSV.open("r", encoding="utf-8")))
    batch1 = [r for r in rows if r["batch"] == "Batch1_30"]
    batch2 = [r for r in rows if r["batch"] == "Batch2_30"]
    if len(batch1) != 30 or len(batch2) != 30:
        raise SystemExit(f"Expected 30+30 leads, found {len(batch1)}+{len(batch2)}")

    cfg = load_config(str(SELLBIRD_ROOT / "sellbird.local.yaml"))
    cfg.channels.email.signature.logo = ""
    env = load_env()

    gmail_cfg = load_config(str(SELLBIRD_ROOT / "sellbird.local.yaml"))
    gmail_cfg.persona.company = "EGlobalTelcare"
    gmail_cfg.persona.email = "work2307.contact@gmail.com"
    gmail_cfg.channels.email.signature.logo = ""
    gmail_provider = GmailProvider(gmail_cfg, env)

    smtp_provider = SmtpImapProvider(
        cfg, env,
        identity=MailIdentity(display_name="EGlobalTelcare", address="info@rikkeiportal.io.vn"),
    )

    ok_g, detail_g = await gmail_provider.test_connection()
    if not ok_g or "work2307.contact@gmail.com" not in detail_g.lower():
        raise SystemExit(f"Gmail OAuth check failed: {detail_g}")
    await verify_smtp_only(smtp_provider)
    print(f"Providers verified: Gmail=({detail_g}) | SMTP=(c9844f001@smtp-brevo.com -> info@rikkeiportal.io.vn)")

    db_path = SELLBIRD_ROOT / "data" / "sellbird.db"
    if not send:
        with mail.connect_db(db_path, write=False) as db:
            ready1 = sum(1 for r in batch1 if not already_blocked(db, r["email"].lower(), r["rid"]))
            ready2 = sum(1 for r in batch2 if not already_blocked(db, r["email"].lower(), r["rid"]))
        print(f"Dry-run ready: Batch1 (Gmail work2307)={ready1}/30 | Batch2 (SMTP info@rikkeiportal.io.vn)={ready2}/30")
        return

    sync_leads_registry(rows)

    interleaved = []
    for r1, r2 in zip(batch1, batch2):
        interleaved.append(("gmail", "work2307.contact@gmail.com", gmail_provider, r1))
        interleaved.append(("smtp", "info@rikkeiportal.io.vn", smtp_provider, r2))

    sent_counts = {"gmail": 0, "smtp": 0}
    failed = []
    skipped = 0
    headers = (
        ("Reply-To", mail.REPLY_TO),
        ("List-Unsubscribe", f"<mailto:{mail.REPLY_TO}?subject=unsubscribe>"),
    )

    with mail.connect_db(db_path, write=True) as db:
        prospect_ids = []
        for r in rows:
            em = r["email"].strip().lower()
            prow = db.execute("SELECT id FROM prospects WHERE lower(email)=?", (em,)).fetchone()
            if prow:
                prospect_ids.append(prow["id"])
        with db:
            for r in rows:
                db.execute(
                    "UPDATE prospects SET email_status='verified', email_verified=1 WHERE lower(email)=? AND status='new'",
                    (r["email"].strip().lower(),),
                )
            db.execute(
                "INSERT INTO actions(id, action_type, agent, details_json) VALUES (?, ?, ?, ?)",
                (
                    uuid.uuid4().hex[:32],
                    "people_email_verified_manually",
                    "user",
                    json.dumps({"source": "user_confirmed_warmup_60", "updated": len(prospect_ids), "prospect_ids": prospect_ids}),
                ),
            )

        for idx, (pname, sender_addr, provider, row) in enumerate(interleaved, 1):
            email = row["email"].strip().lower()
            rid = row["rid"]
            if already_blocked(db, email, rid):
                skipped += 1
                print(f"[{idx}/60] SKIP (already blocked/sent): {email}")
                continue
            if idx > 1 and delay_max > 0:
                await asyncio.sleep(random.uniform(delay_min, delay_max))
            pending_id = make_msgid(domain=sender_addr.partition("@")[2])
            if not mail.claim(db, email, rid, 1, pending_id):
                skipped += 1
                print(f"[{idx}/60] SKIP (claim exists): {email}")
                continue

            res = await provider.send_email(email, row["subject"], row["body"], headers=headers)
            if not res.ok or not res.message_id:
                failed.append((pname, email, res.error))
                print(f"[{idx}/60] FAIL ({pname} -> {email}): {res.error}")
                continue

            now_ca = datetime.now(mail.CA)
            mail.record_sent(db, email, 1, now_ca, res.message_id)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            prow = db.execute("SELECT id FROM prospects WHERE lower(email)=?", (email,)).fetchone()
            pid = prow["id"] if prow else ""
            with db:
                db.execute(
                    """INSERT INTO outbox(id, campaign_id, prospect_id, conversation_id, step, kind, to_email,
                       subject, body, status, send_at, sent_at, provider, message_id, thread_ref,
                       in_reply_to, error, approved_by, mailbox_id)
                       VALUES (?, ?, ?, '', 1, 'sequence', ?, ?, ?, 'sent', ?, ?, ?, ?, ?, '', '', 'user', ?)""",
                    (
                        uuid.uuid4().hex[:12], CAMPAIGN_ID, pid, email, row["subject"], row["body"],
                        now_utc, now_utc, pname, res.message_id, res.thread_ref or "",
                        "" if pname == "gmail" else sender_addr,
                    ),
                )
                if pid:
                    db.execute(
                        "UPDATE prospects SET status='contacted', personalization_notes=?, updated_at=? WHERE id=?",
                        (f"EGlobalTelcare RPM Email 1 link: {row['link']}", now_utc, pid),
                    )
            sent_counts[pname] += 1
            print(f"[{idx}/60] SENT ({pname}:{sender_addr} -> {email}) id={res.message_id}", flush=True)

    print(f"DONE: gmail_sent={sent_counts['gmail']}/30 | smtp_sent={sent_counts['smtp']}/30 | skipped={skipped} | failed={len(failed)}")
    if failed:
        print("FAILURES:", failed)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--delay-min", type=float, default=3.5)
    ap.add_argument("--delay-max", type=float, default=6.5)
    args = ap.parse_args()
    asyncio.run(run_dispatch(send=bool(args.send and not args.dry_run), delay_min=args.delay_min, delay_max=args.delay_max))


if __name__ == "__main__":
    main()
