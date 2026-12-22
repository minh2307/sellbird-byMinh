"""Gmail OAuth delivery and durable receipts for the EGlobalTelcare RPM campaign."""

import asyncio
import os
import re
import sqlite3
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from zoneinfo import ZoneInfo

CA = ZoneInfo("America/Los_Angeles")
REPLY_TO = "minh23923@gmail.com"
ADDRESS = re.compile(r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+", re.I | re.ASCII)
RID = re.compile(r"[A-Za-z0-9_-]{4,64}")


def settings(path):
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and not key.startswith("#"):
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values | dict(os.environ)


@contextmanager
def connect_db(path, *, write=False):
    db = sqlite3.connect(path if write else path.resolve().as_uri() + "?mode=ro", uri=not write, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        if write:
            db.execute("""CREATE TABLE IF NOT EXISTS rpm_email_state (
                email TEXT PRIMARY KEY COLLATE NOCASE, rid TEXT NOT NULL UNIQUE,
                email1_sent INTEGER NOT NULL DEFAULT 0, email1_sent_at_ca TEXT, message_id TEXT NOT NULL,
                email2_sent INTEGER NOT NULL DEFAULT 0, email2_sent_at_ca TEXT, email2_message_id TEXT,
                email2_tracker_synced INTEGER NOT NULL DEFAULT 0,
                last_seen_epoch_after_email2 INTEGER,
                email3_sent INTEGER NOT NULL DEFAULT 0, email3_sent_at_ca TEXT, email3_message_id TEXT)""")
            existing_cols = {row["name"] for row in db.execute("PRAGMA table_info(rpm_email_state)").fetchall()}
            migrations = (
                ("last_seen_epoch_after_email2", "INTEGER"),
                ("email3_sent", "INTEGER NOT NULL DEFAULT 0"),
                ("email3_sent_at_ca", "TEXT"),
                ("email3_message_id", "TEXT"),
            )
            for col_name, col_type in migrations:
                if col_name not in existing_cols:
                    db.execute(f"ALTER TABLE rpm_email_state ADD COLUMN {col_name} {col_type}")
        yield db
    finally:
        db.close()


def has_table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def claim(db, email, rid, step, message_id):
    # Commit before delivery. After an ambiguous send, reconcile its Message-ID in Sent.
    with db:
        if step == 1:
            result = db.execute("INSERT OR IGNORE INTO rpm_email_state(email,rid,message_id) VALUES (?,?,?)",
                                (email.lower(), rid, message_id))
        elif step == 2:
            result = db.execute("""UPDATE rpm_email_state SET email2_message_id=?
                WHERE email=? AND rid=? AND email1_sent=1 AND email2_message_id IS NULL""",
                                (message_id, email, rid))
        elif step == 3:
            result = db.execute("""UPDATE rpm_email_state SET email3_message_id=?
                WHERE email=? AND rid=? AND email1_sent=1 AND email2_sent=1
                AND last_seen_epoch_after_email2 IS NOT NULL
                AND email3_sent=0 AND email3_message_id IS NULL""",
                                (message_id, email, rid))
        else:
            raise ValueError("Invalid campaign email step")
    return result.rowcount == 1


def record_revisit(db, rid, epoch):
    """Record the latest revisit epoch observed strictly after Email 2 was sent."""
    with db:
        result = db.execute(
            """UPDATE rpm_email_state
               SET last_seen_epoch_after_email2=MAX(COALESCE(last_seen_epoch_after_email2, 0), ?)
               WHERE rid=? AND email2_sent=1""",
            (int(epoch), rid),
        )
    return result.rowcount == 1


def record_sent(db, email, step, now, receipt=None):
    sql = {
        1: "UPDATE rpm_email_state SET email1_sent=1,email1_sent_at_ca=?,message_id=COALESCE(?,message_id) WHERE email=?",
        2: "UPDATE rpm_email_state SET email2_sent=1,email2_sent_at_ca=?,email2_message_id=COALESCE(?,email2_message_id) WHERE email=?",
        3: "UPDATE rpm_email_state SET email3_sent=1,email3_sent_at_ca=?,email3_message_id=COALESCE(?,email3_message_id) WHERE email=?",
    }
    with db:
        db.execute(sql[step], (now.astimezone(CA).isoformat(), receipt, email))


def workspace_paused(db):
    return has_table(db, "settings") and bool(db.execute(
        "SELECT 1 FROM settings WHERE key='sending_paused' AND value<>''").fetchone())


def recipient_ready(db, email, *, first):
    if workspace_paused(db):
        return False
    prospect = db.execute("SELECT status,email_status FROM prospects WHERE lower(email)=?", (email,)).fetchone()
    allowed = {"new"} if first else {"new", "contacted"}
    if not prospect or prospect["email_status"] != "verified" or prospect["status"] not in allowed:
        return False
    parts = email.partition("@")[2].split(".")
    domains = [".".join(parts[i:]) for i in range(len(parts) - 1)]
    if db.execute(f"""SELECT 1 FROM suppressions WHERE (kind='address' AND value=?)
        OR (kind='domain' AND value IN ({','.join('?' for _ in domains)}))""", (email, *domains)).fetchone():
        return False
    if first and db.execute("SELECT 1 FROM outbox WHERE lower(to_email)=?", (email,)).fetchone():
        return False
    return True


async def check_gmail_identity(provider, sender):
    ok, detail = await provider.test_connection()
    if not ok:
        raise SystemExit("Gmail OAuth is not connected; authorize the EGlobalTelcare mailbox first.")
    if detail.strip().casefold() != f"Connected as {sender}".casefold():
        raise SystemExit("The authorized Gmail account does not match the configured EGlobalTelcare mailbox.")


def gmail_details(root, env):
    from sellbird.config import load_config, load_env
    from sellbird.integrations.gmail import GmailProvider
    from sellbird.paths import PROJECT_ROOT

    if PROJECT_ROOT != root.resolve():
        raise SystemExit("Start the campaign with SELLBIRD_HOME set to this workspace.")
    config = root / "sellbird.local.yaml"
    if not config.is_file():
        config = root / "sellbird.yaml"
    config = load_config(str(config))
    if config.persona.company.strip().casefold() != "eglobaltelecare" or config.channels.email.provider != "gmail":
        raise SystemExit("Select the EGlobalTelcare Sellbird workspace with Gmail OAuth.")
    sender = (env.get("RPM_FROM_EMAIL") or config.persona.email).strip().lower()
    postal = (env.get("RPM_POSTAL_ADDRESS") or config.compliance.postal_address).strip()
    if not ADDRESS.fullmatch(sender) or not postal:
        raise SystemExit("Set the exact EGlobalTelcare From address and its postal address before sending.")
    config.persona.email = sender
    provider = GmailProvider(config, load_env())
    asyncio.run(check_gmail_identity(provider, sender))
    return provider, sender, postal


def build_message(sender, email, subject, body):
    msg = EmailMessage()
    msg["From"] = formataddr(("EGlobalTelcare", sender))
    msg["To"] = email
    msg["Reply-To"] = REPLY_TO
    msg["List-Unsubscribe"] = f"<mailto:{REPLY_TO}?subject=unsubscribe>"
    msg["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def send_gmail(provider, msg):
    headers = tuple((name, str(msg[name])) for name in ("Reply-To", "List-Unsubscribe", "Message-ID"))
    result = asyncio.run(provider.send_email(str(msg["To"]), str(msg["Subject"]), msg.get_content(), headers=headers))
    if not result.ok or not result.message_id:
        raise RuntimeError("Gmail did not confirm delivery")
    return result.message_id
