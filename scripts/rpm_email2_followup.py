#!/usr/bin/env python3
"""
Sellbird RPM Email 1 link generator & next-morning Email 2 follow-up sender.

Usage:
  1) Generate personalized Email 1 tracking links for doctors in a CSV:
     python3 scripts/rpm_email2_followup.py --generate-links --csv data/family_doctors_92845_with_email.csv --site billing

  2) Dry-run next-morning Email 2 queue (reads qualified readers >=45s or >=2 pages):
     python3 scripts/rpm_email2_followup.py --run --dry-run

  3) Send Email 2 via the authorized Gmail OAuth mailbox and mark it in the tracker:
     python3 scripts/rpm_email2_followup.py --run --send
"""

import argparse
import asyncio
import csv
import hashlib
import json
import pathlib
import sys
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import make_msgid
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import rpm_mail as mail

US_TZ = mail.CA
SELLBIRD_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_POSTAL = "12062 Valley View St, Ste 225B, Garden Grove, CA 92845-1781"
SMTP_MAILBOX_ID = "rikkei-info"
EG_ROOT = SELLBIRD_ROOT / "eglobaltelecare"
LEADS_MAP_PATH = SELLBIRD_ROOT / "data" / "rpm_email1_leads.json"
LEADS_CSV_OUT = SELLBIRD_ROOT / "data" / "rpm_email1_leads.csv"
ANALYTICS_URL = "https://eglobaltelecare.com/analytics/api.php"

SITE_META = {
    "billing": {
        "url": "https://billing.eglobaltelecare.com/",
        "topic": "chính sách tính phí RPM 2027 (CPT 99453–99470) và 14 quy tắc vượt audit Medicare",
        "pdf_url": "https://billing.eglobaltelecare.com/rpm-billing-2027-guide.pdf",
    },
    "california": {
        "url": "https://california.eglobaltelecare.com/",
        "topic": "bảng giá RPM tại California 2027 (Noridian JE, Medi-Cal, FQHC & CMIA)",
        "pdf_url": "https://california.eglobaltelecare.com/rpm-california-2027-guide.pdf",
    },
    "clinical": {
        "url": "https://clinical.eglobaltelecare.com/",
        "topic": "phác đồ lâm sàng RPM và phân tầng cảnh báo theo từng bệnh lý 2027",
        "pdf_url": "https://clinical.eglobaltelecare.com/rpm-clinical-protocols-2027.pdf",
    },
    "buyers": {
        "url": "https://buyers.eglobaltelecare.com/",
        "topic": "bảng chấm điểm lựa chọn nhà cung cấp RPM, bài toán chi phí & mẫu RFP 2027",
        "pdf_url": "https://buyers.eglobaltelecare.com/rpm-buyers-scorecard-rfp-2027.pdf",
    },
}


def make_rid(email: str) -> str:
    return "dr_" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:12]


def extract_doctor_name(row: dict) -> str:
    for key in ("contact_person", "doctor_name", "contact_name", "full_name", "name", "clinic_name", "company", "organization"):
        val = (row.get(key) or "").strip()
        if val:
            if val.lower().startswith("dr."):
                return val[3:].strip()
            return val
    email = extract_email(row)
    local = email.split("@", 1)[0].replace(".", " ").replace("_", " ").title() if email else ""
    return local or "Bác sĩ"


def extract_email(row: dict) -> str:
    for key in ("primary_email", "email", "work_email", "contact_email", "Email"):
        val = (row.get(key) or "").strip()
        if "@" in val:
            return val
    all_e = (row.get("all_emails") or "").strip()
    if "@" in all_e:
        return all_e.split(",")[0].strip()
    return ""


def pick_default_site(category: str, fallback: str) -> str:
    c = (category or "").lower()
    if any(w in c for w in ("billing", "revenue", "rcm")):
        return "billing"
    if any(w in c for w in ("fqhc", "community", "california", "home health")):
        return "california"
    if any(w in c for w in ("owner", "admin", "manager", "director", "mso", "ipa")):
        return "buyers"
    if any(w in c for w in ("doctor", "physician", "md", "do", "medical clinic", "family", "neurolog", "gastro", "cardio", "internist", "primary")):
        return "clinical"
    return fallback


