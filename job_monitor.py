import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup
from jobspy import scrape_jobs

# Tighter search phrases (avoid bare "Copado", which pulls sales/renewals jobs at Copado)
SEARCH_TERMS = [
    "Copado DevOps",
    "Salesforce DevOps Copado",
    "Copado Release",
]

LOCATIONS = [
    "Worldwide",
    "United States",
    "Canada",
    "United Kingdom",
    "European Union",
    "Australia",
    "India",
]

HOURS_OLD = 48
RESULTS_PER_REGION = 20
SEARCH_DELAY_SECONDS = 8
DETAIL_DELAY_SECONDS = 4
MAX_DETAIL_CHECKS_PER_RUN = 25
MAX_SEEN_HISTORY = 3000
STRICT_VERIFY = True  # Drops postings if description cannot be verified (retries next run)
STATE_FILE = Path("seen_jobs.json")

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Stage 1: Obvious non-DevOps roles dropped before any extra HTTP call
TITLE_EXCLUDE_RE = re.compile(
    r"\b("
    r"sales|renewals?|account executive|account manager|business development|bdr|sdr|"
    r"customer success|people analytics|human resources|hr|recruiter|"
    r"talent acquisition|marketing|finance|accountant|accounting|legal|"
    r"counsel|operational analyst|operations analyst|data analyst|"
    r"product manager|project manager|scrum master|payroll|copywriter|"
    r"designer|procurement|pricing|office manager|executive assistant|"
    r"support engineer"
    r")\b",
    re.IGNORECASE,
)

# Strong DevOps / Release engineering title indicators
DEVOPS_TITLE_RE = re.compile(
    r"\b("
    r"devops|devsecops|release|deployment|ci/?cd|build|"
    r"sre|site reliability|platform engineer|pipeline|environment manager"
    r")\b",
    re.IGNORECASE,
)

# Technical Salesforce/DevOps titles allowed into Stage 2 description check
CANDIDATE_TITLE_RE = re.compile(
    r"\b("
    r"copado|salesforce|sfdc|devops|devsecops|release|deployment|"
    r"ci/?cd|build|sre|site reliability|platform|pipeline|environment"
    r")\b",
    re.IGNORECASE,
)

# Stage 2: Description-level verification patterns
COPADO_RE = re.compile(r"\bcopado\b", re.IGNORECASE)

DEVOPS_DESC_RE = re.compile(
    r"\b("
    r"devops|devsecops|ci/?cd|release management|release engineer|"
    r"release manager|continuous integration|continuous delivery|"
    r"deployment pipeline|build and release|version control|branching strategy|"
    r"github actions|gitlab ci|azure devops|jenkins"
    r")\b",
    re.IGNORECASE,
)

REMOTE_NEGATION_RE = re.compile(
    r"\b("
    r"not (?:a )?remote|no remote|non[- ]remote|"
    r"on[- ]?site only|strictly on[- ]?site|100%\s*on[- ]?site|"
    r"fully on[- ]?site|in[- ]?office only|work from (?:the )?office only|"
    r"must work (?:on[- ]?site|in (?:the )?office)|"
    r"no work from home|no wfh|"
    r"relocation (?:is )?required|"
    r"\d\s*(?:\+|to|-)?\s*\d?\s*days?\s*(?:(?:a|per|\/)\s*week\s*)?(?:on[- ]?site|in[- ]?(?:the )?office)"
    r")\b",
    re.IGNORECASE,
)

STRONG_REMOTE_RE = re.compile(
    r"\b("
    r"100%\s*remote|fully remote|full[- ]time remote|totally remote|"
    r"entirely remote|completely remote|remote[- ]first|remote[- ]only|"
    r"remote position|remote role|remote opportunity|work from home|"
    r"work remotely|working remotely|telecommut\w*|wfh|location[- ]independent|"
    r"anywhere in the world|global remote|work from anywhere|"
    r"remote\s*/\s*hybrid|hybrid\s*/\s*remote|hybrid or remote|remote or hybrid"
    r")\b",
    re.IGNORECASE,
)

HYBRID_OR_ONSITE_RE = re.compile(r"\b(hybrid|on[- ]?site|onsite|in[- ]office)\b", re.IGNORECASE)
GENERAL_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)
CONTRACT_RE = re.compile(r"\b(contract|contractor|freelance|b2b|c2c|corp[- ]to[- ]corp)\b", re.IGNORECASE)


def clean_text(value: object, fallback: str = "N/A") -> str:
    if value is None or pd.isna(value):
        return fallback
    text = str(value).strip()
    return text if text and text.lower() != "nan" else fallback


