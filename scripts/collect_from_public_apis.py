#!/usr/bin/env python3
"""Collect free US healthcare / clinic / telehealth leads and MX-verified emails
from live, no-auth APIs listed in public-apis ($0.00 paid API spend).

Sources:
1. TRTcompare (https://trtcompare.co/data/trt-clinic-prices.json)
2. OpenStreetMap Overpass API (OC & Greater LA clinics/doctors)
3. Company Facts (https://companyfacts.dev/v1/companies)
4. CMS NPPES NPI Registry (15 major Orange County ZIPs, saved for Method 2)
"""

from __future__ import annotations

import asyncio
import csv
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from scripts.collect_family_doctor_emails import (
    DATA_DIR,
    _classify_priority,
    _crawl_website,
    _extract_zip,
    _is_clean_email,
    _is_target_family_biz,
    write_sellbird_import_csv,
)
from sellbird.collectors.discover import normalize_domain
from sellbird.integrations.email_finder import get_mx_host

SELLBIRD_DB = DATA_DIR / "sellbird.db"
OUT_CSV = DATA_DIR / "public_apis_healthcare_emails.csv"
OUT_TXT = DATA_DIR / "public_apis_emails_only.txt"
OUT_IMPORT_CSV = DATA_DIR / "sellbird_public_apis_import.csv"
OUT_NPPES_CSV = DATA_DIR / "public_apis_nppes_oc.csv"

TRT_URL = "https://trtcompare.co/data/trt-clinic-prices.json"
OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
OVERPASS_QUERY = """
[out:json][timeout:25];
(
  node["amenity"~"^(doctors|clinic)$"](33.40,-118.45,34.15,-117.55);
  way["amenity"~"^(doctors|clinic)$"](33.40,-118.45,34.15,-117.55);
  node["healthcare"~"^(doctor|clinic|centre)$"](33.40,-118.45,34.15,-117.55);
  way["healthcare"~"^(doctor|clinic|centre)$"](33.40,-118.45,34.15,-117.55);
);
out tags center;
""".strip()

COMPANYFACTS_URL = "https://companyfacts.dev/v1/companies"
COMPANYFACTS_TERMS = ("health", "medical", "clinic", "telehealth")

NPPES_ZIPS: tuple[str, ...] = (
    "92845",
    "92840",
    "92843",
    "92683",
    "92708",
    "92801",
    "92805",
    "92701",
    "92867",
    "92647",
    "92648",
    "92618",
    "92626",
    "92660",
    "92832",
)

SKIP_OUTBOUND_DOMAINS = (
    "ashbyhq.com",
    "greenhouse.io",
    "workable.com",
    "lever.co",
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "tiktok.com",
    "glassdoor.com",
    "indeed.com",
    "apple.com",
    "google.com",
    "googletagmanager.com",
    "googleapis.com",
    "gstatic.com",
    "cloudflare.com",
    "sentry.io",
    "stripe.com",
    "w3.org",
    "schema.org",
    "gravatar.com",
    "amazonaws.com",
    "cloudfront.net",
    "cookielaw.org",
    "onetrust.com",
    "intercom.io",
    "hubspot.com",
    "zendesk.com",
    "typeform.com",
    "calendly.com",
    "github.com",
    "medium.com",
    "substack.com",
    "privacy",
)
HREF_RE = re.compile(r'https?://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}[^\s"\'<>)]*')


def _load_existing_db_emails(db_path: Path) -> set[str]:
    if not db_path.exists():
        return set()
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute("SELECT LOWER(email) FROM prospects WHERE email IS NOT NULL").fetchall()
        return {r[0].strip() for r in rows if r[0]}
    finally:
        con.close()


def _base_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    p = urlparse(raw)
    if not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


def _extract_company_site_from_ats(html: str, board_slug: str) -> str:
    """Pick the most likely company homepage URL from an ATS board page."""
    candidates: list[str] = []
    slug_norm = re.sub(r"[^a-z0-9]", "", (board_slug or "").lower())
    for raw in HREF_RE.findall(html or ""):
        if any(ext in raw.lower() for ext in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".css", ".js", ".ico", ".woff")):
            continue
        dom = normalize_domain(raw)
        if not dom:
            continue
        if any(dom == s or dom.endswith(f".{s}") or s in dom for s in SKIP_OUTBOUND_DOMAINS):
            continue
        base = _base_url(raw)
        if not base:
            continue
        dom_norm = re.sub(r"[^a-z0-9]", "", dom.split(".")[0].lower())
        if slug_norm and (slug_norm in dom_norm or dom_norm in slug_norm):
            return base
        if base not in candidates:
            candidates.append(base)
    return candidates[0] if candidates else ""


