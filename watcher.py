"""Job-board checker.

Every run: reads each company's public job list (Greenhouse, Lever or Ashby),
keeps roles that pass the filters below, and emails any role it has not seen before.

Files it keeps in state/ (committed back to the repo after each run):
  boards.json - which job board each company was found on
  seen.json   - job IDs already reported, so you are only emailed new ones
"""
import json, os, re, smtplib, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
REDISCOVER_HOURS = 24  # retry companies with no board found once a day

# ---- Filters (edit freely) -------------------------------------------------
# A title containing any of these words is skipped.
EXCLUDE_TITLE = [
    "senior", "sr.", "sr ", "lead", "principal", "staff", "director", "manager",
    "head of", "vice president", "vp", "phd", "postdoc", "software engineer",
    "quantitative trader", "quant trader", "quantitative researcher", "prediction market",
]
US_WORDS = [
    "united states", "usa", "u.s.", "us-", "us ", "remote - us", "new york", "nyc", "chicago",
    "boston", "san francisco", "los angeles", "seattle", "miami", "austin", "dallas", "houston",
    "denver", "greenwich", "stamford", "philadelphia", "atlanta", "charlotte", "washington",
    "west palm", "palo alto", "menlo park", "mountain view", "san jose", "irvine", "san diego",
    "pittsburgh", "minneapolis", "jersey city", "bala cynwyd", "salt lake", "boulder", "tampa",
    "orlando", "mclean", "arlington", "plano", "phoenix", "portland", "nashville", "raleigh",
]
US_STATE_CODES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def title_ok(title):
    t = title.lower()
    return not any(re.search(r"(?<![a-z])" + re.escape(w.strip()) + r"(?![a-z])", t) for w in EXCLUDE_TITLE)


def location_ok(loc):
    """True for US locations. Blank or unclear locations are kept (better to over-include)."""
    if not loc or not loc.strip():
        return True
    l = loc.lower()
    if any(w in l for w in US_WORDS):
        return True
    if any(code in US_STATE_CODES for code in re.findall(r"\b([A-Z]{2})\b", loc)):
        return True
    if "remote" in l and not any(c in l for c in ["uk", "canada", "europe", "india", "emea", "apac"]):
        return True
    return False


# ---- Reading job boards ------------------------------------------------------
def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "job-watcher/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except (urllib.error.URLError, ValueError, TimeoutError):
        return None


def fetch_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    if not d or "jobs" not in d:
        return None
    return [{"id": f"gh-{slug}-{j['id']}", "title": j.get("title", ""),
             "location": (j.get("location") or {}).get("name", ""),
             "url": j.get("absolute_url", "")} for j in d["jobs"]]


def fetch_lever(slug):
    d = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(d, list):
        return None
    return [{"id": f"lv-{slug}-{j['id']}", "title": j.get("text", ""),
             "location": (j.get("categories") or {}).get("location", ""),
             "url": j.get("hostedUrl", "")} for j in d]


def fetch_ashby(slug):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if not d or "jobs" not in d:
        return None
    return [{"id": f"ab-{slug}-{j['id']}", "title": j.get("title", ""),
             "location": j.get("location", ""), "url": j.get("jobUrl", "")}
            for j in d["jobs"] if j.get("isListed", True)]


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def slug_guesses(company):
    base = re.sub(r"[^a-z0-9 ]", "", company["name"].lower()).split()
    guesses = list(company.get("try", [])) + ["".join(base), "-".join(base), base[0]]
    return list(dict.fromkeys(g for g in guesses if g))


def discover(company):
    """Find which board a company uses. Returns (platform, slug) or None.
    A board with zero jobs is not counted, to avoid matching an unrelated empty board."""
    for slug in slug_guesses(company):
        for platform, fn in FETCHERS.items():
            jobs = fn(slug)
            if jobs:
                return platform, slug
    return None


# ---- State -------------------------------------------------------------------
def load(name, default):
    p = os.path.join(STATE, name)
    return json.load(open(p)) if os.path.exists(p) else default


def save(name, data):
    os.makedirs(STATE, exist_ok=True)
    json.dump(data, open(os.path.join(STATE, name), "w"), indent=1, sort_keys=True)


# ---- Email -------------------------------------------------------------------
def build_email(new_jobs, coverage_note):
    rows = "".join(
        f"<tr><td>{j['company']}</td><td><a href='{j['url']}'>{j['title']}</a></td><td>{j['location']}</td></tr>"
        for j in sorted(new_jobs, key=lambda j: (j["company"], j["title"])))
    table = (f"<table border='1' cellpadding='4' style='border-collapse:collapse'>"
             f"<tr><th>Company</th><th>Role</th><th>Location</th></tr>{rows}</table>") if rows else ""
    return f"{table}{coverage_note}"


def send_email(subject, html):
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("TO_EMAIL", user)
    if not (user and pw):
        print("No email settings; printing instead.\n", subject, "\n", html)
        return
    msg = MIMEText(html, "html")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)


# ---- Main --------------------------------------------------------------------
def run(now=None):
    now = now or time.time()
    companies = json.load(open(os.path.join(HERE, "companies.json")))
    boards = load("boards.json", {})
    seen = set(load("seen.json", []))
    first_run = not seen
    newly_found_boards = []

    for c in companies:
        b = boards.get(c["name"])
        stale_miss = b and b.get("platform") is None and now - b.get("checked", 0) > REDISCOVER_HOURS * 3600
        if b is None or stale_miss:
            hit = discover(c)
            boards[c["name"]] = {"platform": hit[0] if hit else None,
                                 "slug": hit[1] if hit else None, "checked": now}
            if hit:
                newly_found_boards.append(c["name"])

    new_jobs = []
    for c in companies:
        b = boards[c["name"]]
        if not b["platform"]:
            continue
        jobs = FETCHERS[b["platform"]](b["slug"]) or []
        for j in jobs:
            if j["id"] in seen:
                continue
            seen.add(j["id"])
            if title_ok(j["title"]) and location_ok(j["location"]):
                new_jobs.append({**j, "company": c["name"]})

    covered = sorted(n for n, b in boards.items() if b["platform"])
    missing = sorted(n for n, b in boards.items() if not b["platform"])
    note = ""
    if first_run or newly_found_boards:
        note = (f"<p><b>Watching ({len(covered)}):</b> "
                + ", ".join(f"{n} ({boards[n]['platform']}/{boards[n]['slug']})" for n in covered)
                + f"</p><p><b>Not on Greenhouse/Lever/Ashby ({len(missing)}):</b> {', '.join(missing)}</p>")

    stamp = datetime.fromtimestamp(now, ZoneInfo("America/Chicago")).strftime("%b %d, %I:%M %p CT")
    if first_run:
        send_email(f"Job checker set up: {len(new_jobs)} open roles right now ({stamp})",
                   build_email(new_jobs, note))
    elif new_jobs or newly_found_boards:
        send_email(f"{len(new_jobs)} new job posting(s) ({stamp})", build_email(new_jobs, note))

    save("boards.json", boards)
    save("seen.json", sorted(seen))
    print(f"covered={len(covered)} missing={len(missing)} new={len(new_jobs)}")
    return new_jobs, boards


if __name__ == "__main__":
    run()
