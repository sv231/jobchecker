"""Job-board checker (version 3).

Every run: reads each company's public job list (Greenhouse, Lever, Ashby, Workday,
SmartRecruiters, Eightfold or Amazon's own search), keeps
roles that fit (role type, US location, 0-1 years of experience, not already applied
to), and emails any it hasn't reported before.

Files you can edit:
  companies.json - which firms to watch
  applied.txt    - roles you've applied to, one per line as "Company | Role title"

Files it keeps in state/ (saved back to the repo after each run):
  boards.json, seen.json, experience.json, filter_version.txt
"""
import html, json, os, re, smtplib, time, urllib.parse, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
REDISCOVER_HOURS = 24
DISCOVERY_VERSION = "3"  # bump to force every company to be looked up again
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
    "brand", "localization", "surveillance", "talent", "content strateg*", "content writ*",
    "content market*", "content enablement", "video", "strategic sourcing",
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
    "novato", "fort worth", "carteret", "sf", "bay area", "remote in usa",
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
UA = {"User-Agent": "Mozilla/5.0 (job-watcher/3.0)", "Accept": "application/json"}


def get_json(url, data=None, timeout=25):
    """GET (or POST when data is given) and parse JSON. Returns None on any failure."""
    body = json.dumps(data).encode() if data is not None else None
    headers = dict(UA, **({"Content-Type": "application/json"} if body else {}))
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        return None


