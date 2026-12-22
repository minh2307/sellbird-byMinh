from datetime import datetime, timezone
import importlib
from pathlib import Path
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from rpm_email2_followup import build_email2_body


def implementation(name):
    assert (SCRIPTS / f"{name}.py").exists(), f"{name} is missing"
    return importlib.import_module(name)


@pytest.mark.parametrize(("category", "ok", "site"), [
    ("Family practice physician", True, "clinical"),
    ("Medical Clinic", True, "clinical"),
    ("Home health care service", True, "california"),
    ("Practice Manager", True, "billing"),
    ("IPA owner", True, "buyers"),
    ("Dental clinic manager", False, "billing"),
    ("Body piercing shop", False, None),
    ("Assisted living facility", False, None),
    ("Animal hospital", False, None),
    ("Children's hospital", False, None),
])
def test_medical_filter_and_routing(category, ok, site):
    email1 = implementation("rpm_email1_campaign")
    lead = {"rid": "dr_demo_001", "email": "office@example.com", "category": category}
    assert email1.medical_lead(lead) is ok
    if ok:
        assert email1.landing_link(lead) == f"https://{site}.eglobaltelecare.com/?rid=dr_demo_001"


def test_replaces_poisoned_campaign_url_and_preserves_matching_rid():
    email1 = implementation("rpm_email1_campaign")
    row = {"rid": "dr_demo_001", "email": "office@example.com", "category": "Practice Manager",
           "billing_link": "https://patient.eglobaltelecare.com/?rid=wrong"}
    subject, body = email1.email1_copy(row, "A valid mailing address")
    assert subject
    assert body.count("https://") == 1
    assert "https://billing.eglobaltelecare.com/?rid=dr_demo_001" in body
    assert "21.1%" in body and "national" in body and "unsubscribe" in body.lower()


def test_invalid_multi_address_row_is_skipped_without_reattributing_rid(tmp_path):
    import json
    email1 = implementation("rpm_email1_campaign")
    path = tmp_path / "leads.json"
    path.write_text(json.dumps({
        "rid_a": {"email": "first@example.com;second@example.com", "rid": "rid_a"},
        "rid_b": {"email": "third@example.com", "rid": "rid_b"},
    }))
    leads, rejected = email1.leads_from(path)
    assert rejected == 1
    assert list(leads) == ["third@example.com"]


def test_ledger_persists_claims_and_a_sent_message_is_never_retried(tmp_path):
    mail = implementation("rpm_mail")
    db_path = tmp_path / "test.db"
    sent = datetime.fromisoformat("2026-12-16T09:00:00-08:00")
    with mail.connect_db(db_path, write=True) as first, mail.connect_db(db_path, write=True) as second:
        assert mail.claim(first, "OFFICE@example.com", "dr_one", 1, "<once@example.com>")
        assert not mail.claim(second, "office@example.com", "dr_one", 1, "<retry@example.com>")
        assert not mail.claim(second, "other@example.com", "dr_one", 1, "<wrong@example.com>")
        assert not mail.claim(second, "office@example.com", "dr_one", 2, "<early@example.com>")
        mail.record_sent(first, "office@example.com", 1, sent)
        assert not mail.claim(second, "office@example.com", "dr_new", 1, "<retry@example.com>")
        assert mail.claim(second, "office@example.com", "dr_one", 2, "<pdf@example.com>")
        mail.record_sent(second, "office@example.com", 2, sent)
        record = first.execute("SELECT * FROM rpm_email_state").fetchone()
        assert (record["email1_sent"], record["message_id"], record["email2_sent"]) == (1, "<once@example.com>", 1)


@pytest.mark.parametrize(("timestamp", "expected"), [
    ("2026-01-05T16:00:00+00:00", True),   # PST, 08:00
    ("2026-07-06T15:00:00+00:00", True),   # PDT, 08:00
    ("2026-07-06T14:59:00+00:00", False),
    ("2026-07-06T23:30:00+00:00", True),
    ("2026-07-06T23:31:00+00:00", False),
    ("2026-07-11T17:00:00+00:00", False),  # Saturday
])
def test_email1_window_pst_pdt(timestamp, expected):
    email1 = implementation("rpm_email1_campaign")
    assert email1.in_email1_window(datetime.fromisoformat(timestamp)) is expected


def test_email2_uses_longest_dwell_and_holds_today_and_form_submit():
    followup = implementation("rpm_email2_followup")
    choose = getattr(followup, "followup_site", None)
    assert callable(choose), "follow-up must be driven by the analytics API"
    now = datetime(2026, 12, 17, 17, tzinfo=timezone.utc)
    read = [{"date_ca": "2026-12-16", "site": "billing", "read_seconds": 48,
             "sites_visited": ["billing", "clinical"], "last_action": "reading_section:codes"},
            {"date_ca": "2026-12-16", "site": "clinical", "read_seconds": 69,
             "sites_visited": ["billing", "clinical"], "last_action": "open_link"}]
    assert choose(read, [], now) == "clinical"
    two_sites = [r | {"read_seconds": 15} for r in read]
    assert choose(two_sites, [], now) in {"billing", "clinical"}
    assert choose(read[:1], [{"action": "submit_form:resource"}], now) is None
    assert choose(read + [read[0] | {"date_ca": "2026-12-17"}], [], now) is None
    assert choose([read[0] | {"date_ca": "2026-12-15"}], [], now) is None


