"""Collect all leads near ZIP 92845 (Garden Grove & nearby OC) that have a valid email."""

import argparse
import asyncio
import csv
import re
from pathlib import Path
from urllib.parse import urljoin

import httpx

from sellbird.collectors.discover import (
    DataForSEOMaps,
    DiscoveryQuery,
    normalize_domain,
)
from sellbird.collectors.people import emails_on_page, find_people, menu_links
from sellbird.config import load_env
from sellbird.integrations.email_finder import get_mx_host

ZIP_CODE = "92845"
GARDEN_GROVE_ZIPS = {"92840", "92841", "92842", "92843", "92844", "92845"}
CENTER_COORD = "33.7739,-117.9977,20"
TERMS = (
    "Outpatient clinics Garden Grove CA",
    "Medical clinic 92845",
    "Home health care Garden Grove CA",
    "Home care agency 92845",
    "Senior living Garden Grove CA",
    "Assisted living 92845",
    "Hospice care Garden Grove CA",
    "Adult day care Garden Grove CA",
)
FAMILY_DOCTOR_TERMS = (
    "Family doctor 92845",
    "Family medicine Garden Grove CA",
    "Primary care physician 92845",
    "Internal medicine doctor 92845",
)
FALLBACK_PATHS = (
    "/contact",
    "/contact-us",
    "/about",
    "/about-us",
    "/team",
    "/privacy-policy",
)
JUNK_PREFIXES = ("noreply@", "no-reply@", "donotreply@", "do-not-reply@")
JUNK_DOMAINS = (
    "example.com",
    "sentry.io",
    "wixpress.com",
    "ingest.sentry.io",
    "domain.com",
    "practice.com",
    "email.com",
)
JUNK_EXACT = {
    "you@practice.com",
    "you@yourpractice.com",
    "user@domain.com",
    "email@domain.com",
    "email@address.com",
    "name@domain.com",
    "info@domain.com",
    "your@email.com",
    "filler@godaddy.com",
    "john@doe.com",
}
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OUT_CSV = DATA_DIR / "leads_near_92845_with_email.csv"
FAMILY_OUT_CSV = DATA_DIR / "family_doctors_92845_with_email.csv"


def _is_valid_email(addr: str) -> bool:
    addr = (addr or "").strip().lower()
    if not addr or "@" not in addr or addr in JUNK_EXACT:
        return False
    if addr.startswith(JUNK_PREFIXES):
        return False
    domain = addr.rpartition("@")[2]
    if re.search(r"\.(com|org|net)\.\1$", domain):
        return False
    return not any(domain == d or domain.endswith(f".{d}") for d in JUNK_DOMAINS)


def _extract_zip(address: str) -> str:
    m = re.search(r"\b(9\d{4})\b", address or "")
    return m.group(1) if m else ""


async def _crawl_website(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    website: str,
    domain: str,
) -> tuple[list[str], str]:
    """Fetch homepage + internal contact/team/about pages and extract emails/people."""
    if not website:
        return [], ""

    async with sem:
        pages: list[tuple[str, str]] = []
        found_emails: list[str] = []

        def collect(url: str, html: str) -> None:
            pages.append((url, html))
            for e in emails_on_page(html):
                if _is_valid_email(e) and e not in found_emails:
                    found_emails.append(e)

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
        seen = {home_url.rstrip("/"), *map(lambda u: u.rstrip("/"), targets)}
        for path in FALLBACK_PATHS:
            candidate = urljoin(home_url.rstrip("/") + "/", path.lstrip("/"))
            if candidate.rstrip("/") not in seen:
                seen.add(candidate.rstrip("/"))
                targets.append(candidate)

        for url in targets[:8]:
            try:
                r = await client.get(url, follow_redirects=True, timeout=8.0)
                if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
                    collect(str(r.url), r.text)
            except Exception:
                continue

        people = find_people(pages, domain or normalize_domain(home_url))
        contact = ""
        if people:
            p = people[0]
            full = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
            title = p.get("title") or ""
            contact = f"{full} ({title})" if title else full

        return found_emails, contact


def _dedupe_key(biz) -> str:
    if biz.domain:
        return f"d:{biz.domain}"
    norm = re.sub(r"[^a-z0-9]", "", (biz.name or "").lower())
    return f"n:{norm}"