async def _fetch_trtcompare(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    add_record: Any,
) -> tuple[int, int]:
    print("\n=== SOURCE 1: TRTcompare (US online telehealth clinics) ===")
    try:
        r = await client.get(TRT_URL, timeout=20.0)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        print(f"  [TRTcompare ERROR]: {exc}")
        return 0, 0

    clinics: dict[str, tuple[str, str]] = {}  # domain -> (clinic_name, base_url)
    for q in data.get("quotes") or []:
        cname = (q.get("clinic") or "").strip()
        src = (q.get("source_url") or q.get("url") or q.get("page_url") or "").strip()
        if not src or src.endswith(".js"):
            continue
        base = _base_url(src)
        dom = normalize_domain(base)
        if cname and base and dom and dom not in clinics:
            clinics[dom] = (cname, base)
    print(f"  Found {len(clinics)} unique TRTcompare clinics to crawl.")

    async def crawl_one(item: tuple[str, tuple[str, str]]) -> tuple[str, str, str, list[str], str]:
        dom, (cname, base) = item
        emails, contact = await _crawl_website(client, sem, base, dom, max_pages=6)
        return dom, cname, base, emails, contact

    results = await asyncio.gather(*(crawl_one(it) for it in clinics.items()))
    hits = 0
    for dom, cname, base, emails, contact in results:
        for em in emails:
            hits += 1
            add_record(
                email=em,
                source_api="trtcompare",
                name=cname,
                contact_person=contact,
                phone="",
                domain=dom,
                website=base,
                address="",
                zip_code="",
                category="US Telehealth / TRT Clinic",
                source_url=base,
            )
    print(f"  TRTcompare extracted {hits} clean email hits.")
    return len(clinics), hits


async def _fetch_osm_overpass(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    add_record: Any,
) -> tuple[int, int, int]:
    print("\n=== SOURCE 2: OpenStreetMap Overpass API (OC & Greater LA) ===")
    elements: list[dict[str, Any]] = []
    used_ep = ""
    for ep in OVERPASS_ENDPOINTS:
        try:
            r = await client.post(ep, data={"data": OVERPASS_QUERY}, timeout=35.0)
            if r.status_code == 200:
                payload = r.json()
                elements = payload.get("elements") or []
                used_ep = ep
                break
            print(f"  [Overpass] {ep} returned HTTP {r.status_code}, trying fallback...")
        except Exception as exc:
            print(f"  [Overpass] {ep} error: {exc}")

    if not elements:
        print("  [Overpass] No elements retrieved.")
        return 0, 0, 0

    print(f"  Retrieved {len(elements)} raw OSM elements from {used_ep}.")
    direct_hits = 0
    websites_to_crawl: dict[str, tuple[str, str, str, str, str]] = {}  # domain -> (name, website, phone, addr, cat)

    for el in elements:
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        if not name:
            continue
        spec = " ".join(
            str(tags.get(k) or "")
            for k in ("healthcare", "healthcare:speciality", "amenity", "description")
        ).strip()
        if not _is_target_family_biz(name, spec):
            continue

        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        street = " ".join(
            p for p in ((tags.get("addr:housenumber") or "").strip(), (tags.get("addr:street") or "").strip()) if p
        )
        city = (tags.get("addr:city") or "").strip()
        state = (tags.get("addr:state") or "CA").strip()
        zcode = (tags.get("addr:postcode") or "").strip()[:5]
        addr = ", ".join(p for p in (street, city, f"{state} {zcode}".strip()) if p)
        if not zcode:
            zcode = _extract_zip(addr)

        raw_email = (tags.get("email") or tags.get("contact:email") or "").strip()
        website = _base_url(tags.get("website") or tags.get("contact:website") or "")
        dom = normalize_domain(website) if website else ""

        if raw_email:
            for part in re.split(r"[;,]", raw_email):
                em = part.strip().lower()
                if _is_clean_email(em):
                    direct_hits += 1
                    add_record(
                        email=em,
                        source_api="osm_overpass",
                        name=name,
                        contact_person="",
                        phone=phone,
                        domain=dom or em.rpartition("@")[2],
                        website=website,
                        address=addr,
                        zip_code=zcode,
                        category=spec or "Medical clinic",
                        source_url=f"https://www.openstreetmap.org/{el.get('type','node')}/{el.get('id','')}",
                    )
        if website and dom and dom not in websites_to_crawl and len(websites_to_crawl) < 120:
            websites_to_crawl[dom] = (name, website, phone, addr, zcode, spec or "Medical clinic")  # type: ignore[assignment]

    print(f"  OSM direct email tags={direct_hits}, websites queued for crawl={len(websites_to_crawl)}.")

    async def crawl_one(item: tuple[str, Any]) -> tuple[str, Any, list[str], str]:
        dom, info = item
        emails, contact = await _crawl_website(client, sem, info[1], dom, max_pages=6)
        return dom, info, emails, contact

    results = await asyncio.gather(*(crawl_one(it) for it in websites_to_crawl.items()))
    crawl_hits = 0
    for dom, (name, website, phone, addr, zcode, cat), emails, contact in results:
        for em in emails:
            crawl_hits += 1
            add_record(
                email=em,
                source_api="osm_overpass",
                name=name,
                contact_person=contact,
                phone=phone,
                domain=dom,
                website=website,
                address=addr,
                zip_code=zcode,
                category=cat,
                source_url=website,
            )
    print(f"  OSM website crawl extracted {crawl_hits} clean email hits.")
    return len(websites_to_crawl), direct_hits, crawl_hits


