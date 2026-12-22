#!/usr/bin/env python3
"""Sync VPS mailer logs (Email 1, Email 2, suppressions) into local data/sellbird.db."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sqlite3
import subprocess
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "sellbird.db"
SSH_KEY = ROOT / "eglobaltelecare" / "vps" / "id_ed25519_vps"
VPS_HOST = "minhnguyen@154.26.130.178"
VPS_DIR = "/home/minhnguyen/sellbird-mailer"
CAMPAIGN_ID = "eglobaltelcare-rpm-2027-email1"
CA_TZ = ZoneInfo("America/Los_Angeles")


def fetch_vps_file(remote_name: str) -> str:
    cmd = [
        "ssh",
        "-i", str(SSH_KEY),
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=15",
        VPS_HOST,
        f"cat {VPS_DIR}/{remote_name} 2>/dev/null || true",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"SSH failed for {remote_name}: {res.stderr.strip()}")
    return res.stdout


def parse_jsonl(text: str) -> list[dict]:
    out: list[dict] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            out.append(json.loads(s))
        except ValueError:
            pass
    return out


def to_ca_str(iso_ts: str | None) -> str:
    if not iso_ts:
        return datetime.now(CA_TZ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return dt.astimezone(CA_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso_ts[:19].replace("T", " ")


def make_rid(email: str) -> str:
    return "dr_" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:12]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    sent1 = parse_jsonl(fetch_vps_file("sent_log.jsonl"))
    sent2 = parse_jsonl(fetch_vps_file("email2_sent_log.jsonl"))
    supps = parse_jsonl(fetch_vps_file("suppressions.jsonl"))

    demo_raw = fetch_vps_file("campaign_demo.json")
    lead_meta: dict[str, dict] = {}
    if demo_raw.strip():
        demo = json.loads(demo_raw)
        for row in demo.get("batch_a_smtp", []) + demo.get("batch_b_gmail", []):
            lead_meta[row["email"].strip().lower()] = row

    print(f"VPS logs fetched | email1={len(sent1)} | email2={len(sent2)} | suppressions={len(supps)} | leads_meta={len(lead_meta)}")
    if args.dry_run:
        print("Dry-run complete: 0 DB writes.")
        return

    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    now_iso = datetime.now(timezone.utc).isoformat()
    added_outbox = added_supp = updated_state = 0

    try:
        for step, records in ((1, sent1), (2, sent2)):
            for rec in records:
                if rec.get("status") != "sent" or not rec.get("email"):
                    continue
                em = rec["email"].strip().lower()
                meta = lead_meta.get(em, {})
                rid = meta.get("rid") or make_rid(em)
                mailbox_id = "rikkei-info" if rec.get("mailbox") == "info@rikkeiportal.io.vn" else (rec.get("mailbox") or "work2307.contact@gmail.com")

                row_p = con.execute("SELECT id FROM prospects WHERE lower(email)=?", (em,)).fetchone()
                if row_p:
                    pid = row_p["id"]
                else:
                    pid = f"vps_{rid}"
                    con.execute(
                        """INSERT OR IGNORE INTO prospects
                           (id, email, email_verified, company, industry, source, status, created_at, updated_at, lead_source)
                           VALUES (?, ?, 1, ?, ?, 'vps_mailer', 'contacted', ?, ?, 'vps_mailer')""",
                        (pid, em, meta.get("name") or "", meta.get("topic_label") or "", now_iso, now_iso),
                    )

                exists = con.execute(
                    "SELECT 1 FROM outbox WHERE campaign_id=? AND prospect_id=? AND step=?",
                    (CAMPAIGN_ID, pid, step),
                ).fetchone()
                if not exists:
                    oid = f"vps_{step}_{rid}"
                    subj = meta.get("subject") or ("Re: RPM brief" if step == 2 else "RPM brief")
                    if step == 2 and not subj.lower().startswith("re:"):
                        subj = f"Re: {subj}"
                    body = meta.get("body") or ""
                    sent_at = rec.get("sent_at") or now_iso
                    con.execute(
                        """INSERT OR IGNORE INTO outbox
                           (id, campaign_id, prospect_id, step, kind, to_email, subject, body, status, send_at, sent_at, provider, message_id, created_at, updated_at, mailbox_id)
                           VALUES (?, ?, ?, ?, 'email', ?, ?, ?, 'sent', ?, ?, ?, ?, ?, ?, ?)""",
                        (oid, CAMPAIGN_ID, pid, step, em, subj, body, sent_at, sent_at, rec.get("provider") or "smtp", rec.get("message_id"), now_iso, now_iso, mailbox_id),
                    )
                    added_outbox += 1

                ca_str = to_ca_str(rec.get("sent_at"))
                if step == 1:
                    con.execute(
                        """INSERT INTO rpm_email_state (email, rid, email1_sent, email1_sent_at_ca, message_id, email2_sent, email3_sent)
                           VALUES (?, ?, 1, ?, ?, 0, 0)
                           ON CONFLICT(email) DO UPDATE SET email1_sent=1, email1_sent_at_ca=COALESCE(email1_sent_at_ca, excluded.email1_sent_at_ca), message_id=COALESCE(message_id, excluded.message_id)""",
                        (em, rid, ca_str, rec.get("message_id")),
                    )
                else:
                    con.execute(
                        """INSERT INTO rpm_email_state (email, rid, email1_sent, email2_sent, email2_sent_at_ca, email2_message_id, email3_sent)
                           VALUES (?, ?, 1, 1, ?, ?, 0)
                           ON CONFLICT(email) DO UPDATE SET email2_sent=1, email2_sent_at_ca=COALESCE(email2_sent_at_ca, excluded.email2_sent_at_ca), email2_message_id=COALESCE(email2_message_id, excluded.email2_message_id)""",
                        (em, rid, ca_str, rec.get("message_id")),
                    )
                updated_state += 1

        for s in supps:
            em = (s.get("email") or "").strip().lower()
            if not em:
                continue
            exists = con.execute("SELECT 1 FROM suppressions WHERE kind='email' AND lower(value)=?", (em,)).fetchone()
            if not exists:
                sid = "vps_sup_" + hashlib.sha256(em.encode("utf-8")).hexdigest()[:12]
                con.execute(
                    "INSERT OR IGNORE INTO suppressions (id, kind, value, reason, source, created_at) VALUES (?, 'email', ?, ?, 'vps_reply_watcher', ?)",
                    (sid, em, s.get("reason") or "unsubscribe", s.get("ts") or now_iso),
                )
                added_supp += 1

        con.commit()
    finally:
        con.close()

    print(f"Sellbird DB synced | outbox_added={added_outbox} | state_upserted={updated_state} | suppressions_added={added_supp}")


if __name__ == "__main__":
    main()
