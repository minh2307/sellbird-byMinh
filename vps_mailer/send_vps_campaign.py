#!/usr/bin/env python3
"""Standalone VPS dual-mailbox sender (Python 3.10 stdlib only, zero pip deps).

Supports:
  - Brevo SMTP (info@rikkeiportal.io.vn) via smtplib + STARTTLS (port 587)
  - Gmail OAuth (work2307.contact@gmail.com) via oauth2 refresh + Gmail REST API

Usage:
  python3 send_vps_campaign.py --test-auth
  python3 send_vps_campaign.py --dry-run
  python3 send_vps_campaign.py --send --mailbox all --limit 100 --delay-min 25 --delay-max 55
"""

from __future__ import annotations

import argparse
import base64
import json
import pathlib
import random
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

BASE = pathlib.Path(__file__).resolve().parent
REPLY_TO = "minh23923@gmail.com"
DISPLAY_NAME = "EGlobalTelcare"


def make_ssl_context() -> ssl.SSLContext:
    cafile = pathlib.Path("/etc/ssl/certs/ca-certificates.crt")
    if cafile.is_file():
        return ssl.create_default_context(cafile=str(cafile))
    return ssl.create_default_context()


def load_env(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, _, v = s.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def get_gmail_access_token(env: dict[str, str], token_path: pathlib.Path) -> str:
    tok = json.loads(token_path.read_text(encoding="utf-8"))
    data = urllib.parse.urlencode({
        "client_id": env["GMAIL_CLIENT_ID"],
        "client_secret": env["GMAIL_CLIENT_SECRET"],
        "refresh_token": tok["refresh_token"],
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20, context=make_ssl_context()) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    access_token = payload.get("access_token")
    if not access_token:
        raise RuntimeError("Google OAuth refresh returned no access_token")
    return access_token


def verify_gmail_auth(env: dict[str, str], token_path: pathlib.Path) -> str:
    access_token = get_gmail_access_token(env, token_path)
    req = urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(req, timeout=20, context=make_ssl_context()) as resp:
        profile = json.loads(resp.read().decode("utf-8"))
    return profile.get("emailAddress", "")


def verify_smtp_auth(env: dict[str, str]) -> str:
    host = env["SMTP_HOST"]
    port = int(env.get("SMTP_PORT", "587"))
    user = env["SMTP_USERNAME"]
    pw = env["SMTP_PASSWORD"]
    with smtplib.SMTP(host=host, port=port, timeout=20) as s:
        s.ehlo()
        if port == 587:
            s.starttls()
            s.ehlo()
        s.login(user, pw)
    return f"{host}:{port} ({user})"


def build_email_msg(
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    reply_to: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> EmailMessage:
    effective_reply_to = reply_to or from_addr
    msg = EmailMessage()
    msg["From"] = formataddr((DISPLAY_NAME, from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Reply-To"] = effective_reply_to
    msg["List-Unsubscribe"] = f"<mailto:{effective_reply_to}?subject=unsubscribe>"
    msg["Message-ID"] = make_msgid(domain=from_addr.partition("@")[2])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    return msg


def send_smtp(env: dict[str, str], msg: EmailMessage) -> str:
    host = env["SMTP_HOST"]
    port = int(env.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host=host, port=port, timeout=25) as s:
        s.ehlo()
        if port == 587:
            s.starttls()
            s.ehlo()
        s.login(env["SMTP_USERNAME"], env["SMTP_PASSWORD"])
        s.send_message(msg)
    return msg["Message-ID"]


def send_gmail(access_token: str, msg: EmailMessage, thread_id: str | None = None) -> str:
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    body_obj: dict[str, str] = {"raw": raw}
    if thread_id:
        body_obj["threadId"] = thread_id
    payload = json.dumps(body_obj).encode("utf-8")
    req = urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        data=payload,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25, context=make_ssl_context()) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    return res.get("id") or msg["Message-ID"]


def load_sent_set(log_path: pathlib.Path) -> set[str]:
    done: set[str] = set()
    if not log_path.is_file():
        return done
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
            if rec.get("status") == "sent" and rec.get("email"):
                done.add(rec["email"].lower())
        except ValueError:
            pass
    return done


def update_demo_status(demo_path: pathlib.Path, status_map: dict[str, dict], campaign_status: str) -> None:
    if not demo_path.is_file():
        return
    demo = json.loads(demo_path.read_text(encoding="utf-8"))
    a_sent = b_sent = failed = 0
    for item in demo.get("batch_a_smtp", []):
        st = status_map.get(item["email"].lower())
        if st:
            item["status"] = st["status"]
            item["sent_at"] = st.get("sent_at")
            item["error"] = st.get("error")
        if item["status"] == "sent":
            a_sent += 1
        elif item["status"] == "failed":
            failed += 1
    for item in demo.get("batch_b_gmail", []):
        st = status_map.get(item["email"].lower())
        if st:
            item["status"] = st["status"]
            item["sent_at"] = st.get("sent_at")
            item["error"] = st.get("error")
        if item["status"] == "sent":
            b_sent += 1
        elif item["status"] == "failed":
            failed += 1
    demo["status"] = campaign_status
    demo["updated_at"] = datetime.now(timezone.utc).isoformat()
    sm = demo.get("summary", {})
    sm["batch_a_sent"] = a_sent
    sm["batch_b_sent"] = b_sent
    sm["total_sent"] = a_sent + b_sent
    sm["total_failed"] = failed
    demo["summary"] = sm
    demo_path.write_text(json.dumps(demo, indent=2, ensure_ascii=False), encoding="utf-8")
    private_mirror = pathlib.Path("/home/minhnguyen/web/eglobaltelecare.com/private/campaign_demo.json")
    if private_mirror.parent.is_dir():
        private_mirror.write_text(json.dumps(demo, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-auth", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--mailbox", choices=["all", "smtp", "gmail"], default="all")
    ap.add_argument("--limit-smtp", type=int, default=200, help="Max emails for info@rikkeiportal.io.vn")
    ap.add_argument("--limit-gmail", type=int, default=200, help="Max emails for work2307.contact@gmail.com")
    ap.add_argument("--delay-min", type=float, default=25.0)
    ap.add_argument("--delay-max", type=float, default=55.0)
    args = ap.parse_args()

    env = load_env(BASE / ".env")
    token_path = BASE / "gmail_token.json"
    batch_path = BASE / "batch_monday_300.json" if (BASE / "batch_monday_300.json").is_file() else BASE / "batch_monday_200.json"
    log_path = BASE / "sent_log.jsonl"
    demo_path = BASE / "campaign_demo.json"

    if args.test_auth:
        smtp_info = verify_smtp_auth(env)
        print(f"BREVO_SMTP_OK: {smtp_info}")
        gmail_addr = verify_gmail_auth(env, token_path)
        print(f"GMAIL_OAUTH_OK: {gmail_addr}")
        return

    batch = json.loads(batch_path.read_text(encoding="utf-8"))
    sent_set = load_sent_set(log_path)

    a_queue = [x for x in batch["batch_a_smtp"] if x["email"].lower() not in sent_set][:args.limit_smtp] if args.mailbox in ("all", "smtp") else []
    b_queue = [x for x in batch["batch_b_gmail"] if x["email"].lower() not in sent_set][:args.limit_gmail] if args.mailbox in ("all", "gmail") else []

    interleaved: list[dict] = []
    for i in range(max(len(a_queue), len(b_queue))):
        if i < len(a_queue):
            interleaved.append(a_queue[i])
        if i < len(b_queue):
            interleaved.append(b_queue[i])

    print(
        f"Queue ready | SMTP (info@rikkeiportal.io.vn): {len(a_queue)} | "
        f"Gmail (work2307.contact@gmail.com): {len(b_queue)} | total={len(interleaved)} | already_sent={len(sent_set)}"
    )

    if not args.send or args.dry_run:
        for item in interleaved[:4]:
            print(f"  [DEMO] {item['provider']} ({item['mailbox']}) -> {item['email']} | {item['subject']} | {item['verify_status']}")
        print("Dry-run complete: 0 emails sent.")
        return

    gmail_token = get_gmail_access_token(env, token_path) if b_queue else ""
    gmail_token_ts = time.time()
    status_map: dict[str, dict] = {}
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("email"):
                    status_map[rec["email"].lower()] = rec
            except ValueError:
                pass

    with log_path.open("a", encoding="utf-8") as log_fh:
        for idx, item in enumerate(interleaved, 1):
            em = item["email"].lower()
            if idx > 1 and args.delay_max > 0:
                time.sleep(random.uniform(args.delay_min, args.delay_max))
            if item["provider"] == "gmail" and (time.time() - gmail_token_ts) > 2700:
                gmail_token = get_gmail_access_token(env, token_path)
                gmail_token_ts = time.time()
            msg = build_email_msg(item["mailbox"], em, item["subject"], item["body"])
            now_iso = datetime.now(timezone.utc).isoformat()
            try:
                if item["provider"] == "smtp":
                    mid = send_smtp(env, msg)
                else:
                    mid = send_gmail(gmail_token, msg)
                rec = {"email": em, "provider": item["provider"], "mailbox": item["mailbox"], "status": "sent", "message_id": mid, "sent_at": now_iso, "error": None}
                print(f"[{idx}/{len(interleaved)}] SENT ({item['provider']} -> {em})")
            except Exception as e:
                rec = {"email": em, "provider": item["provider"], "mailbox": item["mailbox"], "status": "failed", "message_id": None, "sent_at": now_iso, "error": str(e)[:180]}
                print(f"[{idx}/{len(interleaved)}] FAIL ({item['provider']} -> {em}): {str(e)[:120]}")
            status_map[em] = rec
            log_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log_fh.flush()
            update_demo_status(demo_path, status_map, "SENDING_IN_PROGRESS")

    update_demo_status(demo_path, status_map, "COMPLETED")
    print("Campaign send finished.")


if __name__ == "__main__":
    main()