async def main(family_doctors: bool = False) -> None:
    env = load_env().model_dump()
    dfs_maps = DataForSEOMaps()
    terms = FAMILY_DOCTOR_TERMS if family_doctors else TERMS
    out_csv = FAMILY_OUT_CSV if family_doctors else OUT_CSV

    dfs_cost = 0.0
    all_businesses = []

    async with httpx.AsyncClient(
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; SellbirdLeadFinder/1.0)"},
    ) as client:
        for term in terms:
            q = DiscoveryQuery(
                term=term,
                location="Garden Grove, CA 92845",
                coordinate=CENTER_COORD,
                depth=100,
            )
            try:
                rows = await dfs_maps.fetch(client, env, q)
                dfs_cost += dfs_maps.last_cost
                all_businesses.extend(rows)
            except Exception as exc:
                print(f"[warn] DataForSEO failed for {term!r}: {exc}")

        deduped = {}
        for b in all_businesses:
            if not b.website:
                continue
            k = _dedupe_key(b)
            if k not in deduped:
                deduped[k] = b
            else:
                existing = deduped[k]
                if not existing.phone and b.phone:
                    existing.phone = b.phone
                if ZIP_CODE in (b.address or "") and ZIP_CODE not in (existing.address or ""):
                    existing.address = b.address

        businesses = list(deduped.values())
        sem = asyncio.Semaphore(16)
        crawl_results = await asyncio.gather(
            *(_crawl_website(client, sem, b.website, b.domain) for b in businesses)
        )

    mx_cache: dict[str, bool] = {}
    records = []
    for biz, (emails, contact) in zip(businesses, crawl_results):
        if not emails:
            continue

        best_email = ""
        mx_valid = False
        for e in emails:
            dom = e.rpartition("@")[2]
            if dom not in mx_cache:
                mx_cache[dom] = bool(await get_mx_host(dom))
            if mx_cache[dom]:
                best_email = e
                mx_valid = True
                break
        if not best_email:
            best_email = emails[0]
            dom = best_email.rpartition("@")[2]
            if dom not in mx_cache:
                mx_cache[dom] = bool(await get_mx_host(dom))
            mx_valid = mx_cache[dom]

        zip_code = _extract_zip(biz.address)
        records.append({
            "name": biz.name,
            "primary_email": best_email,
            "all_emails": "; ".join(emails[:10]),
            "email_mx_valid": mx_valid,
            "contact_person": contact,
            "phone": biz.phone,
            "domain": biz.domain,
            "website": biz.website,
            "zip_code": zip_code,
            "address": biz.address,
            "category": biz.category,
            "rating": biz.rating if biz.rating is not None else "",
            "reviews": biz.review_count if biz.review_count is not None else "",
        })

    records.sort(
        key=lambda r: (
            not bool(r["email_mx_valid"]),
            0 if r["zip_code"] == ZIP_CODE else (1 if r["zip_code"] in GARDEN_GROVE_ZIPS else 2),
            r["name"].lower(),
        )
    )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "name",
        "primary_email",
        "all_emails",
        "email_mx_valid",
        "contact_person",
        "phone",
        "domain",
        "website",
        "zip_code",
        "address",
        "category",
        "rating",
        "reviews",
    ]
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in records:
            writer.writerow(r)

    mx_count = sum(1 for r in records if r["email_mx_valid"])
    exact_92845 = sum(1 for r in records if r["zip_code"] == ZIP_CODE)
    gg_count = sum(1 for r in records if r["zip_code"] in GARDEN_GROVE_ZIPS)

    print(f"Unique domains crawled: {len(businesses)}")
    print(f"Total leads with email: {len(records)} (MX valid: {mx_count})")
    print(f"Exact ZIP 92845:        {exact_92845}")
    print(f"Garden Grove total:     {gg_count}")
    print(f"DataForSEO cost:        ${dfs_cost:.4f}")
    print(f"CSV exported:           {out_csv}")
    print("\n--- ALL LEADS WITH EMAIL ---")
    for i, r in enumerate(records, 1):
        print(
            f"{i}. {r['name']} | primary={r['primary_email']} | all={r['all_emails']} "
            f"| mx={r['email_mx_valid']} | zip={r['zip_code'] or '-'} "
            f"| contact={r['contact_person'] or '-'} | phone={r['phone']} | addr={r['address']}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--family-doctors", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(family_doctors=args.family_doctors))
