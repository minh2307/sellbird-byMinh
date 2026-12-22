import asyncio
from types import SimpleNamespace

import pytest
import rpm_mail as mail


class Gmail:
    def __init__(self, mailbox, *, ok=True):
        self.mailbox = mailbox
        self.ok = ok

    async def test_connection(self):
        return True, f"Connected as {self.mailbox}"

    async def send_email(self, to, subject, body, *, headers):
        assert to == "clinic@example.net"
        assert subject == "Guide"
        assert body.rstrip() == "Read your guide"
        assert dict(headers)["Message-ID"].startswith("<")
        assert dict(headers)["List-Unsubscribe"].startswith("<mailto:")
        return SimpleNamespace(ok=self.ok, message_id="gmail-receipt" if self.ok else "")


def test_different_gmail_account_is_rejected():
    with pytest.raises(SystemExit, match="does not match"):
        asyncio.run(mail.check_gmail_identity(Gmail("wrong@example.org"), "intended@example.org"))


def test_gmail_sender_returns_receipt_and_keeps_campaign_headers():
    client = Gmail("intended@example.org")
    asyncio.run(mail.check_gmail_identity(client, "intended@example.org"))
    message = mail.build_message("intended@example.org", "clinic@example.net", "Guide", "Read your guide")
    assert mail.send_gmail(client, message) == "gmail-receipt"


def test_failed_gmail_delivery_is_not_acknowledged():
    client = Gmail("intended@example.org", ok=False)
    message = mail.build_message("intended@example.org", "clinic@example.net", "Guide", "Read your guide")
    with pytest.raises(RuntimeError, match="did not confirm"):
        mail.send_gmail(client, message)