def generate_links_from_paths(csv_paths: list[pathlib.Path], default_site: str) -> None:
    existing = json.loads(LEADS_MAP_PATH.read_text("utf-8")) if LEADS_MAP_PATH.exists() else {}
    added_or_updated = 0
    for csv_path in csv_paths:
        if not csv_path.exists():
            continue
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                email = extract_email(row)
                if not email:
                    continue
                rid = make_rid(email)
                name = extract_doctor_name(row)
                category = (row.get("category") or "").strip()
                phone = (row.get("phone") or "").strip()
                site = pick_default_site(category, default_site)
                existing[rid] = {
                    "rid": rid,
                    "name": name,
                    "email": email.lower(),
                    "category": category,
                    "phone": phone,
                    "source_csv": csv_path.name,
                    "default_site": site,
                    "email1_link": f"{SITE_META[site]['url']}?rid={rid}",
                    "billing_link": f"{SITE_META['billing']['url']}?rid={rid}",
                    "california_link": f"{SITE_META['california']['url']}?rid={rid}",
                    "clinical_link": f"{SITE_META['clinical']['url']}?rid={rid}",
                    "buyers_link": f"{SITE_META['buyers']['url']}?rid={rid}",
                }
                added_or_updated += 1

    LEADS_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEADS_MAP_PATH.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")

    cols = ["rid", "name", "email", "category", "phone", "source_csv", "default_site", "email1_link", "billing_link", "california_link", "clinical_link", "buyers_link"]
    with LEADS_CSV_OUT.open("w", encoding="utf-8", newline="") as out_fh:
        w = csv.DictWriter(out_fh, fieldnames=cols)
        w.writeheader()
        for rec in existing.values():
            w.writerow({k: rec.get(k, "") for k in cols})

    print(f"Processed {added_or_updated} rows -> {len(existing)} unique recipients saved to {LEADS_MAP_PATH} and {LEADS_CSV_OUT}")


def generate_links(csv_path: pathlib.Path, site: str) -> None:
    generate_links_from_paths([csv_path], site)


def build_email2_body(name: str, topic: str, pdf_url: str, *, immediate: bool = False) -> str:
    when = "" if immediate else " hôm qua"
    return (
        f"Chào Dr. {name},\n\n"
        f"Tôi gửi bản PDF của tài liệu về {topic} mà bác sĩ đã xem{when}.\n"
        f"Bản này có thể lưu lại để đội billing hoặc practice manager tham khảo.\n\n"
        f"Tải PDF tại đây: {pdf_url}\n\n"
        f"A resource by EGlobalTelcare\n"
    )


def build_email3_revisit_body(name: str, site: str) -> tuple[str, str]:
    meta = SITE_META[site]
    if site == "billing":
        subject = "Quick follow-up: CY2027 RPM billing & 14-rule audit guide"
        focus = "the CY2027 CPT 99454/99445 billing adjustments and the 14-rule pre-claim audit workflow"
    elif site == "california":
        subject = "Quick follow-up: California 2027 RPM & Noridian JE rates"
        focus = "California Noridian JE locality lookups, Medi-Cal, and FQHC RPM workflows"
    elif site == "buyers":
        subject = "Quick follow-up: 2027 RPM vendor scorecard"
        focus = "the 2027 RPM vendor evaluation scorecard and RFP checklist"
    else:
        subject = "Quick follow-up: RPM clinical triage workflows"
        focus = "the Green/Amber/Red escalation protocols and clinical triage workflow"
    body = (
        f"Hi {name},\n\n"
        f"I noticed your team spent additional time reviewing {focus} after we shared the PDF guide:\n"
        f"{meta['pdf_url']}\n\n"
        f"If it would help, I would be glad to share a brief 10-minute walkthrough covering the "
        f"14-rule billing audit checks and CPT 99454 + 99445 workflow for your practice. "
        f"Just reply \"yes\" if you would like two time options.\n\n"
        f"A resource by EGlobalTelcare\n"
    )
    return subject, body


