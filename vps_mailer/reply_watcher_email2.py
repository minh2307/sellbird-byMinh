#!/usr/bin/env python3
"""Reply watcher & Step-2 Email 2 sender (Python 3.10 stdlib only).

Implements Step 2 of the 2-step permission-based outreach flow:
  - Polls work2307.contact@gmail.com inbox via Gmail REST API for replies from leads
    in batch_monday_300.json (400 verified leads).
  - Classifies each reply (unsubscribe / ooo_or_bounce / negative / positive / ambiguous).
  - On "positive" reply: sends a threaded plain-text Email 2 with the recipient's
    matched interactive hub link (?rid=...) and direct PDF download link.
  - On "unsubscribe" or "negative": records in suppressions.jsonl (never auto-replied).
  - On "ambiguous": records in manual_review_replies.jsonl (never auto-replied).
  - Provides --send-to <email> for 1-command sending when a Batch A (info@rikkeiportal.io.vn)
    reply lands in minh23923@gmail.com via Cloudflare Email Routing.

Usage:
  python3 reply_watcher_email2.py --self-test
  python3 reply_watcher_email2.py --poll --dry-run
  python3 reply_watcher_email2.py --poll --send
  python3 reply_watcher_email2.py --send-to clinic@example.com [--dry-run]
"""

from __future__ import annotations

import argparse
import base64
import json
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parseaddr

from send_vps_campaign import (
    BASE,
    build_email_msg,
    get_gmail_access_token,
    load_env,
    make_ssl_context,
    send_gmail,
    send_smtp,
)

DEFAULT_POSTAL = "12062 Valley View St, Ste 225B, Garden Grove, CA 92845-1781"
PRIVATE_MIRROR = pathlib.Path("/home/minhnguyen/web/eglobaltelecare.com/private/campaign_demo.json")

SITE_ASSETS = {
    "billing": {
        "url": "https://billing.eglobaltelecare.com/",
        "pdf_url": "https://billing.eglobaltelecare.com/rpm-billing-2027-guide.pdf",
        "label": "CY2027 RPM billing & 14-rule audit brief",
    },
    "california": {
        "url": "https://california.eglobaltelecare.com/",
        "pdf_url": "https://california.eglobaltelecare.com/rpm-california-2027-guide.pdf",
        "label": "2027 California RPM rules & post-discharge guide",
    },
    "clinical": {
        "url": "https://clinical.eglobaltelecare.com/",
        "pdf_url": "https://clinical.eglobaltelecare.com/rpm-clinical-protocols-2027.pdf",
        "label": "1-page home BP & vitals triage protocol",
    },
    "buyers": {
        "url": "https://buyers.eglobaltelecare.com/",
        "pdf_url": "https://buyers.eglobaltelecare.com/rpm-buyers-scorecard-rfp-2027.pdf",
        "label": "CY2027 RPM vendor scorecard & margin brief",
    },
}

UNSUB_RE = re.compile(
    r"unsubscribe|opt\s*out|opt-out|remove\s+me|stop\s+emailing|take\s+me\s+off",
    re.I,
)
OOO_SENDER_RE = re.compile(r"mailer-daemon|postmaster|noreply|no-reply", re.I)
OOO_BODY_RE = re.compile(
    r"automatic\s+reply|auto-reply|out\s+of\s+office|undeliverable|delivery\s+status|retired\s+email|on\s+vacation|away\s+from\s+(the\s+)?office",
    re.I,
)
NEGATIVE_RE = re.compile(
    r"not\s+interested|no\s+thanks|no\s+thank\s+you|do\s+not\s+send|don't\s+send|wrong\s+person|no\s+need",
    re.I,
)
POSITIVE_RE = re.compile(
    r"\b(yes|yeah|yep|sure|please|send\s+it|send\s+over|sounds\s+good|interested|go\s+ahead|would\s+love|pdf|copy|ok|okay|gladly|happy\s+to)\b",
    re.I,
)


def strip_quoted_reply(text: str) -> str:
    """Keep only the newly written top part of a reply before quoted lines."""
    lines: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith(">"):
            break
        if re.match(r"^On\s.+wrote:$", s, re.I):
            break
        if re.match(r"^-+\s*Original Message\s*-+$", s, re.I):
            break
        if re.match(r"^From:\s", s) and lines:
            break
        lines.append(line)
    return "\n".join(lines).strip()