async def _fetch_companyfacts(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    add_record: Any,
) -> tuple[int, int]:
    print("\n=== SOURCE 3: Company Facts (hiring healthcare/telehealth companies) ===")
    boards: dict[str, dict[str, Any]] = {}
    for q in COMPANYFACTS_TERMS:
        try:
            r = await client.get(COMPANYFACTS_URL, params={"q": q}, timeout=15.0)
            r.raise_for_status()
            matches = r.json().get("matches") or []
            print(f"  [CompanyFacts] q={q!r}: {len(matches)} matches")
            for m in matches:
                vurl = (m.get("verify_url") or "").strip()
                board = (m.get("board") or "").strip()
                if not vurl or vurl in boards:
                    continue
                if len(boards) < 40:
                    boards[vurl] = {
                        "company": (m.get("company") or board or "").strip(),
                        "board": board,
                        "ats": (m.get("ats") or "").strip(),
                        "verify_url": vurl,
                    }
        except Exception as exc:
            print(f"  [CompanyFacts ERROR] q={q!r}: {exc}")

    print(f"  Probing {len(boards)} unique healthcare ATS boards for company websites...")

    async def probe_board(info: dict[str, Any]) -> tuple[dict[str, Any], str]:
        async with sem:
            try:
                r = await client.get(info["verify_url"], follow_redirects=True, timeout=8.0)
                if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
                    site = _extract_company_site_from_ats(r.text, info["board"])
                    return info, site
            except Exception:
                pass
            return info, ""

    board_sites = await asyncio.gather(*(probe_board(info) for info in boards.values()))
    valid_sites: dict[str, tuple[dict[str, Any], str]] = {}
    for info, site in board_sites:
        if not site:
            continue
        dom = normalize_domain(site)
        if dom and dom not in valid_sites:
            valid_sites[dom] = (info, site)
    print(f"  Discovered {len(valid_sites)} company websites from ATS boards.")

    async def crawl_one(item: tuple[str, tuple[dict[str, Any], str]]) -> tuple[str, dict[str, Any], str, list[str], str]:
        dom, (info, site) = item
        emails, contact = await _crawl_website(client, sem, site, dom, max_pages=6)
        return dom, info, site, emails, contact

    results = await asyncio.gather(*(crawl_one(it) for it in valid_sites.items()))
    hits = 0
    for dom, info, site, emails, contact in results:
        for em in emails:
            hits += 1
            add_record(
                email=em,
                source_api="companyfacts",
                name=info["company"],
                contact_person=contact,
                phone="",
                domain=dom,
                website=site,
                address="",
                zip_code="",
                category=f"Hiring Healthcare ({info['ats']})",
                source_url=info["verify_url"],
            )
    print(f"  CompanyFacts extracted {hits} clean email hits.")
    return len(valid_sites), hits


async def _fetch_nppes_oc(client: httpx.AsyncClient) -> list[dict[str, str]]:
    print(f"\n=== SOURCE 4: CMS NPPES NPI Registry ({len(NPPES_ZIPS)} OC ZIPs, for Method 2) ===")
    seen_npi: set[str] = set()
    rows: list[dict[str, str]] = []
    url = "https://npiregistry.cms.hhs.gov/api/"

    for z in NPPES_ZIPS:
        for tax in ("Family Medicine", "Internal Medicine"):
            try:
                r = await client.get(
                    url,
                    params={
                        "version": "2.1",
                        "taxonomy_description": tax,
                        "postal_code": z,
                        "limit": 50,
                    },
                    timeout=15.0,
                )
                r.raise_for_status()
                data = r.json()
            except Exception as exc:
                print(f"  [NPPES] ZIP {z} ({tax}) error: {exc}")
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
                tax_desc = (prim_tax.get("desc") or tax).strip()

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

    print(f"  Fetched {len(rows)} unique NPPES Family/Internal Medicine records across {len(NPPES_ZIPS)} ZIPs.")
    return rows


