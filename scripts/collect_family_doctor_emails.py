#!/usr/bin/env python3
"""Collect clean, MX-verified emails for Family Doctors / Primary Care around 92845 & Orange County, CA.

Implements:
- Method 1: DataForSEO Google Maps + strict Family-Doctor filter + website crawl
- Method 3: DataForSEO Google SERP email dorking + non-directory page crawl
- Companion export: Free CMS NPPES Family Medicine doctors across nearby ZIPs (ready for Method 2)
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from sellbird.collectors.discover import (
    DataForSEOMaps,
    DataForSEOSerp,
    DiscoveryQuery,
    normalize_domain,
)
from sellbird.collectors.people import emails_on_page, find_people, menu_links
from sellbird.config import load_env
from sellbird.integrations.email_finder import get_mx_host

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
XLSX_PATH = Path(
    "/home/nguyen-son-minh/Downloads/MINHDANG/_US RPM clinic business emails — 2026-12-16.xlsx"
)

OUT_CSV = DATA_DIR / "family_doctors_oc_emails.csv"
OUT_TXT = DATA_DIR / "family_doctors_oc_emails_only.txt"
OUT_NPPES_CSV = DATA_DIR / "nppes_family_doctors_oc_for_method2.csv"
OUT_IMPORT_CSV = DATA_DIR / "sellbird_family_doctors_import.csv"

EXPAND_OC_MAPS_QUERIES: tuple[tuple[str, str, str], ...] = (
    ("Family doctor Irvine CA", "Irvine, CA", "33.6846,-117.8265,20"),
    ("Primary care clinic Irvine CA", "Irvine, CA", "33.6846,-117.8265,20"),
    ("Family medicine Costa Mesa CA", "Costa Mesa, CA", "33.6411,-117.9187,20"),
    ("Family practice physician Newport Beach CA", "Newport Beach, CA", "33.6189,-117.9298,20"),
    ("Family doctor Tustin CA", "Tustin, CA", "33.7458,-117.8262,20"),
    ("Family medicine Fullerton CA", "Fullerton, CA", "33.8704,-117.9242,20"),
    ("Family doctor Buena Park CA", "Buena Park, CA", "33.8675,-117.9981,20"),
    ("Family medicine Brea Yorba Linda CA", "Brea, CA", "33.9167,-117.9001,20"),
    ("Family practice physician Mission Viejo CA", "Mission Viejo, CA", "33.6000,-117.6720,20"),
    ("Primary care physician Laguna Hills CA", "Laguna Hills, CA", "33.5997,-117.7100,20"),
    ("Family doctor Long Beach CA", "Long Beach, CA", "33.7701,-118.1937,20"),
    ("Internal medicine clinic Long Beach CA", "Long Beach, CA", "33.7701,-118.1937,20"),
    ("Family medicine Cerritos Norwalk CA", "Cerritos, CA", "33.8583,-118.0648,20"),
    ("Family doctor Downey Lakewood CA", "Downey, CA", "33.9401,-118.1332,20"),
    ("Family practice physician Torrance CA", "Torrance, CA", "33.8358,-118.3406,20"),
    ("Family doctor San Clemente CA", "San Clemente, CA", "33.4270,-117.6120,20"),
)

MAPS_QUERIES: tuple[tuple[str, str, str], ...] = (
    ("Family doctor 92845", "Garden Grove, CA 92845", "33.7739,-117.9977,20"),
    ("Family medicine clinic Garden Grove CA", "Garden Grove, CA", "33.7739,-117.9977,20"),
    ("Primary care physician Westminster CA", "Westminster, CA", "33.7513,-117.9939,20"),
    ("Family practice physician Fountain Valley CA", "Fountain Valley, CA", "33.7092,-117.9537,20"),
    ("Family doctor Cypress Los Alamitos CA", "Los Alamitos, CA", "33.8031,-118.0726,20"),
    ("Family medicine Anaheim CA", "Anaheim, CA", "33.8366,-117.9143,20"),
    ("Family practice physician Santa Ana CA", "Santa Ana, CA", "33.7455,-117.8677,20"),
    ("Family doctor Orange CA", "Orange, CA", "33.7879,-117.8531,20"),
    ("Primary care clinic Huntington Beach CA", "Huntington Beach, CA", "33.6595,-117.9988,20"),
    ("Internal medicine doctor Garden Grove Westminster CA", "Garden Grove, CA", "33.7739,-117.9977,20"),
)

SERP_DORK_QUERIES: tuple[str, ...] = (
    '"family practice" ("Garden Grove" OR "Westminster" OR "Stanton") ("@gmail.com" OR "@yahoo.com" OR "email")',
    '"family medicine" ("Garden Grove" OR "92845" OR "Fountain Valley" OR "Cypress") ("@" OR "contact")',
    '"primary care" ("Garden Grove" OR "Orange County") ("office@" OR "admin@" OR "info@")',
    '"bác sĩ gia đình" ("Garden Grove" OR "Westminster" OR "Orange County" OR "Little Saigon") ("@" OR "email")',
    '"internal medicine" ("Garden Grove" OR "Westminster" OR "Anaheim" OR "Santa Ana") ("@gmail.com" OR "@yahoo.com" OR "office@" OR "info@")',
    '"family doctor" ("Orange County" OR "Huntington Beach" OR "Anaheim" OR "Orange CA") ("@gmail.com" OR "info@" OR "admin@")',
)

NPPES_ZIPS: tuple[str, ...] = (
    "92845",
    "92840",
    "92841",
    "92843",
    "92844",
    "92683",
    "90680",
    "90720",
    "92708",
)

FALLBACK_PATHS: tuple[str, ...] = (
    "/contact",
    "/contact-us",
    "/about",
    "/about-us",
    "/providers",
    "/our-doctors",
    "/physicians",
    "/team",
)

REJECT_BIZ_SUBSTRINGS: tuple[str, ...] = (
    "dentist",
    "dental",
    "orthodont",
    "vet ",
    "veterinar",
    "animal",
    "pet ",
    "equine",
    "chiropract",
    "optometr",
    "eye ",
    "vision",
    "pilates",
    "piercing",
    "park",
    "insurance",
    "oil change",
    "auto ",
    "window",
    "food bank",
    "school",
    "college",
    "apartment",
    "salon",
    "spa",
    "beauty",
    "restaurant",
    "pharmacy",
    "acupuncture",
    "physical therapy",
    "podiatr",
    "dermatolog",
    "plastic surg",
    "cosmetic",
    "pediatric",
)

KEEP_BIZ_SUBSTRINGS: tuple[str, ...] = (
    "family",
    "primary care",
    "internal medicine",
    "internist",
    "general pract",
    "medical clinic",
    "medical group",
    "medical office",
    "doctor",
    "physician",
    "health center",
    "urgent care",
)
KEEP_BIZ_WORDS_RE = re.compile(r"\b(md|do)\b", re.IGNORECASE)

SKIP_SERP_DOMAINS: tuple[str, ...] = (
    "yelp.com",
    "healthgrades.com",
    "zocdoc.com",
    "webmd.com",
    "vitals.com",
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "youtube.com",
    "mapquest.com",
    "yellowpages.com",
    "npidb.org",
    "npino.com",
    "hipaaspace.com",
    "sharecare.com",
    "doximity.com",
    "usnews.com",
    "wikipedia.org",
    "reddit.com",
    "tiktok.com",
)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
BAD_EXTENSIONS = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".css", ".js")

JUNK_EXACT = {
    "you@practice.com",
    "you@yourpractice.com",
    "user@domain.com",
    "email@domain.com",
    "email@address.com",
    "name@domain.com",
    "name@email.com",
    "info@domain.com",
    "info@example.com",
    "your@email.com",
    "filler@godaddy.com",
    "john@doe.com",
    "test@test.com",
}
JUNK_DOMAINS = (
    "example.com",
    "sentry.io",
    "wixpress.com",
    "ingest.sentry.io",
    "domain.com",
    "practice.com",
    "email.com",
    "yodle.com",
    "godaddy.com",
    "squarespace.com",
    "wordpress.com",
    "wix.com",
    "mysite.com",
    "mbc.ca.gov",
)
BAD_EMAIL_TOKENS = {
    "noreply",
    "donotreply",
    "privacy",
    "privacyofficer",
    "records",
    "recordrequest",
    "medicalrecords",
    "recordsretention",
    "webmaster",
    "directoryupdate",
    "unsubscribe",
    "abuse",
    "postmaster",
    "hostmaster",
    "mailer",
    "daemon",
    "careers",
    "career",
    "jobs",
    "job",
    "recruit",
    "recruiting",
    "hr",
    "media",
    "press",
    "marketing",
    "procurement",
    "legal",
    "compliance",
    "test",
    "techsupport",
    "feedback",
    "strategicsourcing",
    "licensecheck",
    "phpprcontactus",
    "dental",
}
BAD_EMAIL_SUBSTR = (
    "no-reply",
    "noreply",
    "donotreply",
    "mailer-daemon",
    "recordrequest",
    "medicalrecords",
    "recordsretention",
    "privacyofficer",
    "directoryupdate",
    "unsubscribe",
)

PERSONAL_DOMAINS = {
    "gmail.com",
    "yahoo.com",
    "aol.com",
    "hotmail.com",
    "outlook.com",
    "icloud.com",
    "sbcglobal.net",
    "att.net",
    "verizon.net",
    "cox.net",
    "msn.com",
    "ymail.com",
    "live.com",
    "me.com",
}

HIGH_TOKENS = {
    "admin",
    "administrator",
    "office",
    "manager",
    "director",
    "billing",
    "rcm",
    "practice",
    "exec",
    "executive",
    "founder",
    "owner",
    "ceo",
    "coo",
}
MEDIUM_TOKENS = {
    "info",
    "contact",
    "hello",
    "frontdesk",
    "reception",
    "general",
    "clinic",
    "center",
    "dr",
    "care",
    "patient",
    "patients",
    "appointment",
    "appointments",
    "schedule",
    "team",
    "mail",
}


def _load_existing_xlsx_emails(xlsx_path: Path) -> set[str]:
    """Read-only extraction of existing emails from Tong_hop (col H) and Quanh 92845 (OC) (col F)."""
    if not xlsx_path.exists():
        return set()
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    existing: set[str] = set()
    with zipfile.ZipFile(xlsx_path, "r") as z:
        strings: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            ss = ET.fromstring(z.read("xl/sharedStrings.xml"))
            strings = ["".join(si.itertext()) for si in ss.findall(".//s:si", ns)]

        for sheet_xml, email_col in (
            ("xl/worksheets/sheet1.xml", "H"),
            ("xl/worksheets/sheet4.xml", "F"),
        ):
            if sheet_xml not in z.namelist():
                continue
            ws = ET.fromstring(z.read(sheet_xml))
            for r in ws.findall(".//s:row", ns)[1:]:
                for c in r.findall("s:c", ns):
                    col = "".join(ch for ch in c.attrib.get("r", "") if ch.isalpha())
                    if col != email_col:
                        continue
                    t = c.attrib.get("t")
                    v = c.find("s:v", ns)
                    isel = c.find("s:is", ns)
                    val = ""
                    if v is not None and v.text is not None:
                        val = strings[int(v.text)] if t == "s" else v.text
                    elif isel is not None:
                        val = "".join(isel.itertext())
                    val = val.strip().lower()
                    if "@" in val:
                        existing.add(val)
    return existing


def _is_target_family_biz(name: str, category: str) -> bool:
    text = f"{category} {name}".lower()
    # Reject explicit non-target specialties & noise (avoid false match on "vet" in "vietnamese" etc.)
    if any(sub in text for sub in REJECT_BIZ_SUBSTRINGS):
        return False
    if re.search(r"\b(vet|vets|pet|pets|spa|spas|park)\b", text):
        return False
    if any(sub in text for sub in KEEP_BIZ_SUBSTRINGS):
        return True
    return bool(KEEP_BIZ_WORDS_RE.search(text))


def _is_clean_email(addr: str) -> bool:
    em = (addr or "").strip().lower().strip(".,;:()<>[]\"'")
    if not em or "@" not in em or em in JUNK_EXACT:
        return False
    if not EMAIL_RE.fullmatch(em):
        return False
    if any(em.endswith(ext) for ext in BAD_EXTENSIONS):
        return False
    local, _, domain = em.partition("@")
    if not local or not domain or "." not in domain:
        return False
    if re.search(r"\.(com|org|net|edu|gov)\.\1$", domain):
        return False
    if any(domain == d or domain.endswith(f".{d}") for d in JUNK_DOMAINS):
        return False
    if any(sub in local for sub in BAD_EMAIL_SUBSTR):
        return False
    tokens = {t for t in re.split(r"[._\-+0-9]+", local) if t}
    if tokens & BAD_EMAIL_TOKENS:
        return False
    return True


def _classify_priority(email: str) -> str:
    local, _, domain = email.lower().partition("@")
    tokens = {t for t in re.split(r"[._\-+0-9]+", local) if t}
    if tokens & HIGH_TOKENS:
        return "high"
    if domain in PERSONAL_DOMAINS:
        return "low"
    if tokens & MEDIUM_TOKENS:
        return "medium"
    return "low"


def _extract_zip(address: str) -> str:
    m = re.search(r"\b(9\d{4})\b", address or "")
    return m.group(1) if m else ""


def _is_skipped_serp_domain(url_or_domain: str) -> bool:
    d = normalize_domain(url_or_domain)
    if not d:
        return True
    return any(d == s or d.endswith(f".{s}") for s in SKIP_SERP_DOMAINS)


def _extract_emails_from_text(text: str) -> list[str]:
    out: list[str] = []
    if not text:
        return out
    for m in EMAIL_RE.findall(text):
        em = m.strip().lower()
        if _is_clean_email(em) and em not in out:
            out.append(em)
    for em in emails_on_page(text):
        em_l = em.strip().lower()
        if _is_clean_email(em_l) and em_l not in out:
            out.append(em_l)
    return out


async def _crawl_website(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    website: str,
    domain: str,
    max_pages: int = 10,
) -> tuple[list[str], str]:
    """Fetch homepage + contact/about/provider pages to extract emails and contact name."""
    if not website:
        return [], ""

    async with sem:
        pages: list[tuple[str, str]] = []
        found_emails: list[str] = []

        def collect(url: str, body: str) -> None:
            pages.append((url, body))
            for e in emails_on_page(body):
                e_l = e.strip().lower()
                if _is_clean_email(e_l) and e_l not in found_emails:
                    found_emails.append(e_l)

        base = website if website.startswith(("http://", "https://")) else f"https://{website}"
        home_html = ""
        home_url = base
        try:
            r = await client.get(base, follow_redirects=True, timeout=8.0)
            if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
                home_html = r.text
                home_url = str(r.url)
                collect(home_url, home_html)
        except Exception:
            return [], ""

        targets: list[str] = []
        if home_html:
            targets.extend(menu_links(home_html, home_url, limit=6))
        seen = {home_url.rstrip("/"), *(u.rstrip("/") for u in targets)}
        for path in FALLBACK_PATHS:
            cand = urljoin(home_url.rstrip("/") + "/", path.lstrip("/"))
            if cand.rstrip("/") not in seen:
                seen.add(cand.rstrip("/"))
                targets.append(cand)

        for url in targets[: max(0, max_pages - 1)]:
            try:
                r = await client.get(url, follow_redirects=True, timeout=8.0)
                if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
                    collect(str(r.url), r.text)
            except Exception:
                continue

        # Cap franchise sites (>12 emails) to the first relevant local email; else max 5
        if len(found_emails) > 12:
            found_emails = found_emails[:1]
        else:
            found_emails = found_emails[:5]

        contact = ""
        try:
            people = find_people(pages, domain or normalize_domain(home_url))
            if people:
                p = people[0]
                full = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
                title = p.get("title") or ""
                contact = f"{full} ({title})" if title else full
        except Exception:
            contact = ""

        return found_emails, contact


async def _fetch_nppes_family_doctors(client: httpx.AsyncClient) -> list[dict[str, str]]:
    """Fetch free CMS NPPES Family Medicine doctors/practices across nearby ZIPs."""
    seen_npi: set[str] = set()
    rows: list[dict[str, str]] = []
    url = "https://npiregistry.cms.hhs.gov/api/"

    for z in NPPES_ZIPS:
        try:
            r = await client.get(
                url,
                params={
                    "version": "2.1",
                    "taxonomy_description": "Family Medicine",
                    "postal_code": z,
                    "limit": 50,
                },
                timeout=15.0,
            )
            r.raise_for_status()
            data = r.json()
        except Exception as exc:
            print(f"[NPPES] ZIP {z} error: {exc}")
            continue

        for item in data.get("results") or []:
            npi = str(item.get("number") or "").strip()
            if not npi or npi in seen_npi:
                continue
            seen_npi.add(npi)

            basic = item.get("basic") or {}
            enum_type = item.get("enumeration_type") or ""
            org = (basic.get("organization_name") or "").strip()
            if enum_type == "NPI-1":
                parts = [
                    (basic.get("first_name") or "").strip().title(),
                    (basic.get("middle_name") or "").strip().title(),
                    (basic.get("last_name") or "").strip().title(),
                ]
                name = " ".join(p for p in parts if p)
                cred = (basic.get("credential") or "").strip()
                if cred:
                    name = f"{name}, {cred}"
            else:
                name = org

            # Prefer LOCATION address over MAILING
            addrs = item.get("addresses") or []
            loc = next((a for a in addrs if a.get("address_purpose") == "LOCATION"), addrs[0] if addrs else {})
            street = " ".join(
                p for p in ((loc.get("address_1") or "").strip(), (loc.get("address_2") or "").strip()) if p
            )
            city = (loc.get("city") or "").strip().title()
            state = (loc.get("state") or "").strip().upper()
            pzip = str(loc.get("postal_code") or "").strip()[:5]
            phone = (loc.get("telephone_number") or "").strip()

            taxonomies = item.get("taxonomies") or []
            prim_tax = next((t for t in taxonomies if t.get("primary")), taxonomies[0] if taxonomies else {})
            tax_desc = (prim_tax.get("desc") or "").strip()

            rows.append(
                {
                    "npi": npi,
                    "name": name,
                    "organization": org,
                    "taxonomy": tax_desc,
                    "phone": phone,
                    "address": street,
                    "city": city,
                    "state": state,
                    "zip_code": pzip,
                }
            )

    return rows


def _dedupe_biz_key(biz: Any) -> str:
    if biz.domain:
        return f"d:{biz.domain}"
    norm = re.sub(r"[^a-z0-9]", "", (biz.name or "").lower())
    return f"n:{norm}"


def _parse_contact_person(contact: str) -> tuple[str, str, str]:
    """Extract (first_name, last_name, title) only if contact looks like a real human name."""
    raw = (contact or "").strip()
    if not raw:
        return "", "", ""
    title = ""
    name_part = raw
    m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", raw)
    if m:
        name_part = m.group(1).strip()
        title = m.group(2).strip()

    low_name = name_part.lower()
    low_title = title.lower()
    bad_markers = (
        "office",
        "clinic",
        "center",
        "group",
        "health",
        "medical",
        "hospital",
        "care",
        "practice",
        "family",
        "firm name",
        "attorney",
        "nephrology",
        "beach",
        "irvine",
        "anaheim",
        "westminster",
        "garden grove",
        "orange",
        "tustin",
        "fullerton",
        "costa mesa",
        "newport",
        "long beach",
        "cerritos",
        "torrance",
        "downey",
        "bella terra",
        "unknown",
        "team",
        "staff",
        "admin",
        "support",
        "is the medical director",
    )
    if any(b in low_name for b in bad_markers) or "attorney phone" in low_title:
        return "", "", ""

    # Strip leading Dr./Reverend and trailing credentials (, MD, DO, etc.)
    cleaned = re.sub(r"^(?:dr\.?|reverend|rev\.?)\s+", "", name_part, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r",\s*(?:m\.?d\.?|d\.?o\.?|d\.?d\.?s\.?|d\.?m\.?d\.?|n\.?p\.?|p\.?a\.?(?:-c)?|m\.?b\.?a\.?|r\.?d\.?|ph\.?d\.?).*$", "", cleaned, flags=re.IGNORECASE).strip()
    parts = [p for p in cleaned.split() if re.fullmatch(r"[A-Za-z][A-Za-z.'\-]*", p)]
    if len(parts) < 2 or len(parts) > 4:
        return "", "", ""
    # Skip if title looks like another person's name (e.g. "Cindy Vu, DMD")
    if re.search(r"\b(dmd|dds)\b", low_title):
        return "", "", ""
    return parts[0], " ".join(parts[1:]), title[:120]


def write_sellbird_import_csv(final_rows: list[dict[str, Any]], out_path: Path = OUT_IMPORT_CSV) -> int:
    """Write Sellbird-ready import CSV using exact headers (never 'name')."""
    fields = ["email", "company", "first_name", "last_name", "title", "phone"]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in final_rows:
            first, last, title = _parse_contact_person(str(r.get("contact_person", "")))
            writer.writerow(
                {
                    "email": r["email"],
                    "company": (r.get("name") or "").strip()[:200],
                    "first_name": first,
                    "last_name": last,
                    "title": title,
                    "phone": (r.get("phone") or "").strip()[:40],
                }
            )
    return len(final_rows)


async def main(expand_oc: bool = False) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    env = load_env().model_dump()
    existing_xlsx = _load_existing_xlsx_emails(XLSX_PATH)
    print(f"Loaded {len(existing_xlsx)} existing emails from workbook (read-only check).")

    dfs_maps = DataForSEOMaps()
    dfs_serp = DataForSEOSerp()
    total_cost = 0.0
    maps_cost = 0.0
    serp_cost = 0.0

    # email -> record dict
    records_by_email: dict[str, dict[str, Any]] = {}
    method_sets: dict[str, set[str]] = {}
    already_crawled_domains: set[str] = set()
    preverified_mx_domains: set[str] = set()

    if expand_oc and OUT_CSV.exists():
        with OUT_CSV.open(newline="", encoding="utf-8") as f:
            prev_rows = list(csv.DictReader(f))
        for r in prev_rows:
            em = (r.get("email") or "").strip().lower()
            if not _is_clean_email(em):
                continue
            dom = normalize_domain(r.get("website") or r.get("domain") or "")
            if dom:
                already_crawled_domains.add(dom)
            if str(r.get("email_mx_valid", "")).lower() == "true":
                preverified_mx_domains.add(em.rpartition("@")[2])
            ms = [m.strip() for m in (r.get("source_method") or "method1").split("+") if m.strip()]
            method_sets[em] = set(ms)
            records_by_email[em] = {
                "_primary_method": ms[0] if ms else "method1",
                "email": em,
                "priority": (r.get("priority") or _classify_priority(em)).strip(),
                "name": (r.get("name") or "").strip(),
                "contact_person": (r.get("contact_person") or "").strip(),
                "phone": (r.get("phone") or "").strip(),
                "domain": (r.get("domain") or em.rpartition("@")[2]).strip(),
                "website": (r.get("website") or "").strip(),
                "address": (r.get("address") or "").strip(),
                "zip_code": (r.get("zip_code") or "").strip(),
                "category": (r.get("category") or "").strip(),
                "source_url": (r.get("source_url") or "").strip(),
                "query": (r.get("query") or "").strip(),
            }
        print(
            f"Expand-OC mode: loaded {len(records_by_email)} existing MX-valid emails "
            f"({len(already_crawled_domains)} already-crawled domains will be skipped)."
        )

    def add_record(
        email: str,
        method: str,
        name: str,
        contact_person: str,
        phone: str,
        domain: str,
        website: str,
        address: str,
        zip_code: str,
        category: str,
        source_url: str,
        query_label: str,
    ) -> None:
        em = email.strip().lower()
        if not _is_clean_email(em):
            return
        method_sets.setdefault(em, set()).add(method)
        if em in records_by_email:
            # Prefer Method 1 metadata when both find the same email
            if method == "method1" and records_by_email[em]["_primary_method"] != "method1":
                records_by_email[em].update(
                    {
                        "_primary_method": "method1",
                        "name": name or records_by_email[em]["name"],
                        "contact_person": contact_person or records_by_email[em]["contact_person"],
                        "phone": phone or records_by_email[em]["phone"],
                        "domain": domain or records_by_email[em]["domain"],
                        "website": website or records_by_email[em]["website"],
                        "address": address or records_by_email[em]["address"],
                        "zip_code": zip_code or records_by_email[em]["zip_code"],
                        "category": category or records_by_email[em]["category"],
                    }
                )
            return

        records_by_email[em] = {
            "_primary_method": method,
            "email": em,
            "priority": _classify_priority(em),
            "name": name,
            "contact_person": contact_person,
            "phone": phone,
            "domain": domain or em.rpartition("@")[2],
            "website": website,
            "address": address,
            "zip_code": zip_code,
            "category": category,
            "source_url": source_url,
            "query": query_label,
        }

    async with httpx.AsyncClient(
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; SellbirdLeadFinder/1.0)"},
    ) as client:
        # ------------------------------------------------------------------
        # METHOD 1: DataForSEO Maps + strict family-doctor filter + crawl
        # ------------------------------------------------------------------
        maps_queries = EXPAND_OC_MAPS_QUERIES if expand_oc else MAPS_QUERIES
        print(f"\n=== METHOD 1: DataForSEO Maps Discovery ({len(maps_queries)} queries) ===")
        raw_businesses: dict[str, Any] = {}
        raw_total = 0
        skipped_crawled = 0
        for term, location, coord in maps_queries:
            q = DiscoveryQuery(term=term, location=location, coordinate=coord, depth=100)
            try:
                found = await dfs_maps.fetch(client, env, q)
                cost = float(getattr(dfs_maps, "last_cost", 0.0) or 0.0)
                maps_cost += cost
                total_cost += cost
                raw_total += len(found)
                kept = 0
                for biz in found:
                    if not biz.website:
                        continue
                    if not _is_target_family_biz(biz.name or "", biz.category or ""):
                        continue
                    dom = biz.domain or normalize_domain(biz.website or "")
                    if expand_oc and dom and dom in already_crawled_domains:
                        skipped_crawled += 1
                        continue
                    k = _dedupe_biz_key(biz)
                    if k not in raw_businesses:
                        raw_businesses[k] = (biz, term)
                        kept += 1
                print(f"  [Maps] {term!r}: {len(found)} raw -> {kept} new target clinics (cost=${cost:.4f})")
            except httpx.HTTPStatusError as exc:
                print(f"  [Maps ERROR] {term!r}: HTTP {exc.response.status_code} {exc.response.text[:200]}")
                if exc.response.status_code in (401, 402):
                    raise SystemExit(f"DataForSEO auth/payment error ({exc.response.status_code}); stopping.")
            except Exception as exc:
                print(f"  [Maps ERROR] {term!r}: {exc}")

        print(
            f"Method 1 filtered unique target clinics with websites: {len(raw_businesses)} "
            f"(from {raw_total} raw results, skipped_already_crawled={skipped_crawled}, maps_cost=${maps_cost:.4f})"
        )

        sem = asyncio.Semaphore(15)

        async def crawl_one_biz(entry: tuple[Any, str]) -> tuple[Any, str, list[str], str]:
            biz, term = entry
            emails, contact = await _crawl_website(client, sem, biz.website, biz.domain, max_pages=10)
            return biz, term, emails, contact

        crawl_results = await asyncio.gather(*(crawl_one_biz(e) for e in raw_businesses.values()))
        m1_emails_count = 0
        for biz, term, emails, contact in crawl_results:
            for em in emails:
                m1_emails_count += 1
                add_record(
                    email=em,
                    method="method1",
                    name=(biz.name or "").strip(),
                    contact_person=contact,
                    phone=(biz.phone or "").strip(),
                    domain=biz.domain or normalize_domain(biz.website or ""),
                    website=(biz.website or "").strip(),
                    address=(biz.address or "").strip(),
                    zip_code=_extract_zip(biz.address or ""),
                    category=(biz.category or "").strip(),
                    source_url=(biz.website or "").strip(),
                    query_label=term,
                )
        print(f"Method 1 extracted {m1_emails_count} clean email hits (unique total so far: {len(records_by_email)})")

        # ------------------------------------------------------------------
        # METHOD 3: DataForSEO Google SERP email dorking + page crawl
        # ------------------------------------------------------------------
        nppes_rows: list[dict[str, str]] = []
        if not expand_oc:
            print("\n=== METHOD 3: DataForSEO Google SERP Email Dorking ===")
            serp_pages_to_crawl: dict[str, tuple[str, str, str]] = {}  # url -> (title, query, domain)
            serp_snippet_hits = 0

            for kw in SERP_DORK_QUERIES:
                try:
                    items = await dfs_serp._post(
                        client,
                        env,
                        "serp/google/organic/live/advanced",
                        {
                            "keyword": kw,
                            "language_code": "en",
                            "location_code": 2840,
                            "depth": 20,
                            "device": "desktop",
                        },
                    )
                    cost = float(getattr(dfs_serp, "last_cost", 0.0) or 0.0)
                    serp_cost += cost
                    total_cost += cost
                    organic = [it for it in items if it.get("type") == "organic"]
                    print(f"  [SERP] {kw[:65]!r}... -> {len(organic)} organic items (cost=${cost:.4f})")

                    for it in organic:
                        url = (it.get("url") or "").strip()
                        title = (it.get("title") or "").strip()
                        domain = normalize_domain(it.get("domain") or url)
                        blob = " ".join(
                            str(it.get(k) or "")
                            for k in ("title", "description", "snippet", "extended_snippet")
                        )
                        for em in _extract_emails_from_text(blob):
                            serp_snippet_hits += 1
                            add_record(
                                email=em,
                                method="method3",
                                name=title,
                                contact_person="",
                                phone="",
                                domain=domain,
                                website=url,
                                address="",
                                zip_code=_extract_zip(blob),
                                category="SERP email dork",
                                source_url=url,
                                query_label=kw,
                            )
                        if url and not _is_skipped_serp_domain(url):
                            parsed = urlparse(url)
                            if not any(url.lower().endswith(ext) for ext in (".pdf", ".doc", ".docx")):
                                if url not in serp_pages_to_crawl:
                                    serp_pages_to_crawl[url] = (title, kw, domain or parsed.netloc)
                except httpx.HTTPStatusError as exc:
                    print(f"  [SERP ERROR] {kw[:60]!r}: HTTP {exc.response.status_code} {exc.response.text[:200]}")
                    if exc.response.status_code in (401, 402):
                        raise SystemExit(f"DataForSEO auth/payment error ({exc.response.status_code}); stopping.")
                except Exception as exc:
                    print(f"  [SERP ERROR] {kw[:60]!r}: {exc}")

            print(
                f"Method 3 snippet hits={serp_snippet_hits}, "
                f"non-directory URLs queued for crawl={len(serp_pages_to_crawl)}, serp_cost=${serp_cost:.4f}"
            )

            async def crawl_serp_url(item: tuple[str, tuple[str, str, str]]) -> tuple[str, str, str, str, list[str], str]:
                url, (title, kw, domain) = item
                emails, contact = await _crawl_website(client, sem, url, domain, max_pages=2)
                return url, title, kw, domain, emails, contact

            serp_crawl_results = await asyncio.gather(*(crawl_serp_url(x) for x in serp_pages_to_crawl.items()))
            serp_page_hits = 0
            for url, title, kw, domain, emails, contact in serp_crawl_results:
                for em in emails:
                    serp_page_hits += 1
                    add_record(
                        email=em,
                        method="method3",
                        name=title,
                        contact_person=contact,
                        phone="",
                        domain=domain,
                        website=url,
                        address="",
                        zip_code="",
                        category="SERP page crawl",
                        source_url=url,
                        query_label=kw,
                    )
            print(f"Method 3 page crawl hits={serp_page_hits} (unique emails before MX check: {len(records_by_email)})")

            # ------------------------------------------------------------------
            # FREE COMPANION: CMS NPPES Family Medicine doctors for Method 2
            # ------------------------------------------------------------------
            print("\n=== FREE CMS NPPES Family Medicine Export (for Method 2) ===")
            nppes_rows = await _fetch_nppes_family_doctors(client)
            print(f"Fetched {len(nppes_rows)} unique NPPES Family Medicine records across {len(NPPES_ZIPS)} ZIPs.")
        else:
            print("\n=== Expand-OC mode: skipping SERP & NPPES re-fetch (already saved) ===")

    # ----------------------------------------------------------------------
    # MX Verification (cached by email domain)
    # ----------------------------------------------------------------------
    print("\n=== MX Verification ===")
    mx_cache: dict[str, bool] = {}
    unique_domains = sorted({em.rpartition("@")[2] for em in records_by_email})

    for dom in unique_domains:
        if dom in preverified_mx_domains:
            mx_cache[dom] = True
            continue
        try:
            mx_host = await get_mx_host(dom)
            mx_cache[dom] = bool(mx_host)
        except Exception:
            mx_cache[dom] = False

    priority_order = {"high": 0, "medium": 1, "low": 2}
    final_rows: list[dict[str, Any]] = []
    dropped_mx = 0

    for em, rec in records_by_email.items():
        em_domain = em.rpartition("@")[2]
        if not mx_cache.get(em_domain, False):
            dropped_mx += 1
            continue
        methods = sorted(method_sets.get(em, set()))
        source_method = "+".join(methods)
        final_rows.append(
            {
                "email": em,
                "priority": rec["priority"],
                "already_in_xlsx": "True" if em in existing_xlsx else "False",
                "source_method": source_method,
                "email_mx_valid": "True",
                "name": rec["name"],
                "contact_person": rec["contact_person"],
                "phone": rec["phone"],
                "domain": rec["domain"],
                "website": rec["website"],
                "address": rec["address"],
                "zip_code": rec["zip_code"],
                "category": rec["category"],
                "source_url": rec["source_url"],
                "query": rec["query"],
            }
        )

    final_rows.sort(
        key=lambda r: (
            0 if r["already_in_xlsx"] == "False" else 1,
            priority_order.get(r["priority"], 9),
            r["source_method"],
            r["email"],
        )
    )

    # Write main CSV
    fieldnames = [
        "email",
        "priority",
        "already_in_xlsx",
        "source_method",
        "email_mx_valid",
        "name",
        "contact_person",
        "phone",
        "domain",
        "website",
        "address",
        "zip_code",
        "category",
        "source_url",
        "query",
    ]
    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(final_rows)

    # Write emails-only TXT (only NEW emails not already in Excel, sorted high -> medium -> low)
    new_rows = [r for r in final_rows if r["already_in_xlsx"] == "False"]
    with OUT_TXT.open("w", encoding="utf-8") as f:
        for r in new_rows:
            f.write(r["email"] + "\n")

    # Write NPPES companion CSV only when fetched
    if nppes_rows:
        nppes_fields = ["npi", "name", "organization", "taxonomy", "phone", "address", "city", "state", "zip_code"]
        with OUT_NPPES_CSV.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=nppes_fields)
            writer.writeheader()
            writer.writerows(nppes_rows)

    # Write Sellbird import CSV (exact headers, never 'name')
    import_count = write_sellbird_import_csv(final_rows, OUT_IMPORT_CSV)

    # Summary stats
    by_method = {"method1": 0, "method3": 0, "method1+method3": 0}
    by_priority = {"high": 0, "medium": 0, "low": 0}
    for r in final_rows:
        by_method[r["source_method"]] = by_method.get(r["source_method"], 0) + 1
        by_priority[r["priority"]] = by_priority.get(r["priority"], 0) + 1

    print("\n=== SUMMARY ===")
    print(f"DataForSEO cost: maps=${maps_cost:.4f}, serp=${serp_cost:.4f}, total=${total_cost:.4f}")
    print(f"Dropped due to invalid/no MX: {dropped_mx}")
    print(f"Total MX-valid unique emails: {len(final_rows)}")
    print(f"  Brand new (not in xlsx): {len(new_rows)}")
    print(f"  Already in xlsx: {len(final_rows) - len(new_rows)}")
    print(f"  By method: {by_method}")
    print(f"  By priority: {by_priority}")
    if nppes_rows:
        print(f"NPPES records saved: {len(nppes_rows)}")
    print(f"Sellbird import rows written: {import_count}")
    print(f"Saved: {OUT_CSV}")
    print(f"Saved: {OUT_TXT}")
    print(f"Saved: {OUT_IMPORT_CSV}")
    if nppes_rows:
        print(f"Saved: {OUT_NPPES_CSV}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--expand-oc", action="store_true", help="Expand across rest of OC & South LA, merging into existing CSV")
    args = parser.parse_args()
    asyncio.run(main(expand_oc=args.expand_oc))