def classify_reply(subject: str, sender: str, body: str) -> str:
    """Classify an inbound reply with strict safety precedence."""
    combined = f"{subject or ''}\n{body or ''}"
    if UNSUB_RE.search(combined):
        return "unsubscribe"
    if OOO_SENDER_RE.search(sender or "") or OOO_BODY_RE.search(combined):
        return "ooo_or_bounce"
    if NEGATIVE_RE.search(combined):
        return "negative"
    if POSITIVE_RE.search(combined):
        return "positive"
    return "ambiguous"


def build_email2(item: dict, postal: str = DEFAULT_POSTAL) -> tuple[str, str]:
    """Build Step-2 Email 2 containing matched ?rid= interactive link + direct PDF link."""
    site = item.get("site") or "clinical"
    asset = SITE_ASSETS.get(site, SITE_ASSETS["clinical"])
    rid = item.get("rid") or ""
    hub_url = f"{asset['url']}?rid={rid}" if rid else asset["url"]
    pdf_url = asset["pdf_url"]
    greeting = (item.get("recipient_profile") or {}).get("greeting") or "Hi there,"
    orig_subj = (item.get("subject") or "RPM brief").strip()
    subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"

    body = (
        f"{greeting}\n\n"
        f"Thanks for getting back to me. Here is the {asset['label']} I mentioned:\n\n"
        f"Interactive guide: {hub_url}\n"
        f"Direct PDF download: {pdf_url}\n\n"
        f"For context, EGlobalTelcare (eglobaltelecare.com) is our remote patient monitoring platform built to help clinics handle between-visit vitals triage and CY2027 Medicare RPM billing.\n\n"
        f"If anything looks useful for your team, just reply here.\n\n"
        f"Best,\n"
        f"Minh Nguyen\n"
        f"EGlobalTelcare | {postal}\n"
        f'Reply "unsubscribe" to opt out of future emails.'
    )
    if "—" in subject or "—" in body:
        raise ValueError("Forbidden em dash in Email 2")
    return subject, body


