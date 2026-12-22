#!/usr/bin/env python3
"""4-layer deliverability verifier & individualized 200 SMTP + 200 Gmail batch builder.

Follows /emails copy guidelines strictly:
  - One email, one job, one clear ask (zero links in Email 1 for Primary Inbox placement).
  - Genuine per-recipient profile (clean clinic name, role from email/contact, 10 RPM specialties).
  - Substantively distinct opening, operational fact, subject, and CTA per segment + role.
  - Automated No-AI-Tells guard (no contrast reveals, negation lists, fake Re:, em dashes, stock openers).
  - Allocation:
      Batch A (200 leads) -> info@rikkeiportal.io.vn (Brevo SMTP)
      Batch B (200 leads) -> work2307.contact@gmail.com (Gmail OAuth)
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
    r"^(privacy|directoryupdate|noreply|no-reply|donotreply|abuse|postmaster|legal|compliance|hr|jobs|careers|recruiting|recruitingcontact|billing-noreply|webmaster|unsubscribe|dpo|security|deathregistration|calcval-|press|media|events|conference|marketing|sponsors|donations|giving|biorepository|research|library|archive)@",
    re.I,
)
BAD_DOMAIN_RE = re.compile(
    r"(^|\.)(doximity\.com|iocdf\.org|ochca\.com|ocapica\.org|yelp\.com|healthgrades\.com|zocdoc\.com|psychologytoday\.com|webmd\.com|facebook\.com|instagram\.com|linkedin\.com)$",
    re.I,
)
BAD_TEXT_RE = re.compile(
    r"\banimal\b|\bpet\b|\bvet(?:erinary)?\b|medspa|med spa|speech-language|\bslp\b|\bspeech\b|cosmetic|laser|aesthetic|body piercing|chiro|dental|dentist|orthodont|acupuncture|massage|salon|\bspa\b|optometr|eyecare|vision care|apartment|real estate|insurance agency|\bpark\b|school|church|restaurant|bakery|barber|fitness|\bgym\b|hyperbaric|autism|\bocd\b|anxiety|mindful|psychiatr|psycholog|therapy|therapist|counsel|addiction|recovery|substance|behavioral|mental health|detox|sober|adult day|death registration",
    re.I,
)

# Phrases forbidden by /emails skill ("No AI Tells")
AI_TELL_PATTERNS = [
    re.compile(r"i hope this (email )?finds you", re.I),
    re.compile(r"just checking in", re.I),
    re.compile(r"great news!", re.I),
    re.compile(r"feel free to reach out", re.I),
    re.compile(r"it'?s not .+, it'?s ", re.I),
    re.compile(r"here'?s the thing", re.I),
    re.compile(r"unlock the power", re.I),
    re.compile(r"take it to the next level", re.I),
    re.compile(r"\breimagined\b", re.I),
    re.compile(r"^(re|fwd):", re.I),
    re.compile(r"—"),
    re.compile(r"https?://|www\.", re.I),
]

DEFAULT_POSTAL = "12062 Valley View St, Ste 225B, Garden Grove, CA 92845-1781"
REPLY_TO = "minh23923@gmail.com"
HELO_HOST = "server.cdha.ai"

KEEP_UPPER = {
    "MD", "DO", "NP", "PA", "RN", "MA", "FQHC", "RCM", "RPM", "CCM", "CPT",
    "IPA", "MSO", "SNF", "ICU", "ER", "GI", "OB", "GYN", "OC", "LA", "SF", "CA",
    "USA", "US", "II", "III", "IV", "HMO", "PPO", "ACO", "CMS", "BP", "CHF", "CKD",
}
CORP_SUFFIX_RE = re.compile(
    r",?\s*\b(a\s+professional\s+(medical\s+)?corporation|professional\s+corporation|medical\s+corporation|inc\.?|llc\.?|llp\.?|corp\.?|corporation|ltd\.?|p\.?c\.?|p\.?a\.?|pllc|co\.?|company)\s*$",
    re.I,
)
NOISY_CONTACT_RE = re.compile(
    r"firm\s*name|attorney|unknown|n/a|none|null|office|admin|info|team|\d{3}[-.\s]\d{3}|president|ceo|director|manager|\|",
    re.I,
)

# Specialty metadata: mapped into one of the 4 EGlobalTelcare hub sites (for later follow-up PDFs)
SPECIALTY_META = {
    "cardiology": {"label": "Cardiology & Vascular", "site": "clinical"},
    "nephrology": {"label": "Nephrology & Renal", "site": "clinical"},
    "endocrinology": {"label": "Endocrinology & Diabetes", "site": "clinical"},
    "home_health": {"label": "Home Health & Post-Discharge", "site": "california"},
    "hospice_palliative": {"label": "Hospice & Palliative", "site": "california"},
    "senior_living_snf": {"label": "Senior Living & SNF", "site": "california"},
    "billing_rcm": {"label": "Medical Billing & RCM", "site": "billing"},
    "group_mso_ipa": {"label": "Medical Group / MSO / IPA", "site": "buyers"},
    "urgent_hospital": {"label": "Urgent Care & Hospital", "site": "clinical"},
    "primary_internal": {"label": "Primary & Internal Medicine", "site": "clinical"},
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


def clean_org_name(raw: str, email: str) -> str:
    s = " ".join((raw or "").split())
    s = s.replace("—", " - ").replace("–", " - ")
    if "|" in s:
        s = s.split("|", 1)[0].strip()
    if " - " in s:
        left, right = s.split(" - ", 1)
        s = left.strip() if len(left.strip()) >= 6 else right.strip()
    if "," in s:
        left = s.split(",", 1)[0].strip()
        if len(left) >= 6:
            s = left
    for _ in range(3):
        ns = CORP_SUFFIX_RE.sub("", s).strip(" ,.-")
        if ns == s:
            break
        s = ns
    if not s or len(s) < 3:
        dom = email.split("@", 1)[1].split(".")[0]
        s = dom.replace("-", " ").replace("_", " ").title()
    elif s.isupper() or s.islower():
        words = []
        for w in s.split():
            up = w.upper().strip("().,")
            if up in KEEP_UPPER:
                words.append(w.upper())
            elif w.lower() in {"of", "and", "at", "for", "the", "in", "by"} and words:
                words.append(w.lower())
            else:
                words.append(w.capitalize())
        s = " ".join(words)
    # Trim overly long legal names cleanly
    if len(s) > 46:
        cut = s[:46].rsplit(" ", 1)[0].strip(" ,.-")
        if len(cut) >= 12:
            s = cut
    return s


def extract_contact_person(raw_cp: str, email: str) -> tuple[str, str]:
    """Return (greeting_name, display_role_note) without leaking noisy strings."""
    cp = " ".join((raw_cp or "").split())
    if cp and not NOISY_CONTACT_RE.search(cp):
        cleaned = re.sub(r"\(.*?\)", "", cp).strip()
        is_dr = bool(re.match(r"^(dr\.?|doctor)\s", cleaned, re.I)) or bool(re.search(r"\b(m\.?d\.?|d\.?o\.?)\b", cp, re.I))
        stripped = re.sub(r"^(dr\.?|doctor)\s+", "", cleaned, flags=re.I).strip()
        parts = [p for p in re.split(r"[\s,]+", stripped) if p.isalpha() and len(p) >= 2]
        if parts:
            if is_dr and len(parts) >= 2:
                return f"Dr. {parts[-1].capitalize()}", "Physician"
            return parts[0].capitalize(), "Named contact"

    local = email.split("@", 1)[0].lower()
    if re.match(r"^dr[._-]?([a-z]{3,16})$", local):
        ln = re.match(r"^dr[._-]?([a-z]{3,16})$", local).group(1).capitalize()
        return f"Dr. {ln}", "Physician inbox"
    if re.match(r"^([a-z]{3,14})[._]([a-z]{2,16})$", local):
        fn, ln = local.split(".")[0].split("_")[0], local.replace("_", ".").split(".")[1]
        org_words = {
            "info", "admin", "office", "contact", "care", "team", "hello", "patient",
            "clinic", "medical", "billing", "front", "main", "help", "support", "intake",
            "referrals", "new", "corp", "inc", "llc", "homecare", "homehealth", "health",
            "kidney", "renal", "heart", "cardio", "group", "assoc", "center", "med",
            "family", "primary", "internal", "urgent", "hospice", "senior", "living",
            "services", "solutions", "partners", "management", "wellness", "therapy",
            "delmarva", "arvilinh",
        }
        if fn not in org_words and ln not in org_words and fn.isalpha() and ln.isalpha():
            return fn.capitalize(), "Individual mailbox"
    return "", ""


def infer_role(email: str, cp_note: str) -> tuple[str, str]:
    """Return (role_key, role_label)."""
    if cp_note in ("Physician", "Physician inbox"):
        return "physician", "Physician / MD"
    local = email.split("@", 1)[0].lower()
    if any(k in local for k in ("billing", "rcm", "revenue", "claims", "coder", "finance", "acct", "ap")):
        return "billing", "Billing / RCM Desk"
    if any(k in local for k in ("contract", "partner", "providerrel", "network", "bd", "bizdev")):
        return "partnerships", "Network / Contracting"
    if any(k in local for k in ("director", "ceo", "exec", "owner", "founder", "manager", "ops", "admin", "practice")):
        return "leadership", "Admin / Leadership"
    if any(k in local for k in ("nurse", "rn", "ma", "intake", "referral", "care", "triage", "clinical", "coord")):
        return "clinical_ops", "Clinical / Intake Team"
    if cp_note in ("Named contact", "Individual mailbox"):
        return "individual", "Direct Staff Contact"
    return "office", "Clinic Office / Front Desk"


def classify_specialty(row: dict) -> str:
    blob = " ".join(str(row.get(k) or "") for k in ("name", "category", "title", "email")).lower()
    if any(w in blob for w in ("billing", "rcm", "revenue cycle", "medical coding", "claims")):
        return "billing_rcm"
    if any(w in blob for w in ("hospice", "palliative")):
        return "hospice_palliative"
    if any(w in blob for w in ("cardio", "heart", "vascular", "arrhythmia")):
        return "cardiology"
    if any(w in blob for w in ("nephro", "renal", "kidney", "dialysis")):
        return "nephrology"
    if any(w in blob for w in ("endocrin", "diabet", "thyroid", "metabolic")):
        return "endocrinology"
    if any(w in blob for w in ("home health", "homecare", "home care", "visiting nurse", "home nursing", "in-home")):
        return "home_health"
    if any(w in blob for w in ("assisted living", "senior living", "memory care", "nursing home", "snf", "convalescent", "skilled nursing", "elderly")):
        return "senior_living_snf"
    if any(w in blob for w in ("mso", "ipa", "medical group", "health system", "health network", "integrated care", "aco")):
        return "group_mso_ipa"
    if any(w in blob for w in ("urgent care", "hospital", "emergency", "medical center")):
        return "urgent_hospital"
    return "primary_internal"


def is_clean_rpm_candidate(row: dict) -> tuple[bool, str]:
    em = (row.get("email") or "").strip().lower()
    if not em or " " in em or not EMAIL_RE.match(em):
        return False, "invalid_syntax"
    domain = em.split("@", 1)[1]
    parts = domain.split(".")
    if len(parts) >= 2 and parts[-1] == parts[-2]:
        return False, "doubled_tld_typo"
    if BAD_LOCAL_RE.match(em):
        return False, "role_or_system_address"
    if BAD_DOMAIN_RE.search(domain):
        return False, "directory_or_non_clinic_domain"
    blob = " ".join(str(row.get(k) or "") for k in ("name", "company", "category", "title"))
    if BAD_TEXT_RE.search(blob) or BAD_TEXT_RE.search(em.split("@", 1)[0]):
        return False, "non_clinic_junk"
    return True, "ok"


def assert_no_ai_tells(subject: str, body: str) -> None:
    if len(subject) > 68:
        raise ValueError(f"Subject too long ({len(subject)}): {subject}")
    for pat in AI_TELL_PATTERNS:
        if pat.search(subject):
            raise ValueError(f"AI tell or forbidden pattern in subject ({pat.pattern}): {subject}")
        if pat.search(body):
            raise ValueError(f"AI tell or forbidden pattern in body ({pat.pattern}): {body[:120]}")


def write_individual_email(row: dict, postal: str) -> dict:
    """Generate a tailored, plain-text, zero-link Email 1 strictly following /emails rules."""
    em = row["email"]
    org = clean_org_name(row.get("name", ""), em)
    cp_name, cp_note = extract_contact_person(row.get("contact_person", ""), em)
    role_key, role_label = infer_role(em, cp_note)
    spec = classify_specialty(row)
    spec_info = SPECIALTY_META[spec]
    site = spec_info["site"]

    if cp_name:
        greeting = f"Hi {cp_name},"
    elif role_key == "leadership":
        greeting = f"Hi {org} leadership team,"
    elif role_key == "billing":
        greeting = f"Hi {org} billing team,"
    elif role_key == "clinical_ops":
        greeting = f"Hi {org} clinical team,"
    else:
        greeting = f"Hi {org} team,"

    # Deterministic small variation based on email hash so identical specialties stay fresh
    variant = int(hashlib.md5(em.encode("utf-8")).hexdigest()[:4], 16) % 2
    zip_code = (row.get("zip_code") or "").strip()
    is_ca = zip_code.startswith("9") or "california" in (row.get("name") or "").lower() or "garden grove" in (row.get("name") or "").lower() or "orange county" in (row.get("name") or "").lower()
    ca_tag = " in California" if is_ca else ""

    if spec == "cardiology":
        subject = f"Home BP triage at {org}" if len(org) <= 28 else "Between-visit home BP triage"
        opening = (
            f"Cardiology teams like {org} often see high alert volume from home blood pressure cuffs "
            f"between office visits unless staff sort routine drift before a clinician reviews the chart."
            if variant == 0
            else f"At {org}, managing daily home blood pressure and weight logs usually falls hardest on "
            f"nursing staff between clinic appointments."
        )
        value = "We put together a 1-page Green, Amber, and Red escalation sheet that helps MAs handle routine readings and escalate true spikes."
        ask = "Would you like me to send that PDF over?"
        angle = "Cardiology between-visit BP triage"

    elif spec == "nephrology":
        subject = f"CKD blood pressure alerts for {org}" if len(org) <= 22 else "Home BP & weight alerts for renal care"
        opening = (
            f"Renal practices like {org} track tight blood pressure and weight shifts between visits, "
            f"and ungrouped home readings quickly turn into extra phone calls for the desk."
        )
        value = "We built a concise 1-page protocol mapping out routine trend checks versus same-day clinician escalation for CKD patients."
        ask = "Want me to reply with the PDF for your nurses to look over?"
        angle = "Nephrology BP/weight trend escalation"

    elif spec == "endocrinology":
        subject = "Daily glucose alerts between A1C visits"
        opening = (
            f"Between quarterly A1C checks, teams at {org} often spend too much time pulling scattered "
            f"glucose readings before an appointment."
        )
        value = "We drafted a short 1-page escalation checklist showing how outpatient teams flag meaningful drift under the CY2027 monitoring rules."
        ask = "Should I send over a copy?"
        angle = "Endocrinology glucose drift checklist"

    elif spec == "home_health":
        subject = (
            f"2027 California RPM rules for {org}" if (is_ca and len(org) <= 22)
            else "Post-discharge vitals under 2027 RPM rules"
        )
        if role_key in ("leadership", "partnerships"):
            opening = (
                f"Home health leaders at {org}{ca_tag} are planning around the CY2027 Medicare RPM device-code "
                f"adjustment (-21.1% nationally, $52.11 to $41.11 for CPT 99454/99445) while keeping "
                f"post-discharge monitoring sustainable for nurses."
            )
            value = "We summarized the 2027 California Noridian JE and Medi-Cal locality notes plus 2-15 day tracking rules on one page."
            ask = "Would that 1-page PDF help your planning at " + org + "?"
        else:
            opening = (
                f"When patients transition home from the hospital, home health teams at {org} "
                f"still need a clear way to catch blood pressure or weight spikes between skilled nursing visits."
            )
            value = "We put together a 1-page brief covering California 2027 RPM rules and a simple between-visit escalation checklist."
            ask = "Would you like me to send that PDF over?"
        angle = "Home health post-discharge & CA 2027 rules"

    elif spec == "hospice_palliative":
        subject = f"Low-burden vitals check-ins at {org}" if len(org) <= 24 else "Gentle home symptom & vitals check-ins"
        opening = (
            f"Hospice and palliative teams at {org} balance close symptom awareness with keeping "
            f"patients and families comfortable at home."
        )
        value = "We created a short 1-page overview on 2027 California care-monitoring documentation and lightweight home escalation workflows."
        ask = "Would it be useful if I emailed that 1-page brief?"
        angle = "Hospice/palliative low-burden monitoring"

    elif spec == "senior_living_snf":
        subject = f"Resident vitals escalation at {org}" if len(org) <= 24 else "Daily BP & SpO2 checks for senior care"
        opening = (
            f"Care teams at {org} watch dozens of residents each week, and catching early blood pressure "
            f"or oxygen changes before an ER transfer takes a clear escalation handoff."
        )
        value = "We compiled a 1-page guide covering resident triage tiers and CY2027 California care-monitoring reimbursement notes."
        ask = "May I send that 1-page PDF to your team?"
        angle = "Senior living/SNF early-warning escalation"

    elif spec == "billing_rcm":
        subject = "CY2027 CPT 99454 & 99445 billing brief"
        opening = (
            f"Because CMS adjusted national RPM device payment by -21.1% for CY2027 ($52.11 to $41.11 "
            f"on 99454/99445), billing teams supporting {org} are double-checking 2-15 day cohort "
            f"rules and 99470 short interactive time before claims go out."
        )
        value = "We condensed the CY2027 code updates and 14 pre-claim audit checks into a single printable sheet."
        ask = "Want me to send that PDF sheet over?"
        angle = "RCM/billing CY2027 CPT & 14-rule audit"

    elif spec == "group_mso_ipa":
        subject = (
            f"2027 RPM vendor scorecard for {org}" if len(org) <= 24
            else "CY2027 RPM clinic audit scorecard"
        )
        opening = (
            f"Multi-site medical groups like {org} face tighter CY2027 RPM margins after the "
            f"-21.1% national device-code update ($52.11 to $41.11), making audit-ready time tracking "
            f"and clean 2-15 day cohort reporting essential across sites."
        )
        value = "We put together a 1-page vendor evaluation scorecard covering pre-claim controls, MA workload, and California locality checks."
        ask = "Would you like me to share that scorecard PDF?"
        angle = "MSO/group vendor scorecard & margin defense"

    elif spec == "urgent_hospital":
        subject = f"Post-visit BP follow-up at {org}" if len(org) <= 26 else "After-visit blood pressure handoff"
        opening = (
            f"Patients discharged from {org} with elevated blood pressure often lose momentum "
            f"before connecting with primary care."
        )
        value = "We wrote a 1-page outpatient follow-up workflow outlining automated cuff checks and clear Red/Amber handoff thresholds."
        ask = "Would you like me to send the PDF over?"
        angle = "Urgent care/hospital post-visit handoff"

    else:  # primary_internal
        if role_key == "billing":
            subject = f"2027 RPM billing checklist for {org}" if len(org) <= 22 else "2027 RPM CPT 99445 & audit checklist"
            opening = (
                f"With CY2027 bringing the -21.1% national adjustment on CPT 99454/99445 ($52.11 to $41.11), "
                f"billing staff at {org} are reviewing 2-15 day cohorts and 14 pre-claim controls to prevent denials."
            )
            value = "I have a 1-page checklist covering those exact rules and California Noridian JE locality lookups."
            ask = "Should I email that PDF over?"
            angle = "Primary care billing checklist"
            site = "billing"
        elif role_key == "leadership":
            subject = f"2027 RPM margin check for {org}" if len(org) <= 24 else "CY2027 RPM margin & staffing brief"
            opening = (
                f"Clinic leaders at {org} heading into CY2027 are balancing the -21.1% national RPM "
                f"device-code change ($52.11 to $41.11) against medical assistant hours spent reviewing home logs."
            )
            value = "We built a concise 1-page summary covering 99445, 99470 short interactive time, and audit-ready triage steps."
            ask = "Want me to send that PDF for a quick look?"
            angle = "Primary care leadership margin brief"
            site = "buyers"
        else:
            subject = f"Home BP triage workflow for {org}" if len(org) <= 24 else "Sorting daily home BP alerts"
            opening = (
                f"Primary care offices like {org} often end up flooded with routine home blood pressure "
                f"readings unless MAs sort normal values before they reach the physician."
                if variant == 0
                else f"When patients send daily blood pressure readings to {org}, sorting urgent spikes "
                f"from routine check-ins takes a consistent MA protocol."
            )
            value = "We put together a 1-page Green, Amber, and Red triage protocol built specifically for small clinic teams."
            ask = "Would you like me to send that PDF over?"
            angle = "Primary care MA BP triage"

    # Separate opening and value into short scannable paragraphs + human sign-off
    body = (
        f"{greeting}\n\n"
        f"{opening}\n\n"
        f"{value}\n\n"
        f"{ask}\n\n"
        f"Best,\n"
        f"Minh Nguyen\n"
        f"EGlobalTelcare | {postal}\n"
        f'Reply "unsubscribe" to opt out of future emails.'
    )

    assert_no_ai_tells(subject, body)

    return {
        "site": site,
        "specialty": spec,
        "topic_label": spec_info["label"],
        "subject": subject,
        "body": body,
        "recipient_profile": {
            "org": org,
            "greeting": greeting,
            "role": role_label,
            "specialty": spec_info["label"],
            "angle": angle,
        },
    }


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
                if code_rcpt in (511, 550, 551, 552, 553, 554):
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
    ap.add_argument("--smtp-limit", type=int, default=200)
    ap.add_argument("--gmail-limit", type=int, default=200)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--no-smtp-probe", action="store_true")
    ap.add_argument("--reuse-cache", action="store_true", help="Reuse verified_pool.json if present")
    args = ap.parse_args()

    env = load_env(BASE / ".env")
    postal = env.get("RPM_POSTAL_ADDRESS") or DEFAULT_POSTAL
    cache_path = BASE / "verified_pool.json"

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
        ok, reason = is_clean_rpm_candidate(row)
        if not ok:
            rejected.append({
                "email": em,
                "name": row["name"],
                "category": row["category"],
                "reason": reason,
                "detail": f"Filtered by static RPM quality check ({reason})",
            })
            continue
        to_verify.append(row)

    cached_results: dict[str, dict] = {}
    if args.reuse_cache and cache_path.is_file():
        cached_results = json.loads(cache_path.read_text(encoding="utf-8"))

    verified_250: list[dict] = []
    mx_fallback: list[dict] = []
    need_probe = []
    for row in to_verify:
        if row["email"] in cached_results:
            merged = {**row, **{k: cached_results[row["email"]][k] for k in ("verify_status", "verify_detail", "mx_host")}}
            if merged["verify_status"] == "verified_smtp_250":
                verified_250.append(merged)
            elif merged["verify_status"] == "mx_valid_unprobed":
                mx_fallback.append(merged)
            else:
                rejected.append({
                    "email": merged["email"],
                    "name": merged["name"],
                    "category": merged["category"],
                    "reason": merged["verify_status"],
                    "detail": merged["verify_detail"],
                })
        else:
            need_probe.append(row)

    print(f"Loaded {len(seen)} unique candidates | static_rejected={len(rejected)} | cached={len(cached_results)} | probing={len(need_probe)}")

    if need_probe:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(verify_one, row, not args.no_smtp_probe) for row in need_probe]
            for fut in concurrent.futures.as_completed(futures):
                res = fut.result()
                cached_results[res["email"]] = {
                    "verify_status": res["verify_status"],
                    "verify_detail": res["verify_detail"],
                    "mx_host": res["mx_host"],
                }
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
        cache_path.write_text(json.dumps(cached_results, indent=2, ensure_ascii=False), encoding="utf-8")

    # Sort deterministically: clean_clinic_leads first, then higher-intent clinical specialties, then email
    spec_priority = {
        "cardiology": 0, "nephrology": 0, "endocrinology": 0, "billing_rcm": 0,
        "group_mso_ipa": 1, "primary_internal": 1, "home_health": 2,
        "senior_living_snf": 3, "hospice_palliative": 3, "urgent_hospital": 4,
    }
    def sort_key(r: dict):
        sp = classify_specialty(r)
        return (0 if r["source"] == "clean_clinic_leads_perm1.csv" else 1, spec_priority.get(sp, 5), r["email"])

    verified_250.sort(key=sort_key)
    mx_fallback.sort(key=sort_key)

    target_total = args.smtp_limit + args.gmail_limit
    deliverable = verified_250 + mx_fallback

    def interleave_by_specialty(rows: list[dict], limit: int) -> list[dict]:
        by_spec: dict[str, list[dict]] = {k: [] for k in SPECIALTY_META}
        for r in rows:
            by_spec[classify_specialty(r)].append(r)
        out: list[dict] = []
        spec_order = list(SPECIALTY_META.keys())
        while len(out) < min(limit, len(rows)):
            added = False
            for sp in spec_order:
                if by_spec[sp] and len(out) < limit:
                    out.append(by_spec[sp].pop(0))
                    added = True
            if not added:
                break
        return out

    # Strictly prefer verified_smtp_250 before falling back to mx_valid_unprobed
    interleaved = interleave_by_specialty(verified_250, target_total)
    if len(interleaved) < target_total:
        interleaved.extend(interleave_by_specialty(mx_fallback, target_total - len(interleaved)))

    batch_a: list[dict] = []  # SMTP -> info@rikkeiportal.io.vn (Brevo SMTP)
    batch_b: list[dict] = []  # Gmail -> work2307.contact@gmail.com (Gmail OAuth)

    for idx, r in enumerate(interleaved):
        email_pkg = write_individual_email(r, postal)
        item = {
            "email": r["email"],
            "rid": make_rid(r["email"]),
            "name": email_pkg["recipient_profile"]["org"],
            "raw_name": r["name"],
            "contact_person": r["contact_person"],
            "category": r["category"] or email_pkg["topic_label"],
            "site": email_pkg["site"],
            "specialty": email_pkg["specialty"],
            "topic_label": email_pkg["topic_label"],
            "subject": email_pkg["subject"],
            "body": email_pkg["body"],
            "recipient_profile": email_pkg["recipient_profile"],
            "verify_status": r["verify_status"],
            "verify_detail": r["verify_detail"],
            "mx_host": r["mx_host"],
            "status": "queued",
            "sent_at": None,
            "message_id": None,
            "error": None,
        }
        # Proportional balance so both mailboxes get an even mix across all specialties
        ratio_a = len(batch_a) / max(1, args.smtp_limit) if args.smtp_limit > 0 else 1.0
        ratio_b = len(batch_b) / max(1, args.gmail_limit) if args.gmail_limit > 0 else 1.0
        want_smtp = ratio_a <= ratio_b
        if want_smtp and len(batch_a) < args.smtp_limit:
            item["mailbox"] = "info@rikkeiportal.io.vn"
            item["provider"] = "smtp"
            batch_a.append(item)
        elif len(batch_b) < args.gmail_limit:
            item["mailbox"] = "work2307.contact@gmail.com"
            item["provider"] = "gmail"
            batch_b.append(item)
        elif len(batch_a) < args.smtp_limit:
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
    (BASE / "batch_monday_300.json").write_text(json.dumps(batch_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    # Also overwrite legacy filename so send_vps_campaign.py picks it up seamlessly
    (BASE / "batch_monday_200.json").write_text(json.dumps(batch_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    (BASE / "rejected_emails.json").write_text(json.dumps(rejected, indent=2, ensure_ascii=False), encoding="utf-8")

    with (BASE / "rejected_emails.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["email", "name", "category", "reason", "detail"])
        w.writeheader()
        w.writerows(rejected)

    # Demo showcase: 1 real tailored email per specialty that has >=1 recipient
    demos = []
    all_selected = batch_a + batch_b
    for sp_key, sp_meta in SPECIALTY_META.items():
        items_sp = [x for x in all_selected if x["specialty"] == sp_key]
        if not items_sp:
            continue
        sample = items_sp[0]
        demos.append({
            "site": sp_key,
            "label": sp_meta["label"],
            "subject": sample["subject"],
            "reply_to": sample["mailbox"],
            "body": sample["body"],
            "count": len(items_sp),
            "sample_recipient": f"{sample['recipient_profile']['org']} <{sample['email']}>",
            "sample_role": sample["recipient_profile"]["role"],
            "sample_angle": sample["recipient_profile"]["angle"],
            "sample_mailbox": sample["mailbox"],
        })

    # Include full personalized subject, body & recipient_profile in campaign_demo.json
    # so Analytics UI lets user click ANY of the 300 rows and preview their exact email.
    def ui_item(x: dict) -> dict:
        return {
            "email": x["email"],
            "rid": x["rid"],
            "name": x["name"],
            "category": x["category"],
            "site": x["site"],
            "specialty": x["specialty"],
            "topic_label": x["topic_label"],
            "mailbox": x["mailbox"],
            "provider": x["provider"],
            "subject": x["subject"],
            "body": x["body"],
            "recipient_profile": x["recipient_profile"],
            "verify_status": x["verify_status"],
            "verify_detail": x["verify_detail"],
            "mx_host": x["mx_host"],
            "status": x["status"],
            "sent_at": x["sent_at"],
            "error": x["error"],
        }

    spec_counts = dict(Counter(x["topic_label"] for x in all_selected))
    demo_payload = {
        "updated_at": now_iso,
        "status": "DEMO_READY_NOT_SENT",
        "scheduled_label": f"Thứ 2 (8:00 AM CA / 23:00 VN) · Cá nhân hóa từng người (/emails) · {len(batch_a)} SMTP + {len(batch_b)} Gmail",
        "summary": {
            "total_candidates": len(seen),
            "verified_smtp_250": len(verified_250),
            "mx_valid_unprobed": len(mx_fallback),
            "total_deliverable": len(deliverable),
            "rejected_count": len(rejected),
            "rejected_reasons": reason_counts,
            "specialty_counts": spec_counts,
            "batch_a_total": len(batch_a),
            "batch_b_total": len(batch_b),
            "batch_a_sent": 0,
            "batch_b_sent": 0,
            "total_queued": len(batch_a) + len(batch_b),
            "total_sent": 0,
            "total_failed": 0,
        },
        "demos": demos,
        "batch_a_smtp": [ui_item(x) for x in batch_a],
        "batch_b_gmail": [ui_item(x) for x in batch_b],
        "rejected": rejected,
    }
    (BASE / "campaign_demo.json").write_text(json.dumps(demo_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    private_mirror = pathlib.Path("/home/minhnguyen/web/eglobaltelecare.com/private/campaign_demo.json")
    if private_mirror.parent.is_dir():
        private_mirror.write_text(json.dumps(demo_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print("=== VERIFICATION & PERSONALIZATION SUMMARY ===")
    print(f"Total unique candidates : {len(seen)}")
    print(f"Verified SMTP 250       : {len(verified_250)}")
    print(f"MX valid (greylist/t/o) : {len(mx_fallback)}")
    print(f"Rejected (total)        : {len(rejected)} | reasons={reason_counts}")
    print(f"Specialty mix ({len(all_selected)})     : {spec_counts}")
    print(f"Batch A (SMTP info@)    : {len(batch_a)}")
    print(f"Batch B (Gmail work2307): {len(batch_b)}")
    print(f"No-AI-Tells check       : PASSED on all {len(all_selected)} tailored emails")
    print("Saved: batch_monday_300.json, batch_monday_200.json, rejected_emails.csv, rejected_emails.json, campaign_demo.json")


if __name__ == "__main__":
    main()