def load_smtp_sender():
    from sellbird.config import load_config, load_env
    from sellbird.mailboxes import build_provider
    from sellbird.secrets import SecretStore

    cfg = load_config(str(SELLBIRD_ROOT / "sellbird.local.yaml"))
    cfg.channels.email.signature.logo = ""
    sb_env = load_env()
    db_path = SELLBIRD_ROOT / "data" / "sellbird.db"
    with mail.connect_db(db_path, write=False) as db:
        mb_row = db.execute("SELECT * FROM mailboxes WHERE id=?", (SMTP_MAILBOX_ID,)).fetchone()
        if not mb_row:
            raise SystemExit(f"SMTP mailbox '{SMTP_MAILBOX_ID}' not found in sellbird.db")
        mb = dict(mb_row)
    prov = build_provider(mb, config=cfg, env=sb_env, secrets=SecretStore())
    if not prov or not prov.is_configured():
        raise SystemExit(f"SMTP mailbox '{SMTP_MAILBOX_ID}' is not configured.")
    postal = (mail.settings(SELLBIRD_ROOT / ".env").get("RPM_POSTAL_ADDRESS") or cfg.compliance.postal_address or DEFAULT_POSTAL).strip()
    return prov, mb["address"], postal


def send_via_smtp(provider, to_email: str, subject: str, body: str) -> str:
    headers = (
        ("Reply-To", mail.REPLY_TO),
        ("List-Unsubscribe", f"<mailto:{mail.REPLY_TO}?subject=unsubscribe>"),
    )
    res = asyncio.run(provider.send_email(to_email, subject, body, headers=headers))
    if not res.ok or not res.message_id:
        raise RuntimeError(res.error or "SMTP send failed")
    return res.message_id


