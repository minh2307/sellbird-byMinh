#!/usr/bin/env python3
"""VPS scheduler daemon for 2-step permission-based outreach (Python 3.10 stdlib only).

Runs as a single lockfile-protected daemon because HestiaCP blocks /var/spool/cron:
  1. Fires Step 1 (`send_vps_campaign.py --send --mailbox all --limit-smtp 200 --limit-gmail 200`)
     once when local VPS time (+07) reaches --step1-at (default: 2026-12-21 23:00 = 08:00 AM PST).
  2. Polls Gmail replies every --poll-interval seconds (default: 300s) via
     `reply_watcher_email2.py --poll --send` to automatically send Step-2 Email 2 (?rid= + PDF)
     on positive replies.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timezone

BASE = pathlib.Path(__file__).resolve().parent
PRIVATE_MIRROR = pathlib.Path("/home/minhnguyen/web/eglobaltelecare.com/private/campaign_demo.json")


def mark_scheduled(step1_iso: str, active: bool) -> None:
    demo_path = BASE / "campaign_demo.json"
    if not demo_path.is_file():
        return
    demo = json.loads(demo_path.read_text(encoding="utf-8"))
    demo["scheduled_at"] = step1_iso
    demo["scheduler_active"] = active
    demo["updated_at"] = datetime.now(timezone.utc).isoformat()
    text = json.dumps(demo, indent=2, ensure_ascii=False)
    demo_path.write_text(text, encoding="utf-8")
    if PRIVATE_MIRROR.parent.is_dir():
        PRIVATE_MIRROR.write_text(text, encoding="utf-8")


def log(msg: str) -> None:
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


def run_step1() -> None:
    flag = BASE / "step1_dispatched.flag"
    if flag.exists():
        return
    # Write flag BEFORE spawning so it can never double-fire
    flag.write_text(datetime.now().isoformat(timespec="seconds") + "\n", encoding="utf-8")
    log_path = BASE / "step1_send.log"
    cmd = [
        sys.executable,
        str(BASE / "send_vps_campaign.py"),
        "--send",
        "--mailbox", "all",
        "--limit-smtp", "200",
        "--limit-gmail", "200",
        "--delay-min", "25",
        "--delay-max", "55",
    ]
    log(f"DISPATCHING Step 1 -> {log_path}")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n=== STEP 1 START {datetime.now().isoformat(timespec='seconds')} ===\n")
        fh.flush()
        proc = subprocess.Popen(cmd, cwd=str(BASE), stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
    log(f"Step 1 spawned with PID {proc.pid}")


def run_reply_poll() -> None:
    log_path = BASE / "reply_watcher.log"
    cmd = [sys.executable, str(BASE / "reply_watcher_email2.py"), "--poll", "--send"]
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            res = subprocess.run(cmd, cwd=str(BASE), stdout=fh, stderr=subprocess.STDOUT, timeout=180)
        if res.returncode != 0:
            log(f"reply_watcher exited with code {res.returncode} (see reply_watcher.log)")
    except Exception as e:
        log(f"reply_watcher error: {e}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--step1-at", type=str, default="2026-12-21 23:00", help="Local VPS (+07) time YYYY-MM-DD HH:MM")
    ap.add_argument("--poll-interval", type=int, default=300, help="Reply poll interval in seconds")
    ap.add_argument("--check-once", action="store_true")
    args = ap.parse_args()

    step1_dt = datetime.strptime(args.step1_at, "%Y-%m-%d %H:%M")
    step1_iso = step1_dt.strftime("%Y-%m-%dT%H:%M:00+07:00")

    lock_path = BASE / "scheduler.lock"
    lock_fh = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("Another vps_scheduler.py instance already holds scheduler.lock. Exiting.")
        return

    pid_path = BASE / "scheduler.pid"
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    mark_scheduled(step1_iso, True)

    log(f"Scheduler started | PID={os.getpid()} | step1_at={step1_iso} | poll_interval={args.poll_interval}s")

    if args.check_once:
        due = datetime.now() >= step1_dt
        dispatched = (BASE / "step1_dispatched.flag").exists()
        log(f"CHECK_ONCE: now={datetime.now().isoformat(timespec='seconds')} | step1_due={due} | dispatched={dispatched}")
        return

    last_poll = 0.0
    try:
        while True:
            now = datetime.now()
            if now >= step1_dt and not (BASE / "step1_dispatched.flag").exists():
                run_step1()

            if time.time() - last_poll >= args.poll_interval:
                run_reply_poll()
                last_poll = time.time()

            time.sleep(30)
    except KeyboardInterrupt:
        log("Scheduler stopping (KeyboardInterrupt).")
    finally:
        mark_scheduled(step1_iso, False)


if __name__ == "__main__":
    main()
