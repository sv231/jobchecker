"""Job-board checker (version 2).

Every run: reads each company's public job list (Greenhouse, Lever or Ashby), keeps
roles that fit (role type, US location, 0-1 years of experience, not already applied
to), and emails any it hasn't reported before.

Files you can edit:
  companies.json - which firms to watch
  applied.txt    - roles you've applied to, one per line as "Company | Role title"

Files it keeps in state/ (saved back to the repo after each run):
  boards.json, seen.json, experience.json, filter_version.txt
"""
import html, json, os, re, smtplib, time, urllib.request, urllib.error
from datetime import datetime
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
REDISCOVER_HOURS = 24
FILTER_VERSION = "2"   # bump this after changing filters to get a fresh full list emailed
MAX_YEARS = 1          # drop roles asking for more than this many years of experience
SKIP_COMPANIES = {"Disney"}  # its Greenhouse board is a test page, not real jobs

# ---- Role filters -----------------------------------------------------------
# A title must contain at least one of these...
INCLUDE_TITLE = [
    "analyst", "associate", "trader", "trading", "data scien*", "data analy*", "analytic*",
    "strateg*", "fundamental research*", "fellow*", "rotational", "graduate program",
    "trading assistant", "finance", "credit", "portfolio", "investment", "macro",
    "deal", "business operations", "operator", "middle office", "trade support",
]
# ...and none of these.
EXCLUDE_TITLE = [
    "senior", "sr", "lead", "principal", "staff", "director", "manager", "head of",
    "vice president", "vp", "phd", "postdoc", "ii", "iii", "iv",
    "engineer*", "developer", "designer", "design", "architect",
    "recruit*", "sourcer", "counsel", "attorney", "paralegal", "legal", "tax",
    "accounting", "accountant", "payroll", "people partner", "executive assistant",
    "administrative", "coordinator", "producer", "writer", "translator", "contract",
    "account executive", "sales executive", "sales development", "consultant",
    "security", "network", "technician", "compliance", "complaints", "privacy", "audit",
    "quantitative research*", "quant research*",
    "quantitative trader", "quant trader", "prediction market*", "high school",
    "toronto", "london", "canada", "india", "singapore", "hong kong",
    "leader", "advisor", "business partner", "marketing", "media", "communications", "seo",
    "brand", "localization", "surveillance", "talent", "content", "video", "strategic sourcing",
    "accounts receivable", "procurement", "site reliability", "japanese language",
]
INTERN_WORDS = ["intern", "internship", "summer 20", "co-op"]


def _has(text, word):
    """Whole-word match. A word ending in '*' matches as a prefix (strateg* -> strategist).
    Plural/verb endings are allowed (market -> markets, trade -> trading is NOT implied)."""
    if word.endswith("*"):
        return re.search(r"(?<![a-z0-9])" + re.escape(word[:-1]), text) is not None
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?:s|es)?(?![a-z0-9])", text) is not None


def title_ok(title):
    t = title.lower()
    return any(_has(t, w) for w in INCLUDE_TITLE) and not any(_has(t, w) for w in EXCLUDE_TITLE)


def is_intern(title):
    t = title.lower()
    return any(w in t for w in INTERN_WORDS)


US_WORDS = [
    "united states", "usa", "u.s.", "new york", "nyc", "chicago", "boston", "san francisco",
    "los angeles", "seattle", "miami", "austin", "dallas", "houston", "denver", "greenwich",
    "stamford", "philadelphia", "atlanta", "charlotte", "washington", "west palm", "palo alto",
    "menlo park", "mountain view", "san jose", "san mateo", "irvine", "san diego", "pittsburgh",
    "minneapolis", "jersey city", "bala cynwyd", "salt lake", "boulder", "tampa", "orlando",
    "mclean", "arlington", "plano", "phoenix", "portland", "nashville", "raleigh", "redmond",
    "novato", "fort worth", "carteret",
]
US_STATE_CODES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IA KS KY LA MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def location_ok(loc, description=""):
    """US locations only. 'Remote' alone counts only if the description mentions the US."""
    l = (loc or "").lower()
    if any(w in l for w in US_WORDS) or re.search(r"\bus\b", l):
        return True
    if any(code in US_STATE_CODES for code in re.findall(r"\b([A-Z]{2})\b", loc or "")):
        return True
    if not l.strip() or l.strip() in ("remote", "hybrid", "multiple locations"):
        d = description.lower()
        return (not d) or "united states" in d or " u.s." in d or " us-based" in d
    return False


