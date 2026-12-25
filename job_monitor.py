import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from jobspy import scrape_jobs

# "Copado" catches Copado DevOps, Release Engineer, Admin/DevOps, etc.
# Add extra terms (e.g., "Gearset") if you want broader Salesforce DevOps hits.
SEARCH_TERMS = ["Copado"]

# LinkedIn supports worldwide searches; checking key hubs plus "Worldwide"
# helps catch country-tagged remote listings without over-querying.
LOCATIONS = [
    "Worldwide",
    "United States",
    "Canada",
    "United Kingdom",
    "European Union",
    "Australia",
    "India",
]

HOURS_OLD = 48            # Lookback window (safe overlap for 2x/day runs)
RESULTS_PER_REGION = 25   # Keep gentle to avoid LinkedIn HTTP 429 limits
REQUEST_DELAY_SECONDS = 8
MAX_SEEN_HISTORY = 2000
STATE_FILE = Path("seen_jobs.json")

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()


def clean_text(value: object, fallback: str = "N/A") -> str:
    if value is None or pd.isna(value):
        return fallback
    text = str(value).strip()
    return text if text and text.lower() != "nan" else fallback


def extract_job_key(url: str, title: str, company: str) -> str:
    """Normalize LinkedIn URLs by numeric job ID to avoid cross-region duplicates."""
    match = re.search(r"/jobs/view/(?:[^/?]+-)?(\d+)", url)
    if match:
        return f"li_{match.group(1)}"
    clean_url = url.split("?")[0].rstrip("/")
    if clean_url:
        return clean_url
    return f"{title.lower()}|{company.lower()}"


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
    return (
        f'• <b><a href="{job_url}">{title}</a></b>\n'
        f"  🏢 {company} | 📍 {location}\n"
        f"  🌍 Search: {region} | 🗓 Posted: {posted}"
    )


def send_job_alerts(jobs: list[dict[str, str]]) -> None:
    if not jobs:
        print("No new Copado remote jobs found.")
        return

    header = f"<b>🚀 {len(jobs)} New Remote Copado Job(s) on LinkedIn</b>\n\n"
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
    new_jobs: list[dict[str, str]] = []
    batch_keys: set[str] = set()
    errors_found: list[str] = []

    for term in SEARCH_TERMS:
        for location in LOCATIONS:
            print(f"Scanning LinkedIn | term='{term}' | location='{location}' ...")
            try:
                df = scrape_jobs(
                    site_name=["linkedin"],
                    search_term=term,
                    location=location,
                    results_wanted=RESULTS_PER_REGION,
                    hours_old=HOURS_OLD,
                    is_remote=True,
                    fetch_description=False,  # avoids 1 extra request per job card
                )
            except Exception as exc:
                msg = f"{location}: {exc}"
                print(f"  ERROR: {msg}")
                errors_found.append(msg)
                time.sleep(REQUEST_DELAY_SECONDS)
                continue

            board_errors = df.attrs.get("errors", {}) if df is not None else {}
            if board_errors:
                msg = f"{location}: {board_errors}"
                print(f"  BOARD WARNING: {msg}")
                errors_found.append(msg)

            if df is None or df.empty:
                print("  0 results returned.")
                time.sleep(REQUEST_DELAY_SECONDS)
                continue

            print(f"  Fetched {len(df)} row(s).")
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
                seen[job_key] = today_str
                new_jobs.append(
                    {
                        "title": title,
                        "company": company,
                        "location": clean_text(row.get("location"), location),
                        "date_posted": clean_text(row.get("date_posted"), "Recent"),
                        "region": location,
                        "job_url": job_url,
                    }
                )

            time.sleep(REQUEST_DELAY_SECONDS)

    send_job_alerts(new_jobs)
    save_seen(seen)

    if errors_found:
        print(f"Completed with {len(errors_found)} warning(s)/error(s):")
        for err in errors_found:
            print("  -", err)


if __name__ == "__main__":
    main()
