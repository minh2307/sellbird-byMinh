#!/usr/bin/env python3
"""4-layer deliverability verifier & balanced 100+100 Monday batch builder (Python 3.10 stdlib).

Layers:
  1. Syntax, doubled-TLD typo, role-address & non-clinic junk filter
  2. Live DNS MX lookup via `dig` (cached per domain; rejects missing or null MX `.`)
  3. Live SMTP RCPT TO probe on port 25 (HELO server.cdha.ai -> MAIL FROM:<> -> RCPT TO)
     - 250/251 -> verified_smtp_250 (highest priority)
     - 550/551/552/553/554 -> REJECTED (smtp_5xx_undeliverable)
     - 4xx/timeout/refused -> mx_valid_unprobed (fallback after all 250s)
  4. Balanced interleaved assignment:
     - Batch A (100 leads) -> info@rikkeiportal.io.vn (Brevo SMTP)
     - Batch B (100 leads) -> work2307.contact@gmail.com (Gmail OAuth)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import pathlib
import re
import smtplib
import socket
import subprocess
import threading
from collections import Counter
from datetime import datetime, timezone

BASE = pathlib.Path(__file__).resolve().parent
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,10}$")
BAD_LOCAL_RE = re.compile(
    r"^(privacy|directoryupdate|noreply|no-reply|donotreply|abuse|postmaster|legal|compliance|hr|jobs|careers|billing-noreply|webmaster|unsubscribe|dpo|security)@",
    re.I,
)
BAD_TEXT_RE = re.compile(
    r"\banimal\b|\bpet\b|\bvet(?:erinary)?\b|medspa|med spa|speech-language|\bslp\b|cosmetic|laser|aesthetic|body piercing|chiro|dental|dentist|orthodont|acupuncture|massage|salon|\bspa\b|optometr|eyecare|apartment|real estate|insurance agency|\bpark\b|school|church|restaurant|bakery|barber|fitness|gym\b",
    re.I,
)
# Skip aggressive SMTP probes on major consumer/cloud catch-all/greylist blocks only if needed?
# We probe with short 4s timeout so Gmail/Google/M365 either answer 250/550 or fall back to mx_valid_unprobed cleanly.

DEFAULT_POSTAL = "12062 Valley View St, Ste 225B, Garden Grove, CA 92845-1781"
REPLY_TO = "minh23923@gmail.com"
HELO_HOST = "server.cdha.ai"

COPY_BY_SITE = {
    "billing": {
        "label": "Billing & CPT 2027",
        "subject": "2027 RPM CPT billing sheet",
        "intro": (
            "With CMS finalizing the CY2027 national adjustment for RPM device codes "
            "99454 and 99445 (-21.1%, $52.11 to $41.11), several billing teams are "
            "reviewing 2-15 day cohort rules and 99470 interactive time before submitting 2027 claims."
        ),
        "ask": "Would you like me to send over our 1-page CY2027 RPM billing & 14-rule audit checklist PDF?",
    },
    "california": {
        "label": "California / Home Health",
        "subject": "California 2027 RPM rate brief",
        "intro": (
            "California clinics and home care teams under Noridian JE and Medi-Cal have "
            "different locality adjustments heading into CY2027 alongside the national device-code "
            "update (CPT 99454/99445 down about 21.1%)."
        ),
        "ask": "Want me to send the 1-page California 2027 RPM locality & Medi-Cal overview PDF?",
    },
    "clinical": {
        "label": "Clinical / Primary Care",
        "subject": "home bp triage workflow",
        "intro": (
            "Practices tracking home blood pressure often run into alert fatigue unless "
            "medical assistants sort routine readings before physician review."
        ),
        "ask": "Would it be helpful if I sent over a 1-page Green, Amber, and Red home BP escalation protocol PDF?",
    },
    "buyers": {
        "label": "Leadership / Vendor Eval",
        "subject": "2027 RPM vendor scorecard",
        "intro": (
            "Clinic leaders evaluating RPM heading into CY2027 are comparing vendors on "
            "audit-ready time tracking, 2-15 day cohort reporting, and staff workload."
        ),
        "ask": "Would you like me to send our 1-page 2027 RPM vendor evaluation scorecard PDF?",
    },
}


def load_env(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, _, v = s.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def make_rid(email: str) -> str:
    return "dr_" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:12]


def pick_site(row: dict) -> str:
    text = " ".join(str(row.get(k) or "") for k in ("category", "title", "company", "name")).lower()
    if any(w in text for w in ("billing", "revenue", "rcm", "coder", "cpt")):
        return "billing"
    if any(w in text for w in ("home health", "homecare", "home care", "hospice", "fqhc", "community", "california", "assisted living", "nursing home", "senior living", "palliative")):
        return "california"
    if any(w in text for w in ("director", "admin", "manager", "owner", "ceo", "mso", "ipa", "group", "system", "network")):
        return "buyers"
    return "clinical"


def build_greeting(row: dict) -> str:
    for key in ("contact_person", "first_name"):
        val = (row.get(key) or "").strip()
        if val:
            first = val.removeprefix("Dr.").removeprefix("dr.").strip().split()[0]
            if first and first.isalpha() and len(first) >= 2:
                return f"Hi {first},"
    return "Hi team,"


def build_email_body(row: dict, site: str, postal: str) -> str:
    c = COPY_BY_SITE[site]
    greeting = build_greeting(row)
    return (
        f"{greeting}\n\n"
        f"{c['intro']}\n\n"
        f"{c['ask']}\n\n"
        f"EGlobalTelcare | {postal}\n"
        f'Reply "unsubscribe" to opt out of future emails.'
    )


def static_filter(row: dict) -> tuple[bool, str]:
    em = (row.get("email") or "").strip().lower()
    if not em or " " in em or not EMAIL_RE.match(em):
        return False, "invalid_syntax"
    parts = em.split("@", 1)[1].split(".")
    if len(parts) >= 2 and parts[-1] == parts[-2]:
        return False, "doubled_tld_typo"
    if BAD_LOCAL_RE.match(em):
        return False, "role_or_system_address"
    blob = " ".join(str(row.get(k) or "") for k in ("name", "company", "category", "title"))
    if BAD_TEXT_RE.search(blob) or BAD_TEXT_RE.search(em.split("@", 1)[0]):
        return False, "non_clinic_junk"
    return True, "ok"


_mx_cache: dict[str, list[str]] = {}
_mx_lock = threading.Lock()


def lookup_mx(domain: str) -> list[str]:
    with _mx_lock:
        if domain in _mx_cache:
            return _mx_cache[domain]
    hosts: list[tuple[int, str]] = []
    try:
        proc = subprocess.run(
            ["dig", "+short", "+time=3", "+tries=2", "MX", domain],
            capture_output=True,
            text=True,
            timeout=8,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            pieces = line.split()
            if len(pieces) == 2:
                try:
                    pref = int(pieces[0])
                except ValueError:
                    continue
                mx_host = pieces[1].rstrip(".").lower()
                if mx_host and mx_host != ".":
                    hosts.append((pref, mx_host))
    except Exception:
        hosts = []
    hosts.sort(key=lambda x: x[0])
    result = [h for _, h in hosts]
    with _mx_lock:
        _mx_cache[domain] = result
    return result


def smtp_probe(email: str, mx_hosts: list[str], timeout: float = 4.0) -> tuple[str, str]:
    """Return (status, detail) where status in:
       verified_smtp_250 | smtp_5xx_undeliverable | mx_valid_unprobed
    """
    if not mx_hosts:
        return "no_mx", "No valid MX records"
    last_detail = ""
    for host in mx_hosts[:2]:
        try:
            with smtplib.SMTP(host=host, port=25, timeout=timeout) as s:
                code_ehlo, _ = s.ehlo(HELO_HOST)
                if code_ehlo >= 400:
                    s.helo(HELO_HOST)
                code_mf, msg_mf = s.mail("")
                if code_mf >= 500:
                    last_detail = f"{host} MAIL FROM {code_mf}: {msg_mf.decode('utf-8', 'ignore')[:80]}"
                    continue
                code_rcpt, msg_rcpt = s.rcpt(email)
                msg_str = msg_rcpt.decode("utf-8", "ignore").replace("\n", " ").strip()[:100]
                if code_rcpt in (250, 251):
                    return "verified_smtp_250", f"{host} -> {code_rcpt} OK"
                if code_rcpt in (550, 551, 552, 553, 554):
                    return "smtp_5xx_undeliverable", f"{host} -> {code_rcpt} {msg_str}"
                last_detail = f"{host} -> {code_rcpt} {msg_str}"
                return "mx_valid_unprobed", last_detail
        except (socket.timeout, TimeoutError):
            last_detail = f"{host} -> timeout"
        except smtplib.SMTPResponseException as e:
            msg_str = str(e.smtp_error)[:100]
            if e.smtp_code in (550, 551, 552, 553, 554):
                return "smtp_5xx_undeliverable", f"{host} -> {e.smtp_code} {msg_str}"
            last_detail = f"{host} -> {e.smtp_code} {msg_str}"
        except Exception as e:
            last_detail = f"{host} -> {type(e).__name__}: {str(e)[:60]}"
    return "mx_valid_unprobed", last_detail or f"MX={mx_hosts[0]}"


def verify_one(row: dict, probe_smtp: bool) -> dict:
    em = row["email"].strip().lower()
    domain = em.split("@", 1)[1]
    mx_hosts = lookup_mx(domain)
    if not mx_hosts:
        return {**row, "verify_status": "no_mx", "verify_detail": f"No MX record for {domain}", "mx_host": ""}
    if not probe_smtp:
        return {**row, "verify_status": "mx_valid_unprobed", "verify_detail": f"MX={mx_hosts[0]}", "mx_host": mx_hosts[0]}
    status, detail = smtp_probe(em, mx_hosts)
    return {**row, "verify_status": status, "verify_detail": detail, "mx_host": mx_hosts[0]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", type=pathlib.Path, default=BASE / "candidates.csv")
    ap.add_argument("--per-mailbox", type=int, default=100)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--no-smtp-probe", action="store_true")
    args = ap.parse_args()

    env = load_env(BASE / ".env")
    postal = env.get("RPM_POSTAL_ADDRESS") or DEFAULT_POSTAL

    with args.candidates.open("r", encoding="utf-8-sig", newline="") as f:
        raw_rows = list(csv.DictReader(f))

    seen: set[str] = set()
    to_verify: list[dict] = []
    rejected: list[dict] = []

    for r in raw_rows:
        em = (r.get("email") or r.get("primary_email") or "").strip().lower()
        row = {
            "email": em,
            "name": (r.get("name") or r.get("company") or "").strip(),
            "contact_person": (r.get("contact_person") or r.get("first_name") or "").strip(),
            "category": (r.get("category") or r.get("title") or "").strip(),
            "phone": (r.get("phone") or "").strip(),
            "zip_code": (r.get("zip_code") or "").strip(),
            "source": (r.get("source") or "sellbird.db").strip(),
        }
        if not em or em in seen:
            continue
        seen.add(em)
        ok, reason = static_filter(row)
        if not ok:
            rejected.append({
                "email": em,
                "name": row["name"],
                "category": row["category"],
                "reason": reason,
                "detail": f"Filtered by static check ({reason})",
            })
            continue
        to_verify.append(row)

    print(f"Loaded {len(seen)} unique candidates | static_rejected={len(rejected)} | checking DNS MX + SMTP port 25 on {len(to_verify)} leads...")

    verified_250: list[dict] = []
    mx_fallback: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(verify_one, row, not args.no_smtp_probe) for row in to_verify]
        for fut in concurrent.futures.as_completed(futures):
            res = fut.result()
            st = res["verify_status"]
            if st == "verified_smtp_250":
                verified_250.append(res)
            elif st == "mx_valid_unprobed":
                mx_fallback.append(res)
            else:
                rejected.append({
                    "email": res["email"],
                    "name": res["name"],
                    "category": res["category"],
                    "reason": st,
                    "detail": res["verify_detail"],
                })

    # Prioritize verified SMTP 250 first, then clean MX-valid leads; keep deterministic order
    verified_250.sort(key=lambda r: (0 if r["source"] == "clean_clinic_leads_perm1.csv" else 1, r["email"]))
    mx_fallback.sort(key=lambda r: (0 if r["source"] == "clean_clinic_leads_perm1.csv" else 1, r["email"]))

    target_total = args.per_mailbox * 2
    deliverable = verified_250 + mx_fallback

    # Group by site for balanced interleaving across both mailboxes
    by_site: dict[str, list[dict]] = {k: [] for k in COPY_BY_SITE}
    for r in deliverable:
        s = pick_site(r)
        r["site"] = s
        by_site[s].append(r)

    interleaved: list[dict] = []
    site_order = ["clinical", "billing", "california", "buyers"]
    while len(interleaved) < min(target_total, len(deliverable)):
        added = False
        for s in site_order:
            if by_site[s] and len(interleaved) < target_total:
                interleaved.append(by_site[s].pop(0))
                added = True
        if not added:
            break

    batch_a = []  # info@rikkeiportal.io.vn (Brevo SMTP)
    batch_b = []  # work2307.contact@gmail.com (Gmail OAuth)
    for idx, r in enumerate(interleaved):
        rid = make_rid(r["email"])
        site = r["site"]
        copy = COPY_BY_SITE[site]
        item = {
            "email": r["email"],
            "rid": rid,
            "name": r["name"],
            "contact_person": r["contact_person"],
            "category": r["category"],
            "site": site,
            "topic_label": copy["label"],
            "subject": copy["subject"],
            "body": build_email_body(r, site, postal),
            "verify_status": r["verify_status"],
            "verify_detail": r["verify_detail"],
            "mx_host": r["mx_host"],
            "status": "queued",
            "sent_at": None,
            "message_id": None,
            "error": None,
        }
        if idx % 2 == 0 and len(batch_a) < args.per_mailbox:
            item["mailbox"] = "info@rikkeiportal.io.vn"
            item["provider"] = "smtp"
            batch_a.append(item)
        elif len(batch_b) < args.per_mailbox:
            item["mailbox"] = "work2307.contact@gmail.com"
            item["provider"] = "gmail"
            batch_b.append(item)
        elif len(batch_a) < args.per_mailbox:
            item["mailbox"] = "info@rikkeiportal.io.vn"
            item["provider"] = "smtp"
            batch_a.append(item)

    reason_counts = dict(Counter(r["reason"] for r in rejected))
    now_iso = datetime.now(timezone.utc).isoformat()

    batch_payload = {
        "generated_at": now_iso,
        "status": "DEMO_READY_NOT_SENT",
        "batch_a_smtp": batch_a,
        "batch_b_gmail": batch_b,
    }
    (BASE / "batch_monday_200.json").write_text(json.dumps(batch_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    (BASE / "rejected_emails.json").write_text(json.dumps(rejected, indent=2, ensure_ascii=False), encoding="utf-8")

    with (BASE / "rejected_emails.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["email", "name", "category", "reason", "detail"])
        w.writeheader()
        w.writerows(rejected)

    demos = []
    for site_key in site_order:
        sample = next((x for x in (batch_a + batch_b) if x["site"] == site_key), None)
        c = COPY_BY_SITE[site_key]
        demos.append({
            "site": site_key,
            "label": c["label"],
            "subject": c["subject"],
            "reply_to": REPLY_TO,
            "body": sample["body"] if sample else build_email_body({}, site_key, postal),
            "count": sum(1 for x in (batch_a + batch_b) if x["site"] == site_key),
            "sample_recipient": sample["email"] if sample else "",
            "sample_mailbox": sample["mailbox"] if sample else "info@rikkeiportal.io.vn",
        })

    def compact_item(x: dict) -> dict:
        return {
            "email": x["email"],
            "rid": x["rid"],
            "name": x["name"],
            "category": x["category"],
            "site": x["site"],
            "topic_label": x["topic_label"],
            "mailbox": x["mailbox"],
            "provider": x["provider"],
            "verify_status": x["verify_status"],
            "verify_detail": x["verify_detail"],
            "mx_host": x["mx_host"],
            "status": x["status"],
            "sent_at": x["sent_at"],
            "error": x["error"],
        }

    demo_payload = {
        "updated_at": now_iso,
        "status": "DEMO_READY_NOT_SENT",
        "scheduled_label": "Thứ 2 (8:00 AM California / 23:00 VN) — Chờ duyệt gửi",
        "summary": {
            "total_candidates": len(seen),
            "verified_smtp_250": len(verified_250),
            "mx_valid_unprobed": len(mx_fallback),
            "total_deliverable": len(deliverable),
            "rejected_count": len(rejected),
            "rejected_reasons": reason_counts,
            "batch_a_total": len(batch_a),
            "batch_b_total": len(batch_b),
            "batch_a_sent": 0,
            "batch_b_sent": 0,
            "total_queued": len(batch_a) + len(batch_b),
            "total_sent": 0,
            "total_failed": 0,
        },
        "demos": demos,
        "batch_a_smtp": [compact_item(x) for x in batch_a],
        "batch_b_gmail": [compact_item(x) for x in batch_b],
        "rejected": rejected,
    }
    (BASE / "campaign_demo.json").write_text(json.dumps(demo_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    private_mirror = pathlib.Path("/home/minhnguyen/web/eglobaltelecare.com/private/campaign_demo.json")
    if private_mirror.parent.is_dir():
        private_mirror.write_text(json.dumps(demo_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print("=== VERIFICATION SUMMARY ===")
    print(f"Total unique candidates : {len(seen)}")
    print(f"Verified SMTP 250       : {len(verified_250)}")
    print(f"MX valid (greylist/t/o) : {len(mx_fallback)}")
    print(f"Rejected (total)        : {len(rejected)} | reasons={reason_counts}")
    print(f"Batch A (SMTP info@)    : {len(batch_a)}")
    print(f"Batch B (Gmail work2307): {len(batch_b)}")
    print("Saved: batch_monday_200.json, rejected_emails.csv, rejected_emails.json, campaign_demo.json")


if __name__ == "__main__":
    main()