async def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    existing_db = _load_existing_db_emails(SELLBIRD_DB)
    print(f"Loaded {len(existing_db)} existing emails from sellbird.db (read-only check).")

    records_by_email: dict[str, dict[str, Any]] = {}
    sources_by_email: dict[str, set[str]] = {}

    def add_record(
        email: str,
        source_api: str,
        name: str,
        contact_person: str,
        phone: str,
        domain: str,
        website: str,
        address: str,
        zip_code: str,
        category: str,
        source_url: str,
    ) -> None:
        em = (email or "").strip().lower()
        if not _is_clean_email(em):
            return
        sources_by_email.setdefault(em, set()).add(source_api)
        if em in records_by_email:
            return
        records_by_email[em] = {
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
        }

    sem = asyncio.Semaphore(15)
    async with httpx.AsyncClient(
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; SellbirdPublicAPIs/1.0)"},
    ) as client:
        trt_clinics, trt_hits = await _fetch_trtcompare(client, sem, add_record)
        osm_sites, osm_direct, osm_crawl = await _fetch_osm_overpass(client, sem, add_record)
        cf_sites, cf_hits = await _fetch_companyfacts(client, sem, add_record)
        nppes_rows = await _fetch_nppes_oc(client)

    print(f"\nUnique clean emails collected before MX check: {len(records_by_email)}")

    # Real async MX verification
    print("\n=== MX Verification ===")
    mx_cache: dict[str, bool] = {}
    for dom in sorted({em.rpartition("@")[2] for em in records_by_email}):
        try:
            mx_host = await get_mx_host(dom)
            mx_cache[dom] = bool(mx_host)
        except Exception:
            mx_cache[dom] = False

    priority_order = {"high": 0, "medium": 1, "low": 2}
    final_rows: list[dict[str, Any]] = []
    dropped_mx = 0

    for em, rec in records_by_email.items():
        dom = em.rpartition("@")[2]
        if not mx_cache.get(dom, False):
            dropped_mx += 1
            continue
        final_rows.append(
            {
                "email": em,
                "priority": rec["priority"],
                "already_in_sellbird": "True" if em in existing_db else "False",
                "source_api": "+".join(sorted(sources_by_email.get(em, set()))),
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
            }
        )

    final_rows.sort(
        key=lambda r: (
            0 if r["already_in_sellbird"] == "False" else 1,
            priority_order.get(r["priority"], 9),
            r["source_api"],
            r["email"],
        )
    )

    fields = [
        "email",
        "priority",
        "already_in_sellbird",
        "source_api",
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
    ]
    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(final_rows)

    new_rows = [r for r in final_rows if r["already_in_sellbird"] == "False"]
    with OUT_TXT.open("w", encoding="utf-8") as f:
        for r in new_rows:
            f.write(r["email"] + "\n")

    nppes_fields = ["npi", "name", "organization", "taxonomy", "phone", "address", "city", "state", "zip_code"]
    with OUT_NPPES_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=nppes_fields)
        w.writeheader()
        w.writerows(nppes_rows)

    import_cnt = write_sellbird_import_csv(final_rows, OUT_IMPORT_CSV)

    by_src: dict[str, int] = {}
    by_prio: dict[str, int] = {}
    for r in final_rows:
        by_src[r["source_api"]] = by_src.get(r["source_api"], 0) + 1
        by_prio[r["priority"]] = by_prio.get(r["priority"], 0) + 1

    print("\n=== SUMMARY ($0.00 paid API spend) ===")
    print(f"TRTcompare: clinics={trt_clinics}, hits={trt_hits}")
    print(f"OSM Overpass: sites_crawled={osm_sites}, direct_email_tags={osm_direct}, crawl_hits={osm_crawl}")
    print(f"CompanyFacts: sites_discovered={cf_sites}, hits={cf_hits}")
    print(f"Dropped due to invalid/no MX: {dropped_mx}")
    print(f"Total MX-valid unique emails: {len(final_rows)}")
    print(f"  Brand new (not in sellbird.db): {len(new_rows)}")
    print(f"  By source_api: {by_src}")
    print(f"  By priority: {by_prio}")
    print(f"NPPES records saved: {len(nppes_rows)}")
    print(f"Sellbird import rows written: {import_cnt}")
    print(f"Saved: {OUT_CSV}")
    print(f"Saved: {OUT_TXT}")
    print(f"Saved: {OUT_IMPORT_CSV}")
    print(f"Saved: {OUT_NPPES_CSV}")


if __name__ == "__main__":
    asyncio.run(main())