def tracker_request(tracker_url: str, admin_key: str, method: str, path: str, body: dict | None = None) -> dict:
    if urlsplit(tracker_url).netloc != "sellbird-rpm-tracker.eglobaltelecare.workers.dev" or not tracker_url.startswith("https://"):
        raise ValueError("Unexpected RPM tracker host")
    headers = {"User-Agent": "Mozilla/5.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(tracker_url.rstrip("/") + path, data=data, headers=headers, method=method)
    req.add_unredirected_header("Authorization", f"Bearer {admin_key}")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def analytics_request(key, **query):
    request = urllib.request.Request(ANALYTICS_URL + "?" + urlencode(query),
                                    headers={"User-Agent": "Mozilla/5.0"})
    request.add_unredirected_header("X-Analytics-Key", key)
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.load(response)
    if result.get("ok") is not True or not isinstance(result.get("recent_sessions"), list):
        raise ValueError("Unexpected analytics response")
    return result


def is_us_morning_window(now_ca: datetime) -> bool:
    now_ca = now_ca.astimezone(US_TZ)
    return 8 * 60 <= 60 * now_ca.hour + now_ca.minute <= 10 * 60 + 29


def check_time_status() -> None:
    now_local = datetime.now().astimezone()
    now_ca = datetime.now(US_TZ)
    in_win = is_us_morning_window(now_ca)
    print(f"VPS / Local time     : {now_local.strftime('%Y-%m-%d %H:%M:%S %Z%z')}")
    print(f"California time (US) : {now_ca.strftime('%Y-%m-%d %H:%M:%S %Z (%z)')}")
    print(f"US morning send window (08:00-10:29 America/Los_Angeles): {'OPEN' if in_win else 'CLOSED'}")


def _parse_ca_timestamp(ts_ca: str | None) -> datetime | None:
    if not ts_ca or not isinstance(ts_ca, str):
        return None
    raw = ts_ca.strip()
    tz_offsets = {"PST": timezone(timedelta(hours=-8)), "PDT": timezone(timedelta(hours=-7))}
    for abbr, tz in tz_offsets.items():
        if raw.endswith(f" {abbr}"):
            try:
                return datetime.strptime(raw[: -len(abbr) - 1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
            except ValueError:
                return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=US_TZ)


def revisit_after_email2(events, email2_sent_at_ca: str | None) -> dict | None:
    """Return latest qualifying revisit event strictly after email2_sent_at_ca, or None."""
    sent_at = _parse_ca_timestamp(email2_sent_at_ca)
    if sent_at is None or not isinstance(events, list):
        return None
    if any(str(row.get("action") or row.get("last_action", "")).startswith("submit_form:") for row in events):
        return None
    revisits = []
    for row in events:
        if row.get("site") not in SITE_META:
            continue
        event_dt = _parse_ca_timestamp(row.get("ts_ca"))
        if event_dt is not None and event_dt > sent_at:
            revisits.append((event_dt, row))
    if not revisits:
        return None
    latest_dt, best = max(revisits, key=lambda item: (item[0], int(item[1].get("read_seconds") or 0)))
    return {
        "site": best["site"],
        "epoch": int(best.get("epoch") or latest_dt.timestamp()),
        "ts_ca": best.get("ts_ca"),
    }


def followup_site(sessions, events, now_ca, *, immediate=False, lookback_days=3):
    if any(str(row.get("action") or row.get("last_action", "")).startswith("submit_form:")
           for row in [*sessions, *events]):
        return None
    relevant = [row for row in sessions if row.get("site") in SITE_META]
    try:
        dates = [date.fromisoformat(row["date_ca"]) for row in relevant]
    except (KeyError, TypeError, ValueError):
        return None
    today = now_ca.astimezone(US_TZ).date()
    if immediate:
        eligible = [(row, d) for row, d in zip(relevant, dates) if d == today]
    else:
        cutoff = today - timedelta(days=max(1, lookback_days))
        eligible = [(row, d) for row, d in zip(relevant, dates) if cutoff <= d <= today]
    if not eligible:
        return None
    relevant = [row for row, _ in eligible]
    observed = {row["site"] for row in relevant}
    for row in relevant:
        sites = row.get("sites_visited")
        if isinstance(sites, list):
            observed.update(str(site) for site in sites if str(site) in SITE_META)
    best = max(relevant, key=lambda row: (int(row.get("read_seconds") or 0), int(row.get("epoch") or 0)))
    if len(observed) >= 2 or int(best.get("read_seconds") or 0) >= 45:
        return best["site"]
    return None


def sync_tracker(db, env, rid):
    try:
        result = tracker_request(env["TRACKER_URL"], env["TRACKER_ADMIN_KEY"], "POST", "/mark-sent", {"rid": rid})
        if result.get("ok") is not True:
            return False
    except HTTPError as error:
        # Analytics-only readers need not have a corresponding Worker key.
        if error.code != 404:
            return False
        try:
            if json.load(error).get("error") != "Not found":
                return False
        except (TypeError, ValueError):
            return False
    except OSError:
        return False
    with db:
        db.execute("UPDATE rpm_email_state SET email2_tracker_synced=1 WHERE rid=?", (rid,))
    return True


def run_followup(
    send: bool,
    *,
    immediate: bool = False,
    provider_name: str = "smtp",
    lookback_days: int = 3,
    include_revisits: bool = False,
) -> None:
    now_ca = datetime.now(US_TZ)
    if send and not immediate and not is_us_morning_window(now_ca):
        raise SystemExit("Outside the California morning window; 0 sent.")
    eg_env = mail.settings(EG_ROOT / ".env")
    if send:
        if not eg_env.get("ANALYTICS_PASSWORD"):
            raise SystemExit("ANALYTICS_PASSWORD is required to read the analytics API.")
        if provider_name == "gmail" and not all(eg_env.get(key) for key in ("TRACKER_URL", "TRACKER_ADMIN_KEY")):
            raise SystemExit("Live Gmail Email 2 requires the analytics and tracker settings.")
    key = eg_env.get("ANALYTICS_PASSWORD")
    if not key:
        raise SystemExit("ANALYTICS_PASSWORD is required to read the analytics API.")

    recent = analytics_request(key, only_rid=1, days=30)["recent_sessions"]
    db_path = SELLBIRD_ROOT / "data" / "sellbird.db"
    with mail.connect_db(db_path, write=send) as db:
        if not mail.has_table(db, "rpm_email_state"):
            print(f"Dry-run: Analytics returned {len(recent)} sessions; no recorded Email 1 sends; 0 eligible.")
            return
        if send and mail.workspace_paused(db):
            raise SystemExit("Sellbird sending is paused; 0 sent.")
        provider = sender = postal = None
        if send:
            if provider_name == "smtp":
                provider, sender, postal = load_smtp_sender()
            else:
                provider, sender, postal = mail.gmail_details(SELLBIRD_ROOT, mail.settings(SELLBIRD_ROOT / ".env"))
            if all(eg_env.get(k) for k in ("TRACKER_URL", "TRACKER_ADMIN_KEY")):
                for row in db.execute("SELECT rid FROM rpm_email_state WHERE email2_sent=1 AND email2_tracker_synced=0").fetchall():
                    sync_tracker(db, eg_env, row["rid"])
        pending = db.execute("""SELECT * FROM rpm_email_state WHERE email1_sent=1
                             AND email2_sent=0 AND email2_message_id IS NULL""").fetchall()
        cols = {r["name"] for r in db.execute("PRAGMA table_info(rpm_email_state)").fetchall()}
        revisit_sql = (
            "SELECT * FROM rpm_email_state WHERE email1_sent=1 AND email2_sent=1 AND email3_sent=0"
            if "email3_sent" in cols
            else "SELECT * FROM rpm_email_state WHERE email1_sent=1 AND email2_sent=1"
        )
        revisit_candidates = db.execute(revisit_sql).fetchall()
        if not pending and not revisit_candidates:
            print(f"Analytics returned {len(recent)} sessions; 0 eligible for Email 2.")
            return

        lead_map = json.loads(LEADS_MAP_PATH.read_text("utf-8"))
        by_rid = defaultdict(list)
        for row in recent:
            by_rid[row.get("rid")].append(row)
        revisits = 0
        revisit_sent = 0
        for record in revisit_candidates:
            rid, email = record["rid"], record["email"]
            lead = lead_map.get(rid)
            if not lead or lead["email"].strip().lower() != email or not mail.recipient_ready(db, email, first=False):
                continue
            if not by_rid[rid] and len(recent) < 100:
                continue
            detail = analytics_request(key, rid=rid, days=30)
            revisit = revisit_after_email2(detail.get("events"), record["email2_sent_at_ca"])
            if not revisit:
                continue
            revisits += 1
            best_revisit_site = revisit["site"]
            max_read = max((int(r.get("read_seconds") or 0) for r in detail.get("recent_sessions", []) if r.get("rid") == rid), default=0)
            print(f"  [REVISIT] {email} | {rid} | site={best_revisit_site} | max_read={max_read}s | ts={revisit.get('ts_ca')}")
            if send:
                mail.record_revisit(db, rid, revisit["epoch"])
                if include_revisits and "email3_sent" in cols and not record["email3_message_id"]:
                    name = " ".join((lead.get("name") or "").split()) or "there"
                    subj3, body3 = build_email3_revisit_body(name, best_revisit_site)
                    body3 += f"\n{postal}\nReply \"unsubscribe\" to opt out of future emails."
                    pending_id = make_msgid(domain=sender.partition("@")[2])
                    if mail.claim(db, email, rid, 3, pending_id):
                        if provider_name == "smtp":
                            receipt3 = send_via_smtp(provider, email, subj3, body3)
                        else:
                            msg3 = mail.build_message(sender, email, subj3, body3)
                            receipt3 = mail.send_gmail(provider, msg3)
                        mail.record_sent(db, email, 3, datetime.now(US_TZ), receipt3)
                        revisit_sent += 1
                        print(f"  [SENT EMAIL 3] {provider_name} -> {email} | site={best_revisit_site}")
        if not pending:
            print(
                f"Analytics returned {len(recent)} sessions; 0 eligible for Email 2; "
                f"post-Email-2 revisits: {revisits} (sent Email 3: {revisit_sent})."
            )
            return
        eligible = sent = 0
        for record in pending:
            rid, email = record["rid"], record["email"]
            lead = lead_map.get(rid)
            if not lead or lead["email"].strip().lower() != email or not mail.recipient_ready(db, email, first=False):
                continue
            if not by_rid[rid] and len(recent) < 100:
                continue
            first_sent = datetime.fromisoformat(record["email1_sent_at_ca"]).timestamp()
            detail = analytics_request(key, rid=rid, days=30)
            events = detail.get("events")
            if not isinstance(events, list):
                continue
            sessions = [row for row in detail["recent_sessions"]
                        if row.get("rid") == rid and (row.get("epoch") or 0) >= first_sent]
            site = followup_site(sessions, events, now_ca, immediate=immediate, lookback_days=lookback_days)
            if not site:
                continue
            eligible += 1
            print(f"  [EMAIL 2 ELIGIBLE] {email} | {rid} | site={site}")
            if not send:
                continue
            now = datetime.now(US_TZ)
            if not immediate and not is_us_morning_window(now):
                break
            if not mail.recipient_ready(db, email, first=False):
                continue
            meta = SITE_META[site]
            name = " ".join((lead.get("name") or "").split()) or "quý bác sĩ"
            body = build_email2_body(name, meta["topic"], meta["pdf_url"], immediate=immediate)
            body += f"\n{postal}\nTrả lời “unsubscribe” để ngừng nhận thư."
            msg = mail.build_message(sender, email, "Bản PDF tài liệu RPM — EGlobalTelcare", body)
            if not mail.claim(db, email, rid, 2, msg["Message-ID"]):
                continue
            try:
                if provider_name == "smtp":
                    receipt = send_via_smtp(provider, email, msg["Subject"], body)
                else:
                    receipt = mail.send_gmail(provider, msg)
            except (OSError, RuntimeError):
                raise SystemExit(f"{provider_name} did not confirm delivery. Claim retained; reconcile Message-ID before retrying.") from None
            mail.record_sent(db, email, 2, datetime.now(US_TZ), receipt)
            sent += 1
            if all(eg_env.get(k) for k in ("TRACKER_URL", "TRACKER_ADMIN_KEY")):
                if not sync_tracker(db, eg_env, rid):
                    print("Tracker acknowledgment pending; delivery will not be retried.")
    print(
        f"Provider={provider_name} | lookback_days={lookback_days} | "
        f"Email 2 eligible: {eligible}; sent: {sent}; "
        f"post-Email-2 revisits: {revisits} (sent Email 3: {revisit_sent})."
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate-links", action="store_true")
    ap.add_argument("--generate-links-all", action="store_true")
    ap.add_argument("--csv", type=pathlib.Path)
    ap.add_argument("--site", choices=list(SITE_META.keys()), default="billing")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--provider", choices=["smtp", "gmail"], default="smtp")
    ap.add_argument("--lookback-days", type=int, default=3)
    ap.add_argument("--include-revisits", action="store_true", help="Send concise English Email 3 to post-Email-2 hot revisiters")
    ap.add_argument("--immediate", action="store_true", help="Send after qualifying activity today rather than the next morning")
    ap.add_argument("--ignore-window", action="store_true", help="Legacy preview option; live Email 2 stays in the morning window")
    ap.add_argument("--check-time", action="store_true")
    args = ap.parse_args()

    if args.check_time:
        check_time_status()
    if args.generate_links_all:
        csvs = sorted(
            p for p in (SELLBIRD_ROOT / "data").glob("*.csv")
            if p.name != "rpm_email1_leads.csv"
        )
        generate_links_from_paths(csvs, args.site)
    if args.generate_links:
        if not args.csv:
            ap.error("--csv is required with --generate-links")
        generate_links(args.csv, args.site)
    if args.run:
        if args.send and not args.dry_run and args.ignore_window:
            ap.error("live Email 2 must respect the California morning window")
        run_followup(
            send=bool(args.send and not args.dry_run),
            immediate=args.immediate,
            provider_name=args.provider,
            lookback_days=args.lookback_days,
            include_revisits=args.include_revisits,
        )


if __name__ == "__main__":
    main()