def extract_job_id(url: str) -> str | None:
    match = re.search(r"/jobs/view/(?:[^/?]+-)?(\d+)", url)
    return match.group(1) if match else None


def extract_job_key(url: str, title: str, company: str) -> str:
    job_id = extract_job_id(url)
    if job_id:
        return f"li_{job_id}"
    clean_url = url.split("?")[0].rstrip("/")
    if clean_url:
        return clean_url
    return f"{title.lower()}|{company.lower()}"


def is_candidate_title(title: str, company: str) -> bool:
    if TITLE_EXCLUDE_RE.search(title):
        return False
    # Jobs posted BY Copado the company must clearly be DevOps/Release roles
    if "copado" in company.lower():
        return bool(DEVOPS_TITLE_RE.search(title))
    return bool(CANDIDATE_TITLE_RE.search(title))


def fetch_linkedin_description(job_id: str) -> tuple[str | None, str]:
    """Fetch public job detail fragment; return (text, status)."""
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        if resp.status_code == 429:
            return None, "rate_limited"
        if resp.status_code != 200:
            return None, f"http_{resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        desc_el = (
            soup.select_one("div.description__text")
            or soup.select_one("div.show-more-less-html__markup")
        )
        text = desc_el.get_text(" ", strip=True) if desc_el else ""
        criteria_el = soup.select_one("ul.description__job-criteria-list")
        criteria_text = criteria_el.get_text(" ", strip=True) if criteria_el else ""
        combined = f"{text}\n{criteria_text}".strip()
        return (combined if text else None), ("ok" if text else "empty")
    except requests.RequestException as exc:
        return None, f"error:{exc}"


def check_remote(title: str, location: str, description: str) -> bool:
    title_loc = f"{title} {location}"
    full_text = f"{title}\n{location}\n{description}"

    if REMOTE_NEGATION_RE.search(full_text):
        return False
    if GENERAL_REMOTE_RE.search(title_loc) and not HYBRID_OR_ONSITE_RE.search(title_loc):
        return True
    if STRONG_REMOTE_RE.search(full_text):
        return True
    if GENERAL_REMOTE_RE.search(description) and not HYBRID_OR_ONSITE_RE.search(description):
        return True
    return False


def matches_copado_devops(title: str, company: str, location: str, description: str) -> tuple[bool, str]:
    is_copado_company = "copado" in company.lower()

    if is_copado_company:
        # Employer is Copado itself: require an explicit DevOps/Release title
        if not DEVOPS_TITLE_RE.search(title):
            return False, "not_devops"
    else:
        # Employer is another company: require Copado explicitly in posting
        if not (COPADO_RE.search(description) or COPADO_RE.search(title)):
            return False, "no_copado_requirement"
        # Require DevOps/Release signal in title or description
        if not (DEVOPS_TITLE_RE.search(title) or DEVOPS_DESC_RE.search(description)):
            return False, "not_devops"

    if not check_remote(title, location, description):
        return False, "not_remote"

    return True, "matched"


def load_seen() -> dict[str, str]:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def save_seen(seen: dict[str, str]) -> None:
    if len(seen) > MAX_SEEN_HISTORY:
        keys_to_keep = list(seen.keys())[-MAX_SEEN_HISTORY:]
        seen = {k: seen[k] for k in keys_to_keep}
    STATE_FILE.write_text(json.dumps(seen, indent=2), encoding="utf-8")


def send_telegram_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    resp = requests.post(url, json=payload, timeout=20)
    resp.raise_for_status()


def format_job_block(job: dict[str, str]) -> str:
    title = html.escape(job["title"])
    company = html.escape(job["company"])
    location = html.escape(job["location"])
    posted = html.escape(job["date_posted"])
    region = html.escape(job["region"])
    job_url = html.escape(job["job_url"], quote=True)
    tag_line = f"\n  🏷 {html.escape(job['tag'])}" if job.get("tag") else ""
    return (
        f'• <b><a href="{job_url}">{title}</a></b>\n'
        f"  🏢 {company} | 📍 {location}\n"
        f"  ✅ Verified: Copado + DevOps + Remote\n"
        f"  🌍 Search: {region} | 🗓 Posted: {posted}{tag_line}"
    )


def send_job_alerts(jobs: list[dict[str, str]]) -> None:
    if not jobs:
        print("No new verified remote Copado DevOps jobs found.")
        return

    header = f"<b>🚀 {len(jobs)} Verified Remote Copado DevOps Job(s)</b>\n\n"
    chunk = header
    for job in jobs:
        block = format_job_block(job) + "\n\n"
        if len(chunk) + len(block) > 3800:
            send_telegram_message(chunk.strip())
            time.sleep(1)
            chunk = block
        else:
            chunk += block

    if chunk.strip():
        send_telegram_message(chunk.strip())