def load_batch_map() -> dict[str, dict]:
    batch_path = BASE / "batch_monday_300.json" if (BASE / "batch_monday_300.json").is_file() else BASE / "batch_monday_200.json"
    batch = json.loads(batch_path.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for x in batch.get("batch_a_smtp", []) + batch.get("batch_b_gmail", []):
        out[x["email"].strip().lower()] = x
    return out


def load_email_set(path: pathlib.Path) -> set[str]:
    done: set[str] = set()
    if not path.is_file():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
            if rec.get("email"):
                done.add(rec["email"].strip().lower())
        except ValueError:
            pass
    return done


def append_jsonl(path: pathlib.Path, rec: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()


def update_demo_email2_status(email: str, status: str, sent_at: str | None = None) -> None:
    demo_path = BASE / "campaign_demo.json"
    if not demo_path.is_file():
        return
    demo = json.loads(demo_path.read_text(encoding="utf-8"))
    em_l = email.strip().lower()
    email2_sent_count = 0
    for key in ("batch_a_smtp", "batch_b_gmail"):
        for row in demo.get(key, []):
            if row["email"].strip().lower() == em_l:
                row["email2_status"] = status
                if sent_at:
                    row["email2_sent_at"] = sent_at
            if row.get("email2_status") == "sent":
                email2_sent_count += 1
    sm = demo.get("summary", {})
    sm["email2_sent"] = email2_sent_count
    demo["summary"] = sm
    demo["updated_at"] = datetime.now(timezone.utc).isoformat()
    text = json.dumps(demo, indent=2, ensure_ascii=False)
    demo_path.write_text(text, encoding="utf-8")
    if PRIVATE_MIRROR.parent.is_dir():
        PRIVATE_MIRROR.write_text(text, encoding="utf-8")


def gmail_api_get(access_token: str, path: str, params: dict | None = None) -> dict:
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    with urllib.request.urlopen(req, timeout=25, context=make_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_plain_body(payload: dict) -> str:
    mime = (payload.get("mimeType") or "").lower()
    data = (payload.get("body") or {}).get("data")
    if mime == "text/plain" and data:
        return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8", errors="replace")
    parts = payload.get("parts") or []
    for p in parts:
        txt = extract_plain_body(p)
        if txt:
            return txt
    if data:
        return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8", errors="replace")
    return ""


def get_header(headers: list[dict], name: str) -> str:
    nl = name.lower()
    for h in headers:
        if (h.get("name") or "").lower() == nl:
            return h.get("value") or ""
    return ""


def poll_gmail(env: dict[str, str], postal: str, do_send: bool) -> None:
    token_path = BASE / "gmail_token.json"
    access_token = get_gmail_access_token(env, token_path)
    batch_map = load_batch_map()

    sent_log = BASE / "email2_sent_log.jsonl"
    suppress_log = BASE / "suppressions.jsonl"
    review_log = BASE / "manual_review_replies.jsonl"

    already_sent = load_email_set(sent_log)
    suppressed = load_email_set(suppress_log)
    seen_review_ids: set[str] = set()
    if review_log.is_file():
        for line in review_log.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("gmail_msg_id"):
                    seen_review_ids.add(rec["gmail_msg_id"])
            except ValueError:
                pass

    listing = gmail_api_get(access_token, "messages", {"q": "in:inbox newer_than:7d", "maxResults": 50})
    msgs = listing.get("messages") or []
    print(f"[{datetime.now().isoformat(timespec='seconds')}] Polling Gmail inbox: {len(msgs)} recent messages | leads={len(batch_map)} | mode={'SEND' if do_send else 'DRY-RUN'}")

    matched = sent_count = suppressed_count = review_count = ooo_count = 0
    for m in msgs:
        mid = m["id"]
        detail = gmail_api_get(access_token, f"messages/{mid}", {"format": "full"})
        payload = detail.get("payload") or {}
        headers = payload.get("headers") or []
        from_raw = get_header(headers, "From")
        subj = get_header(headers, "Subject")
        rfc_msg_id = get_header(headers, "Message-ID")
        refs = get_header(headers, "References")
        thread_id = detail.get("threadId") or ""

        _, sender_email = parseaddr(from_raw)
        sender_l = sender_email.strip().lower()
        if not sender_l or sender_l not in batch_map:
            continue
        matched += 1
        if sender_l in already_sent or sender_l in suppressed:
            continue

        raw_body = extract_plain_body(payload) or detail.get("snippet", "")
        clean_body = strip_quoted_reply(raw_body)
        label = classify_reply(subj, from_raw, clean_body)
        now_iso = datetime.now(timezone.utc).isoformat()

        if label in ("unsubscribe", "negative"):
            suppressed_count += 1
            print(f"  [{label.upper()}] {sender_l} | {subj}")
            if do_send:
                append_jsonl(suppress_log, {"email": sender_l, "reason": label, "subject": subj, "ts": now_iso, "gmail_msg_id": mid})
                suppressed.add(sender_l)
                update_demo_email2_status(sender_l, f"suppressed_{label}")
        elif label == "ooo_or_bounce":
            ooo_count += 1
            print(f"  [OOO/BOUNCE] {sender_l} | {subj}")
        elif label == "ambiguous":
            if mid not in seen_review_ids:
                review_count += 1
                print(f"  [MANUAL_REVIEW] {sender_l} | {subj} | snippet={clean_body[:80]!r}")
                if do_send:
                    append_jsonl(review_log, {"email": sender_l, "subject": subj, "snippet": clean_body[:240], "ts": now_iso, "gmail_msg_id": mid, "thread_id": thread_id})
                    seen_review_ids.add(mid)
        else:  # positive
            item = batch_map[sender_l]
            e2_subj, e2_body = build_email2(item, postal)
            print(f"  [POSITIVE -> EMAIL 2] {sender_l} | site={item.get('site')} | {e2_subj}")
            if do_send:
                ref_chain = f"{refs} {rfc_msg_id}".strip() if (refs or rfc_msg_id) else None
                msg = build_email_msg(
                    from_addr=item["mailbox"],
                    to_addr=sender_l,
                    subject=e2_subj,
                    body=e2_body,
                    reply_to=item["mailbox"],
                    in_reply_to=rfc_msg_id or None,
                    references=ref_chain,
                )
                try:
                    sent_id = send_gmail(access_token, msg, thread_id=thread_id or None)
                    append_jsonl(sent_log, {
                        "email": sender_l,
                        "provider": "gmail",
                        "mailbox": item["mailbox"],
                        "status": "sent",
                        "message_id": sent_id,
                        "thread_id": thread_id,
                        "site": item.get("site"),
                        "sent_at": now_iso,
                        "error": None,
                    })
                    already_sent.add(sender_l)
                    update_demo_email2_status(sender_l, "sent", now_iso)
                    sent_count += 1
                    print(f"    -> SENT Email 2 ({sent_id})")
                except Exception as e:
                    append_jsonl(sent_log, {
                        "email": sender_l,
                        "provider": "gmail",
                        "mailbox": item["mailbox"],
                        "status": "failed",
                        "message_id": None,
                        "thread_id": thread_id,
                        "site": item.get("site"),
                        "sent_at": now_iso,
                        "error": str(e)[:180],
                    })
                    print(f"    -> FAILED Email 2: {str(e)[:120]}")

    print(f"Poll summary: matched={matched} | email2_sent={sent_count} | suppressed={suppressed_count} | ooo={ooo_count} | manual_review={review_count}")


def send_to_one(email: str, env: dict[str, str], postal: str, dry_run: bool) -> None:
    em_l = email.strip().lower()
    batch_map = load_batch_map()
    item = batch_map.get(em_l)
    if not item:
        raise SystemExit(f"Lead not found in batch_monday_300.json: {em_l}")

    sent_log = BASE / "email2_sent_log.jsonl"
    if em_l in load_email_set(sent_log):
        raise SystemExit(f"Email 2 already logged as sent for: {em_l}")

    e2_subj, e2_body = build_email2(item, postal)
    print(f"Prepared Email 2 | provider={item['provider']} | from={item['mailbox']} | to={em_l} | site={item.get('site')}")
    print(f"Subject: {e2_subj}")
    print("---")
    print(e2_body)
    print("---")
    if dry_run:
        print("Dry-run: 0 emails sent.")
        return

    msg = build_email_msg(
        from_addr=item["mailbox"],
        to_addr=em_l,
        subject=e2_subj,
        body=e2_body,
        reply_to=item["mailbox"],
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    if item["provider"] == "smtp":
        mid = send_smtp(env, msg)
    else:
        token = get_gmail_access_token(env, BASE / "gmail_token.json")
        mid = send_gmail(token, msg)
    append_jsonl(sent_log, {
        "email": em_l,
        "provider": item["provider"],
        "mailbox": item["mailbox"],
        "status": "sent",
        "message_id": mid,
        "site": item.get("site"),
        "trigger": "manual_send_to",
        "sent_at": now_iso,
        "error": None,
    })
    update_demo_email2_status(em_l, "sent", now_iso)
    print(f"SENT Email 2 to {em_l} ({mid})")


def run_self_test() -> None:
    cases = [
        ("Re: Home BP", "dr@clinic.com", "Yes, please send it over!", "positive"),
        ("Re: Home BP", "dr@clinic.com", "Sure, would love the PDF copy", "positive"),
        ("Re: Home BP", "dr@clinic.com", "Please unsubscribe me from this list", "unsubscribe"),
        ("Re: Home BP", "dr@clinic.com", "Opt out", "unsubscribe"),
        ("Automatic reply: Home BP", "dr@clinic.com", "I am out of office until Monday", "ooo_or_bounce"),
        ("Delivery Status Notification", "mailer-daemon@google.com", "User unknown", "ooo_or_bounce"),
        ("Re: Home BP", "dr@clinic.com", "No thanks, not interested right now.", "negative"),
        ("Re: Home BP", "dr@clinic.com", "Who is this? How did you get my address?", "ambiguous"),
        ("Re: Home BP", "dr@clinic.com", "Yes, but please unsubscribe me", "unsubscribe"),
    ]
    for subj, sender, body, expected in cases:
        got = classify_reply(subj, sender, body)
        assert got == expected, f"Expected {expected}, got {got} for {body!r}"

    for site in ("billing", "california", "clinical", "buyers"):
        sample = {
            "email": "test@clinic.com",
            "rid": "dr_0123456789ab",
            "site": site,
            "subject": "Home BP triage workflow",
            "recipient_profile": {"greeting": "Hi Dr. Smith,"},
        }
        subj, body = build_email2(sample, DEFAULT_POSTAL)
        assert subj == "Re: Home BP triage workflow", f"Bad subj: {subj}"
        assert f"https://{site}.eglobaltelecare.com/?rid=dr_0123456789ab" in body, f"Missing ?rid= for {site}"
        assert ".pdf" in body, f"Missing .pdf for {site}"
        assert "—" not in subj and "—" not in body, f"Found em dash for {site}"

    assert strip_quoted_reply("Yes please!\n\nOn Mon, Dec 21, 2026 foo wrote:\n> old text") == "Yes please!"
    print("SELF_TEST_OK: all 9 classifier cases, strip_quoted_reply, and all 4 site Email 2 templates passed.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--poll", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--send-to", type=str, default="")
    args = ap.parse_args()

    if args.self_test:
        run_self_test()
        return

    env = load_env(BASE / ".env")
    postal = env.get("RPM_POSTAL_ADDRESS") or DEFAULT_POSTAL

    if args.send_to:
        send_to_one(args.send_to, env, postal, dry_run=args.dry_run)
        return

    if args.poll:
        poll_gmail(env, postal, do_send=(args.send and not args.dry_run))
        return

    ap.print_help()


if __name__ == "__main__":
    main()