# ---- Experience check ---------------------------------------------------------
NUM = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
       "seven": 7, "eight": 8, "nine": 9, "ten": 10}
YEARS_RE = re.compile(
    r"(?<![\w.])(\d{1,2}|zero|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(?:\d{1,2})\s*)?\+?\s*(?:\(\d+\)\s*)?(?:years?|yrs?)(?![\w-])",
    re.I)


def to_text(raw):
    t = html.unescape(html.unescape(raw or ""))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))


def min_years_required(description):
    """Smallest 'N years ... experience' requirement found, or None if none is stated."""
    text = to_text(description)
    found = []
    for m in YEARS_RE.finditer(text):
        window = text[max(0, m.start() - 60): m.end() + 80].lower()
        if "experienc" not in window:
            continue
        n = m.group(1).lower()
        found.append(NUM[n] if n in NUM else int(n))
    return min(found) if found else None


# ---- Reading job boards -------------------------------------------------------
def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "job-watcher/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.load(r)
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        return None


def fetch_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    if not d or "jobs" not in d:
        return None
    return [{"id": f"gh-{slug}-{j['id']}", "title": (j.get("title") or "").strip(),
             "location": (j.get("location") or {}).get("name", ""),
             "url": j.get("absolute_url", ""), "description": None,
             "detail": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{j['id']}"}
            for j in d["jobs"]]


def fetch_lever(slug):
    d = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(d, list):
        return None
    out = []
    for j in d:
        desc = " ".join([j.get("descriptionPlain") or ""] +
                        [f"{l.get('text', '')} {l.get('content', '')}" for l in j.get("lists") or []] +
                        [j.get("additionalPlain") or ""])
        out.append({"id": f"lv-{slug}-{j['id']}", "title": (j.get("text") or "").strip(),
                    "location": (j.get("categories") or {}).get("location", ""),
                    "url": j.get("hostedUrl", ""), "description": desc})
    return out


def fetch_ashby(slug):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if not d or "jobs" not in d:
        return None
    return [{"id": f"ab-{slug}-{j['id']}", "title": (j.get("title") or "").strip(),
             "location": j.get("location", ""), "url": j.get("jobUrl", ""),
             "description": j.get("descriptionPlain") or j.get("descriptionHtml") or ""}
            for j in d["jobs"] if j.get("isListed", True)]


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def get_description(job):
    if job.get("description") is not None:
        return job["description"]
    d = get_json(job["detail"]) if job.get("detail") else None
    return (d or {}).get("content", "")


def slug_guesses(company):
    base = re.sub(r"[^a-z0-9 ]", "", company["name"].lower()).split()
    guesses = list(company.get("try", [])) + ["".join(base), "-".join(base), base[0]]
    return list(dict.fromkeys(g for g in guesses if g))


def discover(company):
    for slug in slug_guesses(company):
        for platform, fn in FETCHERS.items():
            if fn(slug):
                return platform, slug
    return None


# ---- State / applied list ----------------------------------------------------
def load(name, default):
    p = os.path.join(STATE, name)
    if not os.path.exists(p):
        return default
    return open(p).read().strip() if name.endswith(".txt") else json.load(open(p))


def save(name, data):
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, name), "w") as f:
        f.write(data) if isinstance(data, str) else json.dump(data, f, indent=1, sort_keys=True)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def load_applied():
    p = os.path.join(HERE, "applied.txt")
    out = set()
    if os.path.exists(p):
        for line in open(p):
            if "|" in line and not line.strip().startswith("#"):
                co, title = line.split("|", 1)
                out.add((norm(co), norm(title)))
    return out