def test_email2_exact_text():
    assert build_email2_body("Nguyen", "RPM", "https://billing.eglobaltelecare.com/guide.pdf") == (
        "Chào Dr. Nguyen,\n\n"
        "Tôi gửi bản PDF của tài liệu về RPM mà bác sĩ đã xem hôm qua.\n"
        "Bản này có thể lưu lại để đội billing hoặc practice manager tham khảo.\n\n"
        "Tải PDF tại đây: https://billing.eglobaltelecare.com/guide.pdf\n\n"
        "A resource by EGlobalTelcare\n"
    )


def test_immediate_followup_waits_for_engagement_and_sends_the_matching_pdf_today():
    followup = implementation("rpm_email2_followup")
    now = datetime(2026, 12, 17, 22, tzinfo=timezone.utc)
    billing = {"date_ca": "2026-12-17", "site": "billing", "read_seconds": 45}
    clinical = billing | {"site": "clinical", "read_seconds": 65}
    assert followup.followup_site([billing | {"read_seconds": 44}], [], now, immediate=True) is None
    assert followup.followup_site([billing, clinical], [], now, immediate=True) == "clinical"
    assert followup.followup_site([clinical], [{"action": "submit_form:resource"}], now, immediate=True) is None
    assert followup.followup_site([clinical], [], now) is None
    pdf = "https://clinical.eglobaltelecare.com/rpm-clinical-protocols-2027.pdf"
    body = followup.build_email2_body("Nguyen", "RPM", pdf, immediate=True)
    assert pdf in body
    assert "hôm qua" not in body


def test_revisit_tracking_migrates_existing_db_and_gates_step3(tmp_path):
    import sqlite3
    mail = implementation("rpm_mail")
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE rpm_email_state (
        email TEXT PRIMARY KEY COLLATE NOCASE, rid TEXT NOT NULL UNIQUE,
        email1_sent INTEGER NOT NULL DEFAULT 0, email1_sent_at_ca TEXT, message_id TEXT NOT NULL,
        email2_sent INTEGER NOT NULL DEFAULT 0, email2_sent_at_ca TEXT, email2_message_id TEXT,
        email2_tracker_synced INTEGER NOT NULL DEFAULT 0)""")
    conn.execute(
        "INSERT INTO rpm_email_state(email,rid,email1_sent,email1_sent_at_ca,message_id,email2_sent,email2_sent_at_ca,email2_message_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("office@example.com", "dr_rev", 1, "2026-12-18T09:00:00-08:00", "<m1>", 1, "2026-12-18T09:15:00-08:00", "<m2>"),
    )
    conn.commit()
    conn.close()

    with mail.connect_db(db_path, write=True) as db:
        assert not mail.claim(db, "office@example.com", "dr_rev", 3, "<m3-early>")
        assert mail.record_revisit(db, "dr_rev", 1797646779)
        assert mail.claim(db, "office@example.com", "dr_rev", 3, "<m3>")
        assert not mail.claim(db, "office@example.com", "dr_rev", 3, "<m3-dup>")
        mail.record_sent(db, "office@example.com", 3, datetime.fromisoformat("2026-12-19T09:00:00-08:00"), "<m3-rcpt>")
        row = db.execute("SELECT * FROM rpm_email_state WHERE rid='dr_rev'").fetchone()
        assert row["last_seen_epoch_after_email2"] == 1797646779
        assert row["email3_sent"] == 1
        assert row["email3_message_id"] == "<m3-rcpt>"


def test_revisit_after_email2_filters_ts_ca_and_form_submits():
    followup = implementation("rpm_email2_followup")
    sent_at = "2026-12-18T09:15:24.609311-08:00"
    early = [{"site": "billing", "ts_ca": "2026-12-18 09:10:00 PST", "read_seconds": 30, "action": "open_link"}]
    assert followup.revisit_after_email2(early, sent_at) is None

    revisit_events = early + [
        {"site": "billing", "ts_ca": "2026-12-18 18:19:39 PST", "read_seconds": 144, "epoch": 1797646779, "action": "reading_section:overview"}
    ]
    res = followup.revisit_after_email2(revisit_events, sent_at)
    assert res == {"site": "billing", "epoch": 1797646779, "ts_ca": "2026-12-18 18:19:39 PST"}

    with_form = revisit_events + [
        {"site": "billing", "ts_ca": "2026-12-18 18:25:00 PST", "action": "submit_form:billing-demo"}
    ]
    assert followup.revisit_after_email2(with_form, sent_at) is None
