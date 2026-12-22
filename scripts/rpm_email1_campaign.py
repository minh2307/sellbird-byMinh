#!/usr/bin/env python3
"""Preview or send the first EGlobalTelcare RPM campaign email."""

import argparse
from collections import Counter
from datetime import datetime, time
import json
from pathlib import Path
import random
import re
from time import sleep
from urllib.parse import urlencode, urlsplit

import rpm_mail as mail
from rpm_email2_followup import LEADS_MAP_PATH, SELLBIRD_ROOT, SITE_META

EXCLUDE = re.compile(r"piercing|dentist|dental|chiropract|veterinar|animal|hospice|assisted living|insurance|pharmac|physical therap|addiction|mental health|counsel|pediatric|children", re.I)
ROLES = {
    "buyers": re.compile(r"\b(owner|founder|mso|ipa|chief executive)\b", re.I),
    "billing": re.compile(r"\b(billing|practice manager|revenue cycle|rcm)\b", re.I),
    "california": re.compile(r"\b(home health|fqhc|community health|california)\b", re.I),
    "clinical": re.compile(r"\b(doctor|physician|medical clinic|medical group|medical center|primary care|internal medicine|hospital|nurse practitioner|family practice|cardiolog\w*|gastroenterolog\w*|endocrinolog\w*|nephrolog\w*)\b", re.I),
}


def lead_site(lead):
    tags = f"{lead.get('title', '')} {lead.get('category', '')}"
    return next((site for site, pattern in ROLES.items() if pattern.search(tags)), None)


def medical_lead(lead):
    return bool(lead_site(lead)) and not EXCLUDE.search(lead.get("category", ""))


def landing_link(lead):
    rid = lead["rid"]
    if not mail.RID.fullmatch(rid):
        raise ValueError("Invalid tracking ID in lead data")
    site = lead_site(lead) or lead.get("default_site")
    site = site if site in SITE_META else "clinical"
    expected = SITE_META[site]["url"] + "?" + urlencode({"rid": rid})
    existing = lead.get(f"{site}_link") or lead.get("email1_link")
    return existing if existing == expected else expected


def email1_copy(lead, postal):
    link = landing_link(lead)
    site = urlsplit(link).hostname.split(".")[0]
    name = " ".join(lead.get("name", "").split())
    greeting = f"Hi {name}," if name and "://" not in name and "@" not in name else "Hello,"
    subject, guide = {
        "clinical": ("A 2027 RPM workflow guide for your care team", "how to organize readings and escalations"),
        "california": ("2027 Medicare RPM rates for California practices", "how to check California rate estimates by ZIP code"),
        "billing": ("2027 Medicare RPM device codes for billing teams", "how to compare the two device codes and plan your billing"),
        "buyers": ("A 2027 RPM planning guide for practice leaders", "how to assess program costs and compare vendors"),
    }[site]
    return subject, (
        f"{greeting}\nThe 2027 national Medicare office rates for RPM device codes 99454 and 99445 "
        "are down about 21.1%. California rates vary by locality.\n"
        f"Our free EGlobalTelcare guide shows {guide}.\n"
        f"{link}\nEGlobalTelcare\n\n"
        f"Business outreach from EGlobalTelcare | {postal}\n"
        "Reply “unsubscribe” if you’d prefer no further emails."
    )


def in_email1_window(now):
    local = now.astimezone(mail.CA)
    return local.weekday() < 5 and time(8) <= local.time().replace(second=0, microsecond=0) <= time(16, 30)


def leads_from(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    leads, ids, rejected = {}, set(), 0
    for key, row in data.items():
        email = row["email"].strip().lower()
        rid = row["rid"]
        if rid in ids or email in leads:
            raise ValueError("Lead data contains a duplicate address or tracking ID")
        if key != rid or not mail.ADDRESS.fullmatch(email) or not mail.RID.fullmatch(rid):
            rejected += 1
            continue
        leads[email] = row
        ids.add(rid)
    return leads, rejected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    filtering = parser.add_mutually_exclusive_group()
    filtering.add_argument("--all", action="store_true", help="Include every source category in the preview")
    filtering.add_argument("--filter-medical", action="store_true", help="Only include relevant medical leads (default)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument("--send", action="store_true")
    parser.add_argument("--ignore-window", action="store_true", help="Manually override the California window for a one-email test")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--leads", type=Path, default=LEADS_MAP_PATH)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.send and args.all:
        parser.error("--all is for preview only")
    if args.send and args.ignore_window and args.limit != 1:
        parser.error("a live --ignore-window test requires --limit 1")

    env = mail.settings(SELLBIRD_ROOT / ".env")
    db_path = SELLBIRD_ROOT / "data/sellbird.db"
    leads, rejected = leads_from(args.leads)
    candidates = [(email, row) for email, row in leads.items() if args.all or medical_lead(row)]
    if rejected:
        print(f"Skipped {rejected} source rows with an invalid address or tracking ID.")
    if not args.send:
        preview = candidates[:args.limit]
        counts = Counter(urlsplit(landing_link(row)).hostname for _, row in preview)
        print(f"Dry-run: {len(preview)} / {len(candidates)} eligible by category; routes: {dict(counts)}; 0 sent.")
        for offset, (_, row) in enumerate(preview, 1):
            subject, _ = email1_copy(row, "")
            print(f"{offset}. {row.get('category', '')} | {subject}")
        return
    if not args.ignore_window and not in_email1_window(datetime.now(mail.CA)):
        raise SystemExit("Outside California business hours; 0 sent.")
    sent = 0
    with mail.connect_db(db_path, write=True) as db:
        if mail.workspace_paused(db):
            raise SystemExit("Sellbird sending is paused; 0 sent.")
        provider, sender, postal = mail.gmail_details(SELLBIRD_ROOT, env)
        for email, row in candidates:
            if sent >= (args.limit or 10):
                break
            if not mail.recipient_ready(db, email, first=True):
                continue
            if sent:
                sleep(random.uniform(20, 45))
            now = datetime.now(mail.CA)
            if not args.ignore_window and not in_email1_window(now):
                break
            if not mail.recipient_ready(db, email, first=True):
                continue
            msg = mail.build_message(sender, email, *email1_copy(row, postal))
            if not mail.claim(db, email, row["rid"], 1, msg["Message-ID"]):
                continue
            try:
                receipt = mail.send_gmail(provider, msg)
            except (OSError, RuntimeError):
                raise SystemExit("Gmail did not confirm delivery. Claim retained; reconcile Message-ID before retrying.") from None
            mail.record_sent(db, email, 1, datetime.now(mail.CA), receipt)
            sent += 1
    print(f"Email 1 accepted by Gmail: {sent}.")


if __name__ == "__main__":
    main()
