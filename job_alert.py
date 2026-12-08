#!/usr/bin/env python3
"""Belgian student job alert -> Telegram.

Checks a few student-job pages, remembers which jobs it has already seen
(seen.json) and sends you a Telegram message for every NEW job.
Uses only the Python standard library, so nothing needs to be installed.

Usage:
    python job_alert.py            # normal run (needs the two Telegram env vars)
    python job_alert.py --dry-run  # print new jobs instead of sending them
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

# ----------------------------------------------------------------- settings
# Only alert for jobs whose title contains one of these words (lowercase).
# Empty list = alert for every new job.
INCLUDE_KEYWORDS = []  # e.g. ["magazijn", "warehouse", "logistiek", "horeca"]
# Never alert for jobs whose title contains one of these words.
EXCLUDE_KEYWORDS = []  # e.g. ["verpleeg", "bouw"]

MAX_MESSAGES_PER_RUN = 15   # if more jobs than this are new, the rest become one summary message
MAX_SEEN = 5000             # how many job ids to remember

SEEN_FILE = Path(__file__).with_name("seen.json")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Student.be list pages that are NOT individual jobs (category pages)
STUDENT_BE_CATEGORIES = {
    "impact", "vakantiejobs", "horeca", "bijles", "verkoop", "supermarkt",
    "evenementen", "it-tech", "communicatie-marketing", "business", "startup",
    "community-management", "hr", "zorg-en-gezondheid", "schoonmaken",
    "marketing",
}


# ------------------------------------------------------------------ parsing
class LinkParser(HTMLParser):
    """Collects (href, visible text) for every <a> tag."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join("".join(self._text).split())
            self.links.append((self._href, text))
            self._href = None


def get_links(html):
    parser = LinkParser()
    parser.feed(html)
    return parser.links


def pretty_slug(slug):
    slug = re.sub(r"-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", "", slug)
    slug = re.sub(r"-\d{4,}$", "", slug)
    return slug.replace("-", " ").strip().capitalize()


def parse_student_be(html):
    base = "https://www.student.be"
    jobs = {}
    # Look at the raw page text (not only <a> tags) so links inside embedded
    # JSON / escaped strings (\/nl\/studentenjobs\/...) are found too.
    text = html.replace("\\/", "/")
    slugs = re.findall(r"/nl/studentenjobs/([a-z0-9][a-z0-9_-]*)/?[\"'\s<>?#]", text, re.I)
    for slug in dict.fromkeys(slugs):
        if slug in STUDENT_BE_CATEGORIES:
            continue
        url = f"{base}/nl/studentenjobs/{slug}/"
        jobs[f"studentbe:{slug}"] = {
            "title": pretty_slug(slug),
            "url": url,
            "source": "Student.be",
        }
    return jobs


def parse_jooble(html):
    base = "https://be.jooble.org"
    jobs = {}
    for href, text in get_links(html):
        path = urllib.parse.urlparse(urllib.parse.urljoin(base, href)).path
        m = re.fullmatch(r"/desc/(-?\d+)", path)
        if not m:
            continue
        job_id = f"jooble:{m.group(1)}"
        job = jobs.setdefault(job_id, {"title": "", "url": base + path, "source": "Jooble"})
        if len(text) > len(job["title"]):
            job["title"] = text
    return {k: v for k, v in jobs.items() if v["title"]}


# (name, url, parser). Add or remove pages here.
SOURCES = [
    ("Student.be (all)", "https://www.student.be/nl/studentenjobs/", parse_student_be),
    ("Student.be (Mechelen)", "https://www.student.be/nl/mechelen/studentenjobs/", parse_student_be),
    ("Student.be (Antwerpen)", "https://www.student.be/nl/antwerpen/studentenjobs/", parse_student_be),
    ("Jooble (jobstudenten)", "https://be.jooble.org/vacatures-jobstudenten", parse_jooble),
    ("Jooble (studentenjob)", "https://be.jooble.org/vacatures-studentenjob", parse_jooble),
]


# --------------------------------------------------------------- networking
def fetch(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
            "Upgrade-Insecure-Requests": "1",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    # Diagnostics so the Actions log shows what the site really sent back
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    print(f"  fetched {url} -> HTTP {resp.status}, {len(body)} chars, "
          f"title={title.group(1).strip()[:80] if title else None!r}")
    return body


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


# -------------------------------------------------------------------- state
def load_seen():
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text())
    return None


def save_seen(seen):
    newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
    SEEN_FILE.write_text(json.dumps(dict(newest), indent=0, sort_keys=True))


def wanted(job):
    title = job["title"].lower()
    if INCLUDE_KEYWORDS and not any(k.lower() in title for k in INCLUDE_KEYWORDS):
        return False
    return not any(k.lower() in title for k in EXCLUDE_KEYWORDS)


# --------------------------------------------------------------------- main
def main():
    dry_run = "--dry-run" in sys.argv
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not dry_run and not (token and chat_id):
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or use --dry-run).")

    def notify(text):
        if dry_run:
            print("[dry-run]", text.replace("\n", " | "))
        else:
            send_telegram(token, chat_id, text)

    all_jobs = {}
    for name, url, parser in SOURCES:
        try:
            page = fetch(url)
            found = parser(page)
            print(f"{name}: {len(found)} jobs")
            if not found:
                snippet = " ".join(re.sub(r"<[^>]+>", " ", page).split())[:400]
                print(f"  DEBUG page text starts: {snippet!r}")
                print(f"  DEBUG raw start: {page[:300]!r}")
            all_jobs.update(found)
        except Exception as exc:  # one broken site must not stop the others
            print(f"{name}: FAILED ({exc})", file=sys.stderr)

    if not all_jobs:
        sys.exit("No jobs fetched from any source - not touching seen.json.")

    now = datetime.now(timezone.utc).isoformat()
    seen = load_seen()

    if seen is None:  # first run: remember everything, don't spam
        save_seen({job_id: now for job_id in all_jobs})
        notify(f"✅ Student job alert is live. Tracking {len(all_jobs)} current jobs; "
               "you'll get a message for every new one.")
        return

    new_ids = [job_id for job_id in all_jobs if job_id not in seen]
    to_send = [all_jobs[i] for i in new_ids if wanted(all_jobs[i])]
    print(f"{len(new_ids)} new, {len(to_send)} match your filters")

    sent = 0
    for job in to_send[:MAX_MESSAGES_PER_RUN]:
        notify(f"🆕 {job['title']}\n{job['source']}\n{job['url']}")
        sent += 1
    if len(to_send) > MAX_MESSAGES_PER_RUN:
        extra = len(to_send) - MAX_MESSAGES_PER_RUN
        notify(f"…and {extra} more new student jobs: https://www.student.be/nl/studentenjobs/")

    for job_id in new_ids:  # only reached if sending did not raise
        seen[job_id] = now
    save_seen(seen)


if __name__ == "__main__":
    main()