# ---- Email -------------------------------------------------------------------
def table(jobs):
    rows = "".join(
        f"<tr><td>{j['company']}</td><td><a href='{j['url']}'>{html.escape(j['title'])}</a></td>"
        f"<td>{html.escape(j['location'])}</td><td>{j['exp']}</td></tr>"
        for j in sorted(jobs, key=lambda j: (j["company"], j["title"])))
    return ("<table border='1' cellpadding='4' style='border-collapse:collapse'>"
            "<tr><th>Company</th><th>Role</th><th>Location</th><th>Experience asked</th></tr>"
            f"{rows}</table>")


def build_email(jobs, note=""):
    ft = [j for j in jobs if not j["intern"]]
    it = [j for j in jobs if j["intern"]]
    parts = []
    if ft:
        parts.append(f"<h3>Full-time ({len(ft)})</h3>{table(ft)}")
    if it:
        parts.append(f"<h3>Internships ({len(it)})</h3>{table(it)}")
    return "".join(parts) + note


def send_email(subject, body):
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("TO_EMAIL", user)
    if not (user and pw):
        print("No email settings; printing instead.\n", subject, "\n", body[:2000])
        return
    msg = MIMEText(body, "html")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)


# ---- Main --------------------------------------------------------------------
def run(now=None):
    now = now or time.time()
    companies = [c for c in json.load(open(os.path.join(HERE, "companies.json")))
                 if c["name"] not in SKIP_COMPANIES]
    boards = load("boards.json", {})
    seen = set(load("seen.json", []))
    exp_cache = load("experience.json", {})
    rebaseline = load("filter_version.txt", "") != FILTER_VERSION
    applied = load_applied()

    newly_found = []
    for c in companies:
        b = boards.get(c["name"])
        stale = b and b.get("platform") is None and now - b.get("checked", 0) > REDISCOVER_HOURS * 3600
        if b is None or stale:
            hit = discover(c)
            boards[c["name"]] = {"platform": hit[0] if hit else None,
                                 "slug": hit[1] if hit else None, "checked": now}
            if hit:
                newly_found.append(c["name"])

    matches, all_ids = [], set()
    for c in companies:
        b = boards[c["name"]]
        if not b["platform"]:
            continue
        for j in FETCHERS[b["platform"]](b["slug"]) or []:
            all_ids.add(j["id"])
            if j["id"] in seen and not rebaseline:
                continue
            if not title_ok(j["title"]) or (norm(c["name"]), norm(j["title"])) in applied:
                continue
            if j["id"] not in exp_cache:
                desc = get_description(j)
                exp_cache[j["id"]] = {"years": min_years_required(desc),
                                      "us": location_ok(j["location"], to_text(desc))}
            e = exp_cache[j["id"]]
            if not e["us"] or (e["years"] is not None and e["years"] > MAX_YEARS):
                continue
            matches.append({**j, "company": c["name"], "intern": is_intern(j["title"]),
                            "exp": "not stated" if e["years"] is None else f"{e['years']}+ yrs"})

    covered = sorted(n for n, b in boards.items() if b["platform"] and n not in SKIP_COMPANIES)
    missing = sorted(n for n, b in boards.items() if not b["platform"] and n not in SKIP_COMPANIES)
    note = ""
    if rebaseline or newly_found:
        note = (f"<p><b>Watching ({len(covered)}):</b> {', '.join(covered)}</p>"
                f"<p><b>Not on Greenhouse/Lever/Ashby ({len(missing)}):</b> {', '.join(missing)}</p>")

    stamp = datetime.fromtimestamp(now, ZoneInfo("America/Chicago")).strftime("%b %d, %I:%M %p CT")
    if rebaseline:
        send_email(f"Job checker: {len(matches)} open roles that fit ({stamp})", build_email(matches, note))
    elif matches or newly_found:
        send_email(f"{len(matches)} new job posting(s) ({stamp})", build_email(matches, note))

    exp_cache = {k: v for k, v in exp_cache.items() if k in all_ids}  # forget closed roles
    save("boards.json", boards)
    save("seen.json", sorted(seen | all_ids))
    save("experience.json", exp_cache)
    save("filter_version.txt", FILTER_VERSION)
    print(f"covered={len(covered)} missing={len(missing)} emailed={len(matches)}")
    return matches, boards


if __name__ == "__main__":
    run()