def final_url(url, timeout=10):
    """Follow redirects and return the URL we end up on (None on failure)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            return r.geturl()
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        return None


def fetch_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    if not d or "jobs" not in d:
        return None
    return [{"id": f"gh-{slug}-{j['id']}", "title": (j.get("title") or "").strip(),
             "location": (j.get("location") or {}).get("name", ""),
             "url": j.get("absolute_url", ""), "description": None,
             "detail": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{j['id']}",
             "detail_kind": "greenhouse"}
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


# Workday: slug is "host|tenant|site", e.g. "statestreet.wd1.myworkdayjobs.com|statestreet|Global".
# The careers page itself reads POST /wday/cxs/<tenant>/<site>/jobs (20 per page).
WORKDAY_QUERIES = ["analyst", "associate", "trading", "data", "intern"]
WORKDAY_PAGES = 5


def _wd_parts(slug):
    host, tenant, site = slug.split("|")
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    public = (f"https://{host}/recruiting/{tenant}/{site}" if "myworkdaysite" in host
              else f"https://{host}/{site}")
    return base, public, tenant


def fetch_workday(slug, queries=None):
    base, public, tenant = _wd_parts(slug)
    jobs, ok = {}, False
    for q in (queries or WORKDAY_QUERIES):
        for page in range(WORKDAY_PAGES):
            d = get_json(f"{base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": page * 20,
                                          "searchText": q})
            if not d or "jobPostings" not in d:
                break
            ok = True
            for j in d["jobPostings"]:
                path = j.get("externalPath") or ""
                if not path:
                    continue
                jobs[path] = {"id": f"wd-{tenant}-{path}", "title": (j.get("title") or "").strip(),
                              "location": j.get("locationsText") or "", "url": public + path,
                              "description": None, "detail": base + path, "detail_kind": "workday"}
            if len(d["jobPostings"]) < 20 or (page + 1) * 20 >= (d.get("total") or 0):
                break
    return list(jobs.values()) if ok else None


# SmartRecruiters (documented public Posting API): slug is the company identifier, e.g. "Visa".
def fetch_smartrecruiters(slug):
    out, offset, ok = [], 0, False
    while offset < 2000:
        d = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
                     f"?limit=100&offset={offset}&country=us")
        if not d or "content" not in d:
            break
        ok = True
        for j in d["content"]:
            loc = j.get("location") or {}
            out.append({"id": f"sr-{slug}-{j['id']}", "title": (j.get("name") or "").strip(),
                        "location": ", ".join(x for x in [loc.get("city"), loc.get("region"),
                                                          (loc.get("country") or "").upper()] if x),
                        "url": f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                        "description": None, "detail": j.get("ref"), "detail_kind": "smartrecruiters"})
        offset += 100
        if offset >= (d.get("totalFound") or 0):
            break
    return out if ok else None


# Eightfold career sites (e.g. Netflix): slug is "host|domain".
def fetch_eightfold(slug):
    host, domain = slug.split("|")
    out, start, ok = [], 0, False
    while start < 3000:
        d = get_json(f"https://{host}/api/apply/v2/jobs?domain={domain}&start={start}&num=100")
        if not d or "positions" not in d:
            break
        ok = True
        for j in d["positions"]:
            out.append({"id": f"ef-{domain}-{j['id']}", "title": (j.get("name") or "").strip(),
                        "location": j.get("location") or "; ".join(j.get("locations") or []),
                        "url": j.get("canonicalPositionUrl") or f"https://{host}/careers?pid={j['id']}",
                        "description": j.get("job_description") or None,
                        "detail": f"https://{host}/api/apply/v2/jobs/{j['id']}?domain={domain}",
                        "detail_kind": "eightfold"})
        start += len(d["positions"]) or 100
        if not d["positions"] or start >= (d.get("count") or 0):
            break
    return out if ok else None


# Amazon's own job search (amazon.jobs/en/search.json), US only, newest first.
AMAZON_QUERIES = ["analyst", "data scientist", "business intelligence", "finance", "economist"]


def fetch_amazon(slug):
    jobs, ok = {}, False
    for q in AMAZON_QUERIES:
        d = get_json("https://www.amazon.jobs/en/search.json?" + urllib.parse.urlencode(
            {"base_query": q, "country": "USA", "result_limit": 100, "offset": 0, "sort": "recent"}))
        if not d or "jobs" not in d:
            continue
        ok = True
        for j in d["jobs"]:
            jid = j.get("id_icims") or j.get("id")
            jobs[jid] = {"id": f"amz-{jid}", "title": (j.get("title") or "").strip(),
                         "location": j.get("location") or j.get("normalized_location") or "",
                         "url": "https://www.amazon.jobs" + (j.get("job_path") or ""),
                         "description": " ".join(filter(None, [j.get("basic_qualifications"),
                                                               j.get("preferred_qualifications")]))}
    return list(jobs.values()) if ok else None


# Aggregator: Simplify's public new-grad and internship lists on GitHub (updated constantly).
# Only roles at companies in companies.json are kept; duplicates of roles already found
# on a company's own board are dropped (same company + title).
AGGREGATOR_LISTS = [
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
]


def company_matcher(names):
    pats = [(n, re.compile(r"(?<![a-z0-9])" + re.escape(n.lower().replace(".", "")).replace(r"\ ", r"\s*")
                           + r"(?![a-z0-9])")) for n in names]
    def match(company_name):
        c = (company_name or "").lower().replace(".", "")
        for n, p in pats:
            if p.search(c):
                return n
        return None
    return match


def fetch_aggregators(company_names):
    match = company_matcher(company_names)
    out, ok = [], False
    for url in AGGREGATOR_LISTS:
        d = get_json(url, timeout=60)
        if not isinstance(d, list):
            continue
        ok = True
        for j in d:
            if not j.get("active") or j.get("is_visible") is False:
                continue
            name = match(j.get("company_name"))
            if not name:
                continue
            out.append({"id": f"agg-{j.get('id')}", "title": (j.get("title") or "").strip(),
                        "location": "; ".join(j.get("locations") or []), "url": j.get("url", ""),
                        "description": "", "company": name, "via": "Simplify list"})
    return out if ok else None


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
            "workday": fetch_workday, "smartrecruiters": fetch_smartrecruiters,
            "eightfold": fetch_eightfold, "amazon": fetch_amazon}
HEAVY = {"workday", "smartrecruiters", "eightfold", "amazon"}  # checked once an hour, not every run
HEAVY_MINUTES = 60


def get_detail(job):
    """Returns (description_text, extra_location_text) for a job."""
    if job.get("description") is not None:
        return job["description"], ""
    d = get_json(job["detail"]) if job.get("detail") else None
    if not d:
        return "", ""
    kind = job.get("detail_kind")
    if kind == "greenhouse":
        return d.get("content", ""), ""
    if kind == "workday":
        info = d.get("jobPostingInfo") or {}
        locs = [info.get("location") or ""] + list(info.get("additionalLocations") or [])
        return info.get("jobDescription", ""), "; ".join(l for l in locs if l)
    if kind == "smartrecruiters":
        secs = ((d.get("jobAd") or {}).get("sections") or {})
        return " ".join((v or {}).get("text", "") for v in secs.values() if isinstance(v, dict)), ""
    if kind == "eightfold":
        return d.get("job_description") or d.get("description") or "", ""
    return "", ""


def slug_guesses(company):
    base = re.sub(r"[^a-z0-9 ]", "", company["name"].lower()).split()
    guesses = list(company.get("try", [])) + ["".join(base), "-".join(base), base[0]]
    return list(dict.fromkeys(g for g in guesses if g))


WD_HOSTS = ["wd1", "wd5", "wd3", "wd12", "wd103", "wd10", "wd108", "wd501", "wd2", "wd101"]


def parse_workday_url(url):
    """'https://x.wd5.myworkdayjobs.com/en-US/Site/...' -> 'x.wd5.myworkdayjobs.com|x|Site'."""
    m = re.match(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", url or "")
    if m:
        return f"{m.group(1)}.{m.group(2)}.myworkdayjobs.com|{m.group(1)}|{m.group(3)}"
    m = re.match(r"https?://(wd\d+\.myworkdaysite\.com)/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([^/]+)/([^/?#]+)", url or "")
    if m:
        return f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
    return None


def discover_workday(entry):
    """entry is a full careers URL, or a bare tenant name to look up on the common Workday hosts."""
    if entry.startswith("http"):
        slugs = [parse_workday_url(entry)]
    else:
        slugs = []
        for wd in WD_HOSTS:
            landed = final_url(f"https://{entry}.{wd}.myworkdayjobs.com/")
            s = parse_workday_url(landed) if landed else None
            if s and not s.split("|")[2].lower().startswith(("login", "wday", "error")):
                slugs.append(s)
                break
    for s in slugs:
        if s and fetch_workday(s, queries=["analyst"]) is not None:
            return s
    return None


def discover(company):
    """Find which job system a company uses. Returns (platform, slug) or None.
    A board with zero jobs is not counted, to avoid matching an unrelated empty board."""
    if company.get("amazon"):
        return ("amazon", "us") if fetch_amazon("us") else None
    for host_domain in company.get("eightfold", []):
        if fetch_eightfold(host_domain):
            return "eightfold", host_domain
    for sr in company.get("smartrecruiters", []):
        if fetch_smartrecruiters(sr):
            return "smartrecruiters", sr
    for slug in slug_guesses(company):
        for platform in ("greenhouse", "lever", "ashby"):
            if FETCHERS[platform](slug):
                return platform, slug
    for entry in company.get("workday", []):
        s = discover_workday(entry)
        if s:
            return "workday", s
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
        f"<td>{html.escape(j['location'])}</td><td>{j['exp']}</td><td>{j.get('via', 'company site')}</td></tr>"
        for j in sorted(jobs, key=lambda j: (j["company"], j["title"])))
    return ("<table border='1' cellpadding='4' style='border-collapse:collapse'>"
            "<tr><th>Company</th><th>Role</th><th>Location</th><th>Experience asked</th><th>Found on</th></tr>"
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
    last_fetch = load("last_fetch.json", {})
    rebaseline = load("filter_version.txt", "") != FILTER_VERSION
    applied = load_applied()

    # 1) Find each company's job system (new companies, a new discovery version,
    #    or a company not found yet whose last try was over a day ago). Done in parallel.
    def needs_lookup(c):
        b = boards.get(c["name"])
        return (b is None or b.get("v") != DISCOVERY_VERSION or
                (b.get("platform") is None and now - b.get("checked", 0) > REDISCOVER_HOURS * 3600))
    todo = [c for c in companies if needs_lookup(c)]
    newly_found = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        for c, hit in zip(todo, pool.map(discover, todo)):
            old = boards.get(c["name"]) or {}
            boards[c["name"]] = {"platform": hit[0] if hit else None, "slug": hit[1] if hit else None,
                                 "checked": now, "v": DISCOVERY_VERSION}
            if hit and (old.get("platform"), old.get("slug")) != hit:
                newly_found.append(c["name"])

    # 2) Read job lists. Slower systems (Workday etc.) only once an hour.
    def due(c):
        b = boards[c["name"]]
        if not b["platform"]:
            return False
        if b["platform"] in HEAVY:
            return now - last_fetch.get(c["name"], 0) >= HEAVY_MINUTES * 60 - 30
        return True
    to_fetch = [c for c in companies if due(c)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        lists = list(pool.map(lambda c: FETCHERS[boards[c["name"]]["platform"]](boards[c["name"]]["slug"]),
                              to_fetch))

    candidates, fetched_ids, fetched_prefixes, counts = [], set(), set(), {}
    for c, jobs in zip(to_fetch, lists):
        if jobs is None:          # board didn't answer this time; try again next run
            continue
        last_fetch[c["name"]] = now
        counts[c["name"]] = len(jobs)
        fetched_prefixes.add(c["name"])
        for j in jobs:
            j["company"] = c["name"]
            fetched_ids.add(j["id"])
            if j["id"] in seen and not rebaseline:
                continue
            if not title_ok(j["title"]) or (norm(c["name"]), norm(j["title"])) in applied:
                continue
            candidates.append(j)

    # 2b) Aggregator lists (hourly). Keep roles at watched companies that pass the title filter.
    if now - last_fetch.get("__aggregators__", 0) >= HEAVY_MINUTES * 60 - 30:
        agg = fetch_aggregators([c["name"] for c in companies])
        if agg is not None:
            last_fetch["__aggregators__"] = now
            fetched_prefixes.add("__aggregators__")
            for j in agg:
                fetched_ids.add(j["id"])
                if j["id"] in seen and not rebaseline:
                    continue
                if title_ok(j["title"]) and (norm(j["company"]), norm(j["title"])) not in applied:
                    candidates.append(j)

    # 3) Open each new candidate once to check location and years of experience.
    need = [j for j in candidates if j["id"] not in exp_cache]
    with ThreadPoolExecutor(max_workers=8) as pool:
        details = list(pool.map(get_detail, need))
    for j, (desc, extra_loc) in zip(need, details):
        text = to_text(desc)
        loc = j["location"]
        if extra_loc and (not loc or re.match(r"^\d+\s+locations?$", loc.strip(), re.I)):
            loc = extra_loc
        exp_cache[j["id"]] = {"years": min_years_required(desc), "us": location_ok(loc, text),
                              "company": "__aggregators__" if j["id"].startswith("agg-") else j["company"],
                              "loc": loc}

    matches = []
    for j in candidates:
        e = exp_cache[j["id"]]
        if not e["us"] or (e["years"] is not None and e["years"] > MAX_YEARS):
            continue
        matches.append({**j, "location": e.get("loc") or j["location"], "intern": is_intern(j["title"]),
                        "exp": (f"{e['years']}+ yrs" if e["years"] is not None else
                                "not stated (from new-grad/intern list)" if j.get("via") else "not stated")})

    reported = set(load("reported_keys.json", []))
    unique, keys_now = [], set()
    for j in sorted(matches, key=lambda j: j["id"].startswith("agg-")):   # company boards win over the list
        k = norm(j["company"]) + "|" + norm(j["title"])
        if k in keys_now or (k in reported and not rebaseline):
            continue
        keys_now.add(k)
        unique.append(j)
    matches = unique
    save("reported_keys.json", sorted(reported | keys_now))

    covered = sorted(n for n, b in boards.items() if b["platform"] and n not in SKIP_COMPANIES)
    missing = sorted(n for n, b in boards.items() if not b["platform"] and n not in SKIP_COMPANIES)
    note = ""
    if rebaseline or newly_found:
        note = (f"<p><b>Watching ({len(covered)}):</b> "
                + ", ".join(f"{n} ({boards[n]['platform']})" for n in covered)
                + f"</p><p><b>Could not read ({len(missing)}):</b> {', '.join(missing)}</p>")

    stamp = datetime.fromtimestamp(now, ZoneInfo("America/Chicago")).strftime("%b %d, %I:%M %p CT")
    if rebaseline:
        send_email(f"Job checker: {len(matches)} open roles that fit ({stamp})", build_email(matches, note))
    elif matches or newly_found:
        send_email(f"{len(matches)} new job posting(s) ({stamp})", build_email(matches, note))

    # Forget cached checks only for roles that disappeared from a board we just read.
    exp_cache = {k: v for k, v in exp_cache.items()
                 if k in fetched_ids or v.get("company") not in fetched_prefixes}
    coverage = ["Company | System | Board | Jobs read last time"] + [
        f"{n} | {boards[n]['platform'] or 'not found'} | {boards[n]['slug'] or '-'} | {counts.get(n, '-')}"
        for n in sorted(boards) if n not in SKIP_COMPANIES]
    save("coverage.txt", "\n".join(coverage) + "\n")
    save("boards.json", boards)
    save("seen.json", sorted(seen | fetched_ids))
    save("experience.json", exp_cache)
    save("last_fetch.json", last_fetch)
    save("filter_version.txt", FILTER_VERSION)
    print("\n".join(coverage))
    print(f"covered={len(covered)} missing={len(missing)} emailed={len(matches)}")
    return matches, boards


if __name__ == "__main__":
    run()