def main() -> None:
    seen = load_seen()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    candidates: list[dict[str, str]] = []
    batch_keys: set[str] = set()
    errors_found: list[str] = []

    # STAGE 1: Collect unique new candidates passing title filter
    for term in SEARCH_TERMS:
        for location in LOCATIONS:
            print(f"Stage 1 | term='{term}' | location='{location}' ...")
            try:
                df = scrape_jobs(
                    site_name=["linkedin"],
                    search_term=term,
                    location=location,
                    results_wanted=RESULTS_PER_REGION,
                    hours_old=HOURS_OLD,
                    is_remote=True,
                    fetch_description=False,
                )
            except Exception as exc:
                msg = f"{term} / {location}: {exc}"
                print(f"  ERROR: {msg}")
                errors_found.append(msg)
                time.sleep(SEARCH_DELAY_SECONDS)
                continue

            board_errors = df.attrs.get("errors", {}) if df is not None else {}
            if board_errors:
                msg = f"{term} / {location}: {board_errors}"
                print(f"  BOARD WARNING: {msg}")
                errors_found.append(msg)

            if df is None or df.empty:
                print("  0 results returned.")
                time.sleep(SEARCH_DELAY_SECONDS)
                continue

            kept = 0
            for _, row in df.iterrows():
                job_url = clean_text(row.get("job_url"), "")
                title = clean_text(row.get("title"))
                company = clean_text(row.get("company"))
                if not job_url:
                    continue

                job_key = extract_job_key(job_url, title, company)
                if job_key in seen or job_key in batch_keys:
                    continue

                batch_keys.add(job_key)
                if not is_candidate_title(title, company):
                    seen[job_key] = today_str
                    continue

                kept += 1
                candidates.append(
                    {
                        "job_key": job_key,
                        "job_id": extract_job_id(job_url) or "",
                        "title": title,
                        "company": company,
                        "location": clean_text(row.get("location"), location),
                        "date_posted": clean_text(row.get("date_posted"), "Recent"),
                        "region": location,
                        "job_url": job_url,
                    }
                )

            print(f"  Fetched {len(df)} row(s), kept {kept} candidate(s) for verification.")
            time.sleep(SEARCH_DELAY_SECONDS)

    to_verify = candidates[:MAX_DETAIL_CHECKS_PER_RUN]
    print(f"\nStage 2 | Verifying descriptions for {len(to_verify)} of {len(candidates)} candidate(s)...")

    # STAGE 2: Fetch full description ONLY for surviving new candidates
    verified_jobs: list[dict[str, str]] = []
    skipped_counts: dict[str, int] = {}

    for job in to_verify:
        if not job["job_id"]:
            seen[job["job_key"]] = today_str
            skipped_counts["no_job_id"] = skipped_counts.get("no_job_id", 0) + 1
            continue

        description, status = fetch_linkedin_description(job["job_id"])
        if status == "rate_limited":
            print(f"  HTTP 429 on {job['job_id']}; stopping detail checks to retry next run.")
            errors_found.append(f"detail_429:{job['job_id']}")
            break

        if description is None:
            print(f"  Skip/retry ({status}): {job['title']} @ {job['company']}")
            skipped_counts[status] = skipped_counts.get(status, 0) + 1
            if not STRICT_VERIFY:
                seen[job["job_key"]] = today_str
            time.sleep(DETAIL_DELAY_SECONDS)
            continue

        ok, reason = matches_copado_devops(job["title"], job["company"], job["location"], description)
        seen[job["job_key"]] = today_str

        if ok:
            if CONTRACT_RE.search(f"{job['title']} {description}"):
                job["tag"] = "Mentions Contract / Freelance / B2B"
            verified_jobs.append(job)
            print(f"  MATCH: {job['title']} @ {job['company']} ({job['location']})")
        else:
            skipped_counts[reason] = skipped_counts.get(reason, 0) + 1
            print(f"  FILTERED ({reason}): {job['title']} @ {job['company']}")

        time.sleep(DETAIL_DELAY_SECONDS)

    send_job_alerts(verified_jobs)
    save_seen(seen)

    print(f"\nSummary | Verified sent: {len(verified_jobs)} | Filtered: {skipped_counts}")
    if errors_found:
        print(f"Warnings/errors ({len(errors_found)}):")
        for err in errors_found:
            print("  -", err)


if __name__ == "__main__":
    main()
