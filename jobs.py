#!/usr/bin/env python3
"""Job tracker: fetch job boards, track state in jobs.json, render output/jobs.html.

Supported: Greenhouse, Lever, Ashby, Workday, Oracle Cloud HCM, SmartRecruiters, Workable, Eightfold, Darwinbox,
MyNextHire, Radancy and Jibe career sites, Apple, Amazon, Atlassian, IBM.
Workday, Oracle, SmartRecruiters, Eightfold, Jibe, Apple, Amazon and IBM are fetched India-only. Anything else is a 'manual' board.

Usage:
  python jobs.py fetch                  # fetch boards, mark new jobs, expire missing ones
  python jobs.py fetch NAME ...         # refetch only these boards (exact names from companies.md)
  python jobs.py fetch --skip-linkedin  # every board except LinkedIn ones (fast, ~5 min)
  python jobs.py fetch --only-linkedin  # only LinkedIn boards (e.g. after LinkedIn rate-limited a run)
  python jobs.py review [--all]         # print condensed descriptions of 'new' jobs
  python jobs.py set ID key=value ...   # update fields (tier, status, exp, salary, referral, why, notes, title, loc, url, company, size=big|startup)
  python jobs.py add key=value ...      # add a manual job (company, title, loc, url required)
  python jobs.py list [status]          # list jobs, optionally by status
  python jobs.py render                 # regenerate output/jobs.html (interactive HTML dashboard)
  python jobs.py postdate URL ...       # posting date of X/Twitter status or LinkedIn post URLs (from the ID), age in days
"""
import html
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "jobs.json"
CACHE = ROOT / ".jobs_cache"
TODAY = date.today().isoformat()

ACTIVE = ("active",)
TRACKED = ("applied", "interviewing", "offer")
STATUSES = ("new", "active", "skip", "applied", "interviewing", "offer", "rejected", "archived")
TIER_ORDER = {"Strong": 0, "Good": 1, "Stretch": 2}


# ---------- state ----------

def load():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"jobs": {}, "boards": {}, "last_run": None, "last_changes": {}}


def save(st):
    STATE.write_text(json.dumps(st, indent=1, sort_keys=True), encoding="utf-8")


# ---------- config ----------

def parse_companies():
    boards = []
    for line in (ROOT / "companies.md").read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*-\s*(.+?):\s*(https?://\S+)", line)
        if not m:
            continue
        name, url = m.group(1).strip(), m.group(2).rstrip("/")
        if g := re.search(r"greenhouse\.io/(?:embed/job_board\?for=)?([^/?#]+)", url):
            boards.append((name, "greenhouse", g.group(1), url))
        elif g := re.search(r"jobs\.lever\.co/([^/?#]+)", url):
            boards.append((name, "lever", g.group(1), url))
        elif g := re.search(r"jobs\.ashbyhq\.com/([^/?#]+)", url):
            boards.append((name, "ashby", g.group(1), url))
        elif g := re.search(r"([\w-]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", url):
            host = g.group(1)
            boards.append((name, "workday", f"{host}|{host.split('.')[0]}|{g.group(2)}", url))
        elif g := re.search(r"(wd\d+\.myworkdaysite\.com)/recruiting/([\w-]+)/([\w-]+)", url):
            host, ten, site = g.groups()
            boards.append((name, "workday", f"{host}|{ten}|{site}", url))
        elif g := re.search(r"([\w.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/\w+/sites/([\w-]+)", url):
            boards.append((name, "oracle", f"{g.group(1)}|{g.group(2)}", url))
        elif g := re.search(r"smartrecruiters\.com/([\w-]+)", url):
            boards.append((name, "smartrecruiters", g.group(1), url))
        elif g := re.search(r"apply\.workable\.com/([\w-]+)", url):
            boards.append((name, "workable", g.group(1), url))
        elif g := re.search(r"https?://([\w.-]+)/careers\?(?:.*&)?domain=([\w.-]+)", url):  # Eightfold URL scheme
            boards.append((name, "eightfold", f"{g.group(1)}|{g.group(2)}", url))
        elif g := re.search(r"([\w-]+\.darwinbox\.in)", url):
            boards.append((name, "darwinbox", g.group(1), url))
        elif g := re.search(r"([\w-]+\.mynexthire\.com)", url):
            boards.append((name, "mynexthire", g.group(1), url))
        elif "ibm.com" in url and "careers" in url:
            boards.append((name, "ibm", "ibm", url))
        elif g := re.search(r"https?://([\w.-]+)/careers-home", url):  # Jibe (iCIMS) career site
            boards.append((name, "jibe", g.group(1), url))
        elif "/search-jobs/" in url:
            boards.append((name, "radancy", url, url))
        elif g := re.search(r"linkedin\.com/jobs/search/?\?(?:.*&)?f_C=(\d+)", url):
            boards.append((name, "linkedin", g.group(1), url))
        elif re.search(r"linkedin\.com/jobs/search/?\?(?:.*&)?keywords=", url):  # keyword search across all companies
            boards.append((name, "linkedin-search", re.sub(r"\W+", "-", name.lower()).strip("-"), url))
        elif g := re.search(r"https?://([\w.-]+\.recruitee\.com)|https?://([\w.-]+)/api/offers", url):
            boards.append((name, "recruitee", g.group(1) or g.group(2), url))
        elif "google.com/about/careers" in url:
            boards.append((name, "google", "google", url))
        elif "jobs.apple.com" in url:
            boards.append((name, "apple", "apple", url))
        elif "amazon.jobs" in url:
            boards.append((name, "amazon", "amazon", url))
        elif "atlassian.com/company/careers" in url:
            boards.append((name, "atlassian", "atlassian", url))
        elif g := re.search(r"([\w-]+\.zohorecruit\.(?:com|in))", url):
            boards.append((name, "zoho", g.group(1), url))
        elif g := re.search(r"jobs\.gem\.com/([\w-]+)", url):
            boards.append((name, "gem", g.group(1), url))
        elif g := re.search(r"([\w-]+\.keka\.com)/careers", url):
            boards.append((name, "keka", g.group(1), url))
        elif g := re.search(r"([\w-]+)\.(?:recruiterbox\.com|hire\.trakstar\.com)", url):
            boards.append((name, "trakstar", g.group(1), url))
        elif g := re.search(r"([\w-]+\.applytojob\.com)", url):
            boards.append((name, "jazzhr", g.group(1), url))
        elif "news.ycombinator.com" in url and "whoishiring" in url:
            boards.append((name, "hn", "whoishiring", url))
        elif "himalayas.app" in url:
            boards.append((name, "himalayas", "india-entry", url))
        elif "remotive.com" in url:
            boards.append((name, "remotive", "software-dev", url))
        else:
            boards.append((name, "manual", None, url))
    return boards


def parse_prefilter():
    text = (ROOT / "criteria.md").read_text(encoding="utf-8")
    block = re.search(r"```prefilter\n(.*?)```", text, re.S).group(1)
    cfg = {}
    for line in block.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            cfg[k] = float(v) if k == "max_years" else re.compile(v, re.I)
    return cfg


YR = r"(?:years?|yrs?)"
NUM = r"(\d{1,2}(?:\.\d)?)"
YEAR_PATTERNS = [
    NUM + r"\s*\+?\s*(?:-|–|—|to)\s*\d{1,2}(?:\.\d)?\s*\+?\s*" + YR,   # 2-4 years, 5 - 10yrs
    NUM + r"\s*(?:\+|plus)\s*" + YR,                                    # 3+ years
    r"(?:at least|minimum(?: of)?|min\.?|over)\s*" + NUM + r"\s*" + YR,  # at least 2 years
    NUM + r"\s*" + YR + r"\s+(?:of\s+)?(?:[\w/-]+\s+){0,4}experience",  # 2 years of backend experience
    r"\bexp(?:erience)?\s*:\s*" + NUM,                                  # Exp: 5 - 10yrs
]


EXP_CONTEXT = re.compile(r"experience|\bexp\b|exp:|building|working|developing|development|professional|industry|"
                         r"hands.on|\brole\b|programming|engineering|background", re.I)


TIMEFRAME = re.compile(r"\b(?:next|past|last|within|in the coming|for over|more than a|over the)\s*$", re.I)


def required_years(desc):
    """Largest minimum-years requirement stated in the description, or None if none is stated."""
    found = []
    for i, pat in enumerate(YEAR_PATTERNS):
        for m in re.finditer(pat, desc, re.I):
            window = desc[max(0, m.start() - 80): m.end() + 80]
            before = desc[max(0, m.start() - 25): m.start()]
            # ranges, "N+ years" and "at least N years" are requirements on their own; bare "N years" needs context
            if (i <= 2 or EXP_CONTEXT.search(window)) and not TIMEFRAME.search(before):
                n = float(m.group(1))
                if n <= 15:
                    found.append(n)
        if i == 0:  # blank out ranges so later patterns don't read "2-4 years" as 4
            desc = re.sub(pat, lambda m: " " * len(m.group(0)), desc, flags=re.I)
    return max(found) if found else None


def passes_basic(cfg, title, loc):
    # aggregator jobs (HN, Himalayas, Remotive) are titled "Company: Role", so company_exclude matches the title start
    if "company_exclude" in cfg and cfg["company_exclude"].search(title):
        return False
    return bool(cfg["title_include"].search(title)
                and not cfg["title_exclude"].search(title)
                and any(cfg["location_include"].search(p.strip()) for p in re.split(r"[;/]", loc) + [loc]))


def passes_years(cfg, desc):
    yrs = required_years(desc)
    return yrs is None or yrs <= cfg.get("max_years", 99)


def passes(cfg, title, loc, desc=""):
    return passes_basic(cfg, title, loc) and passes_years(cfg, desc)


# ---------- fetch ----------

def get_json(url, body=None):
    headers = {"User-Agent": "Mozilla/5.0 job-tracker", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers)
    for attempt in range(7):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 4:
                raise
            time.sleep(int(e.headers.get("Retry-After") or 0) or 5 * 2 ** attempt)  # rate limited: back off


INDIA = re.compile(r"india|bengal|bangalore|hyderabad|pune|mumbai|chennai|gurgaon|gurugram|noida|delhi", re.I)
MAX_POSTINGS = 3000  # safety cap per board


def lazy(fn):
    """Mark a description as fetched on demand (only for new jobs that pass the title/location prefilter)."""
    return {"desc_fn": fn}


def workday_facets(facets, param=None, out=None):
    out = [] if out is None else out
    for f in facets:
        p = f.get("facetParameter", param)
        if "values" in f:
            workday_facets(f["values"], p, out)
        elif "descriptor" in f:
            out.append((p, f["descriptor"], f.get("id")))
    return out


def fetch_workday(token):
    host, tenant, site = token.split("|")
    public = f"https://{host}/recruiting/{tenant}/{site}" if "myworkdaysite" in host else f"https://{host}/{site}"
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
    vals = workday_facets(get_json(api + "/jobs", body).get("facets", []))
    country = [(p, i) for p, d, i in vals if d.strip().lower() == "india"]
    if country:
        body["appliedFacets"] = {country[0][0]: [country[0][1]]}
    else:
        cities = [(p, i) for p, d, i in vals if p == "locations" and INDIA.search(d)]
        if cities:
            body["appliedFacets"] = {"locations": [i for _, i in cities]}
    india_only = bool(body["appliedFacets"])
    total, offset = None, 0
    while offset < MAX_POSTINGS:
        d = get_json(api + "/jobs", dict(body, offset=offset))
        total = d.get("total") or total or 0
        posts = d.get("jobPostings", [])
        for p in posts:
            path = p.get("externalPath", "")
            if not path:
                continue
            loc = p.get("locationsText", "")
            if india_only and not INDIA.search(loc):
                loc = f"{loc}; India"
            yield dict(id=path.rsplit("_", 1)[-1], title=p.get("title", ""), loc=loc, url=public + path,
                       **lazy(lambda path=path: clean(get_json(api + path)["jobPostingInfo"].get("jobDescription"))))
        offset += 20
        if not posts or offset >= total:
            break


def fetch_oracle(token):
    host, site = token.split("|")
    api = f"https://{host}/hcmRestApi/resources/latest"
    f = get_json(f"{api}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList,locationsFacet"
                 f"&finder=findReqs;siteNumber={site},facetsList=LOCATIONS,limit=1")
    india = [l["Id"] for l in f["items"][0].get("locationsFacet", []) if l.get("Name") == "India"]
    loc_param = f",selectedLocationsFacet={india[0]}" if india else ""
    offset = 0
    while offset < MAX_POSTINGS:
        d = get_json(f"{api}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList"
                     f"&finder=findReqs;siteNumber={site},limit=25,offset={offset}{loc_param},sortBy=POSTING_DATES_DESC")
        item = d["items"][0]
        reqs = item.get("requisitionList", [])
        for r in reqs:
            rid = r["Id"]

            def desc(rid=rid):
                x = get_json(f"{api}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                             f"&finder=ById;Id=%22{rid}%22,siteNumber={site}")["items"][0]
                return clean(" ".join(x.get(k) or "" for k in (
                    "ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")))
            yield dict(id=str(rid), title=r.get("Title", ""), loc=r.get("PrimaryLocation", ""),
                       url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}", **lazy(desc))
        offset += 25
        if not reqs or offset >= item.get("TotalJobsCount", 0):
            break


def fetch_smartrecruiters(company):
    api = f"https://api.smartrecruiters.com/v1/companies/{company}/postings"
    offset = 0
    while offset < MAX_POSTINGS:
        d = get_json(f"{api}?limit=100&offset={offset}&country=in")
        for p in d.get("content", []):
            l = p.get("location") or {}
            loc = ", ".join(x for x in (l.get("city"), l.get("country", "").upper()) if x).replace(", IN", ", India")
            if l.get("remote"):
                loc += " (remote)"

            def desc(pid=p["id"]):
                s = get_json(f"{api}/{pid}").get("jobAd", {}).get("sections", {})
                return clean(" ".join((v or {}).get("text", "") for v in s.values()))
            yield dict(id=p["id"], title=p.get("name", ""), loc=loc,
                       url=f"https://jobs.smartrecruiters.com/{company}/{p['id']}", **lazy(desc))
        offset += 100
        if offset >= d.get("totalFound", 0):
            break


def fetch_workable(account):
    d = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{account}?details=true")
    for j in d.get("jobs", []):
        loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x) + (" (remote)" if j.get("telecommuting") else "")
        yield dict(id=j["shortcode"], title=j["title"], loc=loc, url=j.get("url") or j.get("application_url", ""),
                   desc=clean(j.get("description", "") + " " + j.get("requirements", "")))


def fetch_amazon():
    offset = 0
    while offset < MAX_POSTINGS:
        d = get_json("https://www.amazon.jobs/en/search.json?country=IND&category%5B%5D=software-development"
                     f"&result_limit=100&offset={offset}&sort=recent")
        for j in d.get("jobs", []):
            yield dict(id=str(j["id_icims"]), title=j["title"], loc=j.get("normalized_location") or j.get("location", ""),
                       url="https://www.amazon.jobs" + j["job_path"],
                       desc=clean(j.get("description", "") + " " + j.get("basic_qualifications", "")))
        offset += 100
        if offset >= d.get("hits", 0):
            break


def fetch_eightfold(token):
    host, domain = token.split("|")
    try:
        get_json(f"https://{host}/api/pcsx/search?domain={domain}&query=&location=India&start=0")
    except urllib.error.HTTPError:  # older tenants only serve the v2 apply API
        yield from fetch_eightfold_v2(host, domain)
        return
    start = 0
    while start < MAX_POSTINGS:
        d = get_json(f"https://{host}/api/pcsx/search?domain={domain}&query=&location=India&start={start}")["data"]
        posts = d.get("positions", [])
        for p in posts:
            def desc(pid=p["id"]):
                time.sleep(1)  # Eightfold rate-limits bursts
                x = get_json(f"https://{host}/api/pcsx/position_details?position_id={pid}&domain={domain}&hl=en")
                return clean(x["data"].get("jobDescription"))
            yield dict(id=str(p["id"]), title=p["name"], loc="; ".join(p.get("locations") or []),
                       url=f"https://{host}{p.get('positionUrl') or '/careers/job/' + str(p['id'])}", **lazy(desc))
        start += len(posts)
        if not posts or start >= d.get("count", 0):
            break


def fetch_eightfold_v2(host, domain):
    start = 0
    while start < MAX_POSTINGS:
        d = get_json(f"https://{host}/api/apply/v2/jobs?domain={domain}&location=India&start={start}&num=10")
        posts = d.get("positions", [])
        for p in posts:
            def desc(pid=p["id"]):
                time.sleep(1)
                return clean(get_json(f"https://{host}/api/apply/v2/jobs/{pid}?domain={domain}").get("job_description"))
            yield dict(id=str(p["id"]), title=p["name"], loc="; ".join(p.get("locations") or [p.get("location", "")]),
                       url=p.get("canonicalPositionUrl") or f"https://{host}/careers/job/{p['id']}", **lazy(desc))
        start += len(posts)
        if not posts or start >= d.get("count", 0):
            break


def fetch_zoho(host):
    # Zoho Recruit career site: the job list is a JSON array in a hidden <input id="jobs">
    m = re.search(r'<input type="hidden" value="(\[[^"]*)" id="jobs"', get_html(f"https://{host}/jobs/Careers"))
    for j in json.loads(html.unescape(m.group(1))) if m else []:
        loc = ", ".join(x for x in (j.get("City"), j.get("State"), j.get("Country")) if x)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", j["Posting_Title"]).strip("-")
        yield dict(id=j["id"], title=j["Posting_Title"], loc=loc + (" (remote)" if j.get("Remote_Job") else ""),
                   url=f"https://{host}/jobs/Careers/{j['id']}/{slug}", desc=clean(j.get("Job_Description")))


def fetch_gem(slug):
    for j in get_json(f"https://api.gem.com/job_board/v0/{slug}/job_posts/"):
        locs = [(o.get("location") or {}).get("name") or o.get("name", "") for o in j.get("offices") or []]
        locs = locs or [(j.get("location") or {}).get("name", "")]
        yield dict(id=j["id"], title=j["title"].strip(), loc="; ".join(l for l in locs if l),
                   url=j["absolute_url"], desc=j.get("content_plain") or clean(j.get("content")))


def fetch_recruitee(host):
    # Recruitee career sites (also on custom domains) serve every offer with full text at /api/offers/
    for o in get_json(f"https://{host}/api/offers/").get("offers", []):
        loc = o.get("location") or ", ".join(x for x in (o.get("city"), o.get("country")) if x)
        if o.get("remote"):
            # Recruitee only flags "remote"; treat it as worldwide unless the title names a region (Tether: all remote roles are worldwide)
            region = re.search(r"\b(europe|emea|us|usa|uk|latam|americas|cet|est|pst)\b", o["title"] + " " + loc, re.I)
            loc = f"{loc} (remote{'' if region else ', worldwide'})"
        yield dict(id=o["id"], title=o["title"].strip(), loc=loc, url=o.get("careers_url") or "",
                   desc=clean((o.get("description") or "") + " " + (o.get("requirements") or "")))


LINKEDIN_LOCK = threading.Lock()
LINKEDIN_DOWN = threading.Event()  # set once LinkedIn keeps rate-limiting: later requests fail fast instead of backing off
LINKEDIN_CAP = 150  # results paged per LinkedIn query (10 per request; 300 until 2026-11-23); see fetch_linkedin
LINKEDIN_TRUNCATED = set()  # queries that hit LINKEDIN_CAP: their unseen jobs are checked before expiring


def linkedin_get(url):
    # LinkedIn's guest endpoints throttle bursts: serialise requests across boards and back off on 429.
    # Backoff is 10+20+40+80 s; if a request still fails, LinkedIn is throttling the whole run, so every later
    # LinkedIn request fails at once (boards report an error, their jobs stay untouched) instead of waiting
    # ~10 minutes each (a 2026-11-19 run spent over an hour in backoff).
    for attempt in range(5):
        if LINKEDIN_DOWN.is_set():
            raise RuntimeError("LinkedIn rate limit: skipped (refetch later with `fetch --only-linkedin`)")
        with LINKEDIN_LOCK:
            time.sleep(1.5)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/124"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code not in (429, 999):
                    raise
                if attempt == 4:
                    LINKEDIN_DOWN.set()
                    raise
        time.sleep(10 * 2 ** attempt)


def fetch_linkedin(query, search=False):
    # Guest job search: one company in India (query "f_C=..&location=India") or a keyword search across companies
    # (query copied from the board URL: keywords, location, f_TPR=r604800 for "past week").
    # The guest API ignores level/function filters (f_E) and sortBy; the prefilter does the filtering. It returns
    # 10 cards per page, so `start` must step by 10 (stepping by 25 skipped 15 of every 25 postings until 2026-11-14).
    # Paging stops at LINKEDIN_CAP results (was 1000 until 2026-11-19: big boards took 100 requests each). A capped
    # query without a date filter is re-run with f_TPR=r604800 (past week, which the guest API honours) so new
    # postings beyond the cap are still found; the query is recorded in LINKEDIN_TRUNCATED so cmd_fetch doesn't
    # expire jobs that were merely past the cap.
    seen = set()
    yield from linkedin_pages(query, search, seen)
    if query in LINKEDIN_TRUNCATED and "f_TPR=" not in query:
        yield from linkedin_pages(query + "&f_TPR=r604800", search, seen)


def linkedin_pages(query, search, seen):
    base = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{query}"
    for start in range(0, LINKEDIN_CAP + 10, 10):
        if start == LINKEDIN_CAP:
            LINKEDIN_TRUNCATED.add(query)
            break
        cards = re.split(r"<li>", linkedin_get(f"{base}&start={start}"))[1:]
        for c in cards:
            jid = re.search(r"urn:li:jobPosting:(\d+)", c)
            t = re.search(r'base-search-card__title">\s*(.*?)\s*</h3>', c, re.S)
            if not jid or not t or jid.group(1) in seen:
                continue
            seen.add(jid.group(1))
            loc = re.search(r'job-search-card__location">\s*(.*?)\s*</span>', c, re.S)
            title = html.unescape(re.sub(r"<[^>]+>", " ", t.group(1))).strip()
            if not title:
                continue
            if search:  # aggregator style "Company: Role", so company_exclude and review see the employer
                co = re.search(r'base-search-card__subtitle">.*?>\s*(.*?)\s*</a>', c, re.S)
                title = f"{html.unescape(co.group(1)) if co else '?'}: {title}"

            def desc(jid=jid.group(1)):
                h = linkedin_get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}")
                crit = re.findall(r'description__job-criteria-text[^>]*>\s*(.*?)\s*</span>', h, re.S)
                body = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', h, re.S)
                return ("Seniority: " + ", ".join(crit[:2]) + ". " if crit else "") + clean(body.group(1) if body else "")
            yield dict(id=jid.group(1), title=title, loc=html.unescape(loc.group(1)) if loc else "India",
                       url=f"https://www.linkedin.com/jobs/view/{jid.group(1)}", **lazy(desc))
        if len(cards) < 10:
            break


def linkedin_closed(job_id):
    # Search boards only list recent postings, so a job missing from results isn't necessarily closed: ask the posting.
    try:
        h = linkedin_get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}")
    except urllib.error.HTTPError as e:
        return e.code in (404, 410)
    return "No longer accepting applications" in h


def linkedin_query(board):
    # the guest-API query string for a LinkedIn board (company board or keyword search)
    return f"f_C={board[2]}&location=India" if board[1] == "linkedin" else search_query(board[3])


def search_query(url):
    # keep only the search parameters the guest API understands
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    keep = {k: v[0] for k, v in q.items() if k in ("keywords", "location", "geoId", "f_TPR", "f_WT", "distance")}
    return urllib.parse.urlencode(keep)


def fetch_google():
    # Google's results page is server-rendered; target_level=EARLY is Google's own early-career level.
    # Titles get an " [Early]" tag so criteria.md can let Google's entry-level "Software Engineer II" through.
    base = "https://www.google.com/about/careers/applications/jobs/results/"
    seen = set()
    for page in range(1, 30):
        h = get_html(f"{base}?location=India&target_level=EARLY&page={page}")
        cards = re.split(r"<li\s+[^>]*ssk='", h)[1:]
        new = 0
        for c in cards:
            m = re.search(r"jsdata=\"Aiqs8c;(\d+);", c)
            t = re.search(r"<h3[^>]*>(.*?)</h3>", c)
            if not m or not t or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            new += 1
            loc = "; ".join(dict.fromkeys(re.findall(r"place</i><span[^>]*>(.*?)</span>", c)))
            q = re.search(r"<h4>Minimum qualifications</h4>(.*?)</ul>", c, re.S)
            href = re.search(r'href="(jobs/results/[^"?]+)', c)
            yield dict(id=m.group(1), title=html.unescape(t.group(1)) + " [Early]", loc=loc or "India",
                       url="https://www.google.com/about/careers/applications/" + (href.group(1) if href else f"jobs/results/{m.group(1)}"),
                       desc="Minimum qualifications: " + clean(q.group(1) if q else ""))
        if not new:
            break


def fetch_keka(host):
    for j in get_json(f"https://{host}/careers/api/jobs/default/active"):
        locs = [", ".join(x for x in (l.get("name"), l.get("city"), l.get("countryName")) if x)
                for l in j.get("jobLocations") or []]
        yield dict(id=str(j["id"]), title=j["title"], loc="; ".join(locs) or "India",
                   url=f"https://{host}/careers/jobdetails/{j['id']}",
                   desc=f"Experience: {j.get('experience', '')}. " + clean(j.get("description")))


def fetch_trakstar(client):  # Trakstar Hire, formerly Recruiterbox
    offset = 0
    while offset < MAX_POSTINGS:
        d = get_json(f"https://jsapi.recruiterbox.com/v1/openings?client_name={client}&limit=20&offset={offset}")
        for o in d.get("objects", []):
            l = o.get("location") or {}
            loc = ", ".join(x for x in (l.get("city"), l.get("state"), l.get("country")) if x)
            yield dict(id=o["id"], title=o["title"].strip(), loc=loc + (" (remote)" if o.get("allows_remote") else ""),
                       url=o.get("hosted_url") or "", desc=clean(o.get("description")))
        offset += 20
        if offset >= d.get("meta", {}).get("total", 0):
            break


def fetch_darwinbox(host):
    page = 1
    while page < 50:
        m = get_json(f"https://{host}/ms/candidateapi/job?page={page}&limit=50")["message"]
        jobs = m.get("jobs", [])
        for j in jobs:
            lo, hi = j.get("experience_from_num"), j.get("experience_to_num")
            locs = j.get("officelocation_show_arr") or j.get("officelocation_arr") or []
            if isinstance(locs, str):  # some tenants (RED Health) send one string, which "; ".join split into letters
                locs = [locs]
            loc = "; ".join(locs) or "India"
            yield dict(id=j["id"], title=j.get("designation_display_name") or j.get("title", ""), loc=f"{loc}; India",
                       url=f"https://{host}/ms/candidate/careers/{j['id']}",
                       desc=f"Experience: {lo}-{hi} years" if lo not in (None, "") else "")
        if len(jobs) < 50:
            break
        page += 1


def fetch_mynexthire(host):
    d = get_json(f"https://{host}/employer/careers/reqlist/get", {"source": "careers", "code": "", "filterByBuId": -1})
    for r in d.get("reqDetailsBOList", []):
        lo, hi = r.get("expMin"), r.get("expMax")
        exp = f"Experience: {lo:g}-{hi:g} years. " if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) else ""
        yield dict(id=str(r["reqId"]), title=r.get("reqTitle", ""), loc=r.get("location", ""),
                   url=f"https://{host}/employer/jobs?src=careers&reqId={r['reqId']}",
                   desc=exp + clean(r.get("jdDisplay")))


def fetch_ibm():
    offset = 0
    while offset < MAX_POSTINGS:
        d = get_json("https://www-api.ibm.com/search/api/v2", {
            "appId": "careers", "scopes": ["careers2"], "query": {"bool": {"must": []}},
            "post_filter": {"term": {"field_keyword_05": "India"}}, "size": 100, "from": offset,
            "lang": "zz", "sm": {"query": "", "lang": "zz"},
            "_source": ["url", "title", "description", "field_keyword_18", "field_keyword_19"]})
        hits = d["hits"]["hits"]
        for h in hits:
            s = h["_source"]
            level = s.get("field_keyword_18", "")
            # IBM's level field is the only seniority signal: detail pages block scripts (HTTP 202, empty body).
            # "Professional" roles are mostly 3+ years, so under the strict experience rule only Entry Level is kept.
            if level != "Entry Level":
                continue
            yield dict(id=s["url"].rsplit("=", 1)[-1], title=s["title"], loc=s.get("field_keyword_19", "") + "; India",
                       url=s["url"], desc=f"IBM level: {level}. " + clean(s.get("description", "")))
        offset += len(hits)
        if not hits or offset >= d["hits"]["total"]["value"]:
            break


def get_html(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 job-tracker"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.read().decode("utf-8", "replace")


def fetch_radancy(search_url):
    # Radancy (TMP) career sites: server-rendered search results, 15 per page (?p=N).
    # The URL in companies.md is a country-filtered search, e.g. /search-jobs/India/{companyId}/2/1269750/...
    base = re.match(r"https?://[^/]+", search_url).group(0)
    page, pages = 1, 1
    while page <= min(pages, 200):
        t = get_html(f"{search_url}{'&' if '?' in search_url else '?'}p={page}")
        pages = int((re.search(r'data-total-pages="(\d+)"', t) or [0, 1])[1])
        for m in re.finditer(r'<a[^>]+href="(/job/[^"]+)"[^>]*>(.*?)</a>', t, re.S):
            path, block = m.group(1), m.group(2)
            tm = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.S)
            if not tm:
                continue
            title = clean(tm.group(1))
            # location markup differs per site: <span class="job-location">X</span> or nested "Location:" spans
            lm = re.search(r'class="[^"]*job-location[^"]*"[^>]*>(.*?)(?=<span class="job-|$)', block, re.S)
            loc = re.sub(r"^Location:\s*", "", clean(lm.group(1))) if lm else ""

            def desc(u=base + path):
                page_html = re.sub(r"<script.*?</script>|<style.*?</style>", " ", get_html(u), flags=re.S)
                m2 = re.search(r'<div class="ats-description[^"]*">(.*?)</div>\s*</section>', page_html, re.S)
                return clean(m2.group(1) if m2 else page_html)
            yield dict(id=path.rstrip("/").rsplit("/", 1)[-1], title=title, loc=loc or "India", url=base + path, **lazy(desc))
        page += 1


def fetch_jibe(host):
    # Jibe (iCIMS) career sites: public JSON at /api/jobs, filtered to India, 100 per page.
    page = 1
    while page <= 50:
        d = get_json(f"https://{host}/api/jobs?location=India&page={page}&limit=100")
        jobs = d.get("jobs", [])
        for x in jobs:
            j = x.get("data", {})
            yield dict(id=str(j.get("req_id") or j.get("slug")), title=j.get("title", ""),
                       loc=j.get("full_location") or j.get("location_name") or "India",
                       url=j.get("apply_url") or f"https://{host}/careers-home/jobs/{j.get('slug')}",
                       desc=clean(" ".join(j.get(k) or "" for k in ("description", "qualifications", "responsibilities"))))
        if len(jobs) < 100 or page * 100 >= d.get("totalCount", 0):
            break
        page += 1


def fetch_apple():
    # jobs.apple.com search pages embed results as JSON (window.__staticRouterHydrationData); India only, 20/page.
    base = "https://jobs.apple.com/en-in"
    page, seen = 1, 0
    while page <= 60:
        t = get_html(f"{base}/search?location=india-INDC&page={page}")
        m = re.search(r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\("(.*?)"\);', t, re.S)
        if not m:
            raise ValueError("Apple jobs page format changed")
        sr = json.loads(json.loads('"' + m.group(1) + '"'))["loaderData"]["search"]
        res = sr.get("searchResults") or []
        for r in res:
            loc = "; ".join(l.get("name", "") for l in r.get("locations") or []) or "India"
            url = f"{base}/details/{r['positionId']}/{r.get('transformedPostingTitle', '')}"

            def desc(u=url, summary=r.get("jobSummary", "")):
                # detail page embeds the posting in the same hydration JSON (loaderData.jobDetails.jobsData)
                dm = re.search(r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\("(.*?)"\);', get_html(u), re.S)
                jd = json.loads(json.loads('"' + dm.group(1) + '"'))["loaderData"]["jobDetails"]["jobsData"] if dm else {}
                return clean(" ".join(str(jd.get(k) or "") for k in (
                    "description", "responsibilities", "minimumQualifications", "preferredQualifications")) or summary)
            yield dict(id=str(r["positionId"]), title=r.get("postingTitle", ""), loc=loc, url=url, **lazy(desc))
        seen += len(res)
        if not res or seen >= sr.get("totalRecords", 0):
            break
        page += 1


def fetch_atlassian():
    for j in get_json("https://www.atlassian.com/endpoint/careers/listings"):
        yield dict(id=str(j["id"]), title=j["title"], loc="; ".join(j.get("locations") or []),
                   url=f"https://www.atlassian.com/company/careers/details/{j['id']}",
                   desc=clean(" ".join(j.get(k) or "" for k in ("overview", "responsibilities", "qualifications"))))


def fetch_jazzhr(host):
    # JazzHR boards ({sub}.applytojob.com/apply): server-rendered list; description in #job-description on the job page.
    t = get_html(f"https://{host}/apply")
    for m in re.finditer(r"<h3 class='list-group-item-heading'>\s*<a href=\"([^\"]+)\">(.*?)</a>\s*</h3>\s*"
                         r"<ul[^>]*>(.*?)</ul>", t, re.S):
        url, title, meta = m.groups()
        lm = re.search(r"fa-map-marker'></i>(.*?)</li>", meta, re.S)

        def desc(u=url):
            dm = re.search(r'id="job-description">(.*?)<div id="job-application-form', get_html(u), re.S)
            return clean(dm.group(1) if dm else "")
        yield dict(id=url.split("/apply/")[1].split("/")[0], title=clean(title),
                   loc=clean(lm.group(1)) if lm else "", url=url, **lazy(desc))


HN_ROLE = re.compile(r"engineer|developer|\bsde\b|swe\b|programmer|\bintern\b|graduate", re.I)
HN_REMOTE_OK = re.compile(r"remote[^.|\n]{0,60}(?:worldwide|anywhere|global|india|apac|asia)|"
                          r"(?:worldwide|anywhere|global|india|apac)[^.|\n]{0,30}remote", re.I)


def hn_roles(header):
    # "Acme | Backend Engineer, Frontend Engineer | Remote" -> role names; comma pieces without a role noun
    # ("Software Engineer, AI Platform") are glued back onto the previous role.
    roles = []
    for seg in header.split("|")[1:]:
        if len(seg) > 120 or re.search(r"remote|onsite|on-site|full.time|hybrid|visa|\$|€|£|₹", seg, re.I):
            continue
        for piece in re.split(r",|;|\s/\s|\band\b|&", seg):
            piece = piece.strip(" ()")
            if not piece or re.search(r"https?://|www\.", piece):
                continue
            if HN_ROLE.search(piece) or not roles:
                roles.append(piece)
            else:
                roles[-1] += ", " + piece
    return [r for r in roles if HN_ROLE.search(r)]


def fetch_himalayas():
    # Himalayas remote-jobs search API (no key): jobs whose location restrictions include India, Entry-level only.
    # A few keyword queries keep it to engineering; results are deduped by guid.
    seen = set()
    for q in ("software engineer", "backend", "developer", "engineer"):
        page = 1
        while page <= 10:
            d = get_json(f"https://himalayas.app/jobs/api/search?country=India&seniority=Entry-level"
                         f"&q={urllib.parse.quote(q)}&page={page}")
            jobs = d.get("jobs") or []
            for j in jobs:
                if j["guid"] in seen:
                    continue
                seen.add(j["guid"])
                locs = j.get("locationRestrictions") or ["worldwide"]
                pay = ""
                if j.get("minSalary"):
                    pay = f" Salary: {j['minSalary']}-{j.get('maxSalary') or ''} {j.get('currency') or ''} {j.get('salaryPeriod') or ''}."
                yield dict(id=j["guid"].split("/companies/")[-1].replace("/jobs/", ":")[:100],
                           title=f"{j['companyName']}: {j['title']}", loc="remote (" + ", ".join(locs[:6]) + ")",
                           url=j.get("applicationLink") or j["guid"], desc=clean(j.get("description")) + pay)
            # pages can come back short (19 of 20), so stop on an empty page or once totalCount is covered
            if not jobs or page * d.get("limit", 20) >= d.get("totalCount", 0):
                break
            page += 1


def fetch_remotive():
    # Remotive public API (no key), software-dev category; candidate_required_location says who may apply.
    for j in get_json("https://remotive.com/api/remote-jobs?category=software-dev")["jobs"]:
        yield dict(id=str(j["id"]), title=f"{j['company_name']}: {j['title']}",
                   loc="remote (" + (j.get("candidate_required_location") or "") + ")", url=j["url"],
                   desc=clean(j.get("description")) + (f" Salary: {j['salary']}." if j.get("salary") else ""))


def fetch_hn():
    # Latest "Ask HN: Who is hiring?" thread via the Algolia HN API; each top-level comment is one company's post.
    # Roles come from the header line ("Company | Roles | Location | REMOTE"); each role that passes the title
    # exclusions becomes a job. Kept only if India-onsite or remote open to India/worldwide/APAC.
    cfg = parse_prefilter()
    hits = get_json("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=10")["hits"]
    story = next(h for h in hits if h["title"].startswith("Ask HN: Who is hiring?"))
    for c in get_json(f"https://hn.algolia.com/api/v1/items/{story['objectID']}").get("children", []):
        raw = c.get("text") or ""
        if not raw:
            continue
        header = clean(re.split(r"<p>", raw, maxsplit=1)[0])
        body = clean(raw)
        if m := INDIA.search(header) or HN_REMOTE_OK.search(body):
            loc = f"HN post: {m.group(0)}"
        else:
            continue
        company = header.split("|")[0].strip()[:60]
        seen = set()
        for role in hn_roles(header) or (["Software Engineer (see post)"] if HN_ROLE.search(body[:400]) else []):
            if cfg["title_exclude"].search(role) or role.lower() in seen:
                continue
            seen.add(role.lower())
            yield dict(id=f"{c['id']}-{re.sub(r'[^a-z0-9]+', '-', role.lower()).strip('-')[:40]}",
                       title=f"{company}: {role}"[:140], loc=loc,
                       url=f"https://news.ycombinator.com/item?id={c['id']}", desc=body)


def clean(s):
    s = re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(s or "")))
    s = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", s)  # zero-width chars break "2+\u200b years"
    return re.sub(r"\s+", " ", s).strip()


def fetch_board(board):
    name, ats, token, _ = board
    if ats == "greenhouse":
        d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
        for j in d.get("jobs", []):
            loc = (j.get("location") or {}).get("name", "")
            parts = [loc] + [o["name"] for o in j.get("offices", [])]
            seen = {}
            for p in parts:
                if p:
                    seen.setdefault(p.lower(), p)
            yield dict(id=str(j["id"]), title=j["title"], loc="; ".join(seen.values()),
                       url=j["absolute_url"], desc=clean(j.get("content")))
    elif ats == "lever":
        for j in get_json(f"https://api.lever.co/v0/postings/{token}?mode=json"):
            cat = j.get("categories") or {}
            locs = cat.get("allLocations") or [cat.get("location", "")]
            desc = j.get("descriptionPlain", "") + " " + " ".join(
                l.get("text", "") + " " + clean(l.get("content")) for l in j.get("lists", []))
            yield dict(id=j["id"], title=j["text"], loc="; ".join(locs) + f" ({j.get('workplaceType', '')})",
                       url=j["hostedUrl"], desc=clean(desc))
    elif ats == "ashby":
        d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
        for j in d.get("jobs", []):
            if not j.get("isListed", True):
                continue
            locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations", [])]
            loc = "; ".join(l for l in locs if l) + (" (remote)" if j.get("isRemote") else "")
            yield dict(id=j["id"], title=j["title"], loc=loc, url=j["jobUrl"],
                       desc=clean(j.get("descriptionPlain") or j.get("descriptionHtml")))
    elif ats == "workday":
        yield from fetch_workday(token)
    elif ats == "zoho":
        yield from fetch_zoho(token)
    elif ats == "recruitee":
        yield from fetch_recruitee(token)
    elif ats == "gem":
        yield from fetch_gem(token)
    elif ats in ("linkedin", "linkedin-search"):
        yield from fetch_linkedin(linkedin_query(board), search=ats == "linkedin-search")
    elif ats == "google":
        yield from fetch_google()
    elif ats == "keka":
        yield from fetch_keka(token)
    elif ats == "trakstar":
        yield from fetch_trakstar(token)
    elif ats == "oracle":
        yield from fetch_oracle(token)
    elif ats == "smartrecruiters":
        yield from fetch_smartrecruiters(token)
    elif ats == "workable":
        yield from fetch_workable(token)
    elif ats == "amazon":
        yield from fetch_amazon()
    elif ats == "atlassian":
        yield from fetch_atlassian()
    elif ats == "radancy":
        yield from fetch_radancy(token)
    elif ats == "jibe":
        yield from fetch_jibe(token)
    elif ats == "apple":
        yield from fetch_apple()

    elif ats == "eightfold":
        yield from fetch_eightfold(token)
    elif ats == "darwinbox":
        yield from fetch_darwinbox(token)
    elif ats == "mynexthire":
        yield from fetch_mynexthire(token)
    elif ats == "ibm":
        yield from fetch_ibm()
    elif ats == "jazzhr":
        yield from fetch_jazzhr(token)
    elif ats == "hn":
        yield from fetch_hn()
    elif ats == "himalayas":
        yield from fetch_himalayas()
    elif ats == "remotive":
        yield from fetch_remotive()


def cmd_fetch(only=None, linkedin=None):
    # only: board names to refetch (others keep their jobs and board status), e.g. after rate-limit errors.
    # linkedin: None = all boards, False = skip LinkedIn boards, True = only LinkedIn boards.
    # LinkedIn boards run one at a time in their own worker (their requests are serialised anyway), while the
    # other boards use 8 workers alongside, so slow LinkedIn paging no longer holds up the rest. Each board is
    # applied, saved and printed as soon as it finishes (new jobs included), so an interrupted run keeps its work.
    st = load()
    cfg = parse_prefilter()
    boards = parse_companies()
    CACHE.mkdir(exist_ok=True)
    known = set(st["jobs"])
    # LinkedIn job IDs already tracked from any LinkedIn board, so keyword searches don't re-add company-board jobs
    linkedin_ids = {k.rsplit(":", 1)[1] for k in known if k.startswith("linkedin")}
    # ...and jobs Claude added from LinkedIn job searches in Chrome (manual records whose url is a LinkedIn job)
    linkedin_ids |= {m.group(1) for r in st["jobs"].values()
                     if (m := re.search(r"linkedin\.com/jobs/view/(\d+)", r.get("url", "")))}
    is_li = lambda b: b[1] in ("linkedin", "linkedin-search")

    def run(b):
        t0 = time.time()
        try:
            jobs = list(fetch_board(b))
        except Exception as e:  # network/HTTP errors: board reported, its jobs left untouched
            return b, None, f"{type(e).__name__}: {e}", False, time.time() - t0
        # new jobs: title/location prefilter first, then (lazily fetched) description for the years check
        key = f"{b[1]}:{b[2]}"
        for j in jobs:
            fn = j.pop("desc_fn", None)
            j["keep"] = False
            if f"{key}:{j['id']}" in known or not passes_basic(cfg, j["title"], j["loc"]):
                continue
            if is_li(b) and j["id"] in linkedin_ids:  # already tracked under another board or added from Chrome
                continue
            if b[1] == "linkedin-search" and (j["id"] in linkedin_ids or (
                    "search_company_exclude" in cfg and cfg["search_company_exclude"].search(j["title"].split(":")[0]))):
                continue
            if fn:
                try:
                    j["desc"] = fn()
                except Exception:
                    j["desc"] = ""
            j["keep"] = passes_years(cfg, j.get("desc", ""))
        truncated = is_li(b) and linkedin_query(b) in LINKEDIN_TRUNCATED
        return b, jobs, None, truncated, time.time() - t0

    api_boards = [b for b in boards if b[1] != "manual" and (not only or b[0].lower() in only)
                  and (linkedin is None or is_li(b) == linkedin)]
    names = {b[0] for b in boards}
    # keep previous statuses until each board reports again (a full run overwrites every API board)
    board_status = {n: v for n, v in st.get("boards", {}).items() if n in names}
    new, expired, archived = [], [], []
    n_li = sum(map(is_li, api_boards))
    print(f"Fetching {len(api_boards)} boards ({n_li} LinkedIn, one at a time; the rest 8 at a time)", flush=True)

    def apply(result):
        (name, ats, token, url), jobs, err, truncated, secs = result
        key = f"{ats}:{token}"
        if err:
            board_status[name] = {"url": url, "status": "error", "detail": err}
            return f"ERROR {err[:120]}", []
        board_status[name] = {"url": url, "status": "ok" if jobs else "empty",
                              "detail": f"{len(jobs)} postings" + (f" (first {LINKEDIN_CAP} + past week)" if truncated else "")}
        live = {f"{key}:{j['id']}": j for j in jobs}
        n_exp = 0
        # expire jobs from this board that are no longer listed
        for jid, rec in list(st["jobs"].items()):
            if rec.get("board") != key or jid in live:
                continue
            if ats == "linkedin-search" or truncated:
                # a search (or a board cut off at LINKEDIN_CAP) doesn't list every open posting: drop old skipped
                # records quietly, and expire the others only when LinkedIn says the posting is closed
                if rec["status"] == "skip":
                    if (date.today() - date.fromisoformat(rec.get("last_seen", TODAY))).days > 21:
                        del st["jobs"][jid]
                        (CACHE / f"{safe(jid)}.txt").unlink(missing_ok=True)
                    continue
                if rec["status"] in ("archived", "rejected"):
                    continue
                try:
                    if not linkedin_closed(jid.rsplit(":", 1)[1]):
                        continue
                except Exception:
                    continue
            if rec["status"] in TRACKED:
                rec["status"], rec["expired_on"] = "archived", TODAY
                archived.append(jid)
            elif rec["status"] != "archived" and rec["status"] != "rejected":
                expired.append(f"{rec['company']} | {rec['title']}")
                n_exp += 1
                del st["jobs"][jid]
                (CACHE / f"{safe(jid)}.txt").unlink(missing_ok=True)
        # update existing, add new prefiltered jobs
        added = []
        for jid, j in live.items():
            if jid in st["jobs"]:
                st["jobs"][jid].update(title=j["title"], loc=j["loc"], url=j["url"], last_seen=TODAY)
            elif j["keep"]:
                st["jobs"][jid] = dict(board=key, company=name, title=j["title"], loc=j["loc"], url=j["url"],
                                       status="new", tier="", exp="", why="",
                                       first_seen=TODAY, last_seen=TODAY)
                (CACHE / f"{safe(jid)}.txt").write_text(j["desc"], encoding="utf-8")
                new.append(jid)
                added.append(jid)
        summary = f"{len(jobs)} postings, {len(added)} new" + (f", {n_exp} expired" if n_exp else "")
        return f"{summary} ({secs:.0f}s)", added

    li_ex, ex = ThreadPoolExecutor(1), ThreadPoolExecutor(8)
    futures = [(li_ex if is_li(b) else ex).submit(run, b) for b in api_boards]
    done = 0
    try:
        for fut in as_completed(futures):
            result = fut.result()
            line, added = apply(result)
            done += 1
            print(f"[{done:>3}/{len(api_boards)}] {result[0][0]}: {line}", flush=True)
            for jid in added:
                j = st["jobs"][jid]
                print(f"      NEW  {j['company']} | {j['title']} | {j['loc'][:60]} | {j['url']}", flush=True)
            st["boards"] = board_status
            save(st)
    finally:
        for e in (li_ex, ex):
            e.shutdown(wait=False, cancel_futures=True)

    if only is None and linkedin is not False:
        check_orphan_linkedin(st, boards, expired, archived)

    for name, ats, _, url in boards:
        if ats == "manual":
            board_status[name] = {"url": url, "status": "manual", "detail": "read by Claude"}

    st["boards"] = board_status
    if (only or linkedin is not None) and st.get("last_run") == TODAY:
        # a same-day partial refetch adds to the day's changes instead of hiding the full run's new jobs
        prev = st.get("last_changes", {})
        new, expired, archived = (prev.get("new", []) + new, prev.get("expired", []) + expired,
                                  prev.get("archived", []) + archived)
    st["last_run"] = TODAY
    st["last_changes"] = {"new": new, "expired": expired, "archived": archived}
    save(st)
    render(st)

    print(f"Boards: {sum(v['status'] == 'ok' for v in board_status.values())} ok, "
          f"{sum(v['status'] == 'empty' for v in board_status.values())} empty, "
          f"{sum(v['status'] == 'error' for v in board_status.values())} error, "
          f"{sum(v['status'] == 'manual' for v in board_status.values())} manual")
    for n, v in board_status.items():
        if v["status"] in ("error", "manual"):
            print(f"  [{v['status']}] {n}: {v['url']} {v['detail'] if v['status'] == 'error' else ''}")
    print(f"New (need review): {len(new)}")
    print(f"Expired & removed: {len(expired)}")
    for e in expired[:15]:
        print(f"  - {e}")
    if len(expired) > 15:
        print(f"  ... and {len(expired) - 15} more")
    print(f"Archived (applied but closed): {len(archived)}")


def check_orphan_linkedin(st, boards, expired, archived):
    # LinkedIn jobs no board lists any more: the keyword-search boards moved to Claude's Chrome job searches on
    # 2026-11-23, and jobs found there are added as manual records with the LinkedIn url. Nothing refetches them, so
    # ask LinkedIn whether each open one is closed (one request per job, in the LinkedIn queue's pace).
    keys = {f"{b[1]}:{b[2]}" for b in boards}
    checked = closed = 0
    for jid, rec in list(st["jobs"].items()):
        m = re.search(r"linkedin\.com/jobs/view/(\d+)", rec.get("url", ""))
        if not m or rec.get("board") in keys:
            continue
        if rec["status"] == "skip":
            if (date.today() - date.fromisoformat(rec.get("last_seen", TODAY))).days > 21:
                del st["jobs"][jid]
                (CACHE / f"{safe(jid)}.txt").unlink(missing_ok=True)
            continue
        if rec["status"] in ("archived", "rejected") or LINKEDIN_DOWN.is_set():
            continue
        try:
            checked += 1
            if not linkedin_closed(m.group(1)):
                rec["last_seen"] = TODAY
                continue
        except Exception:
            continue
        closed += 1
        if rec["status"] in TRACKED:
            rec["status"], rec["expired_on"] = "archived", TODAY
            archived.append(jid)
        else:
            expired.append(f"{rec['company']} | {rec['title']}")
            del st["jobs"][jid]
            (CACHE / f"{safe(jid)}.txt").unlink(missing_ok=True)
    save(st)
    print(f"LinkedIn jobs outside any board: {checked} checked, {closed} closed", flush=True)


def safe(jid):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", jid)


# ---------- review / edit ----------

KW = ["Java", "Spring", "Kafka", "Go", "Golang", "Python", "Kubernetes", "PostgreSQL", "TypeScript", "Node",
      "Rust", "Ruby", "Rails", "C\\+\\+", "AWS", "GCP", "Redis", "gRPC", "microservices", "LLM", "MCP", "agent"]


def summarize(desc):
    yrs = re.findall(r"[^.]{0,60}\b\d+\s*(?:\+|-\s*\d+|–\s*\d+)?\s*\+?\s*years?[^.]{0,60}", desc, re.I)[:3]
    flags = re.findall(r"[^.]{0,60}(?:graduate|junior|early.career|new grad|work authori[sz]ation|"
                       r"must be (?:located|based)|eligible to work)[^.]{0,60}", desc, re.I)[:3]
    tech = [k.replace("\\", "") for k in KW if re.search(r"\b" + k + r"\b", desc)]
    return yrs, flags, tech


def cmd_review(show_all=False):
    st = load()
    rows = [(k, v) for k, v in st["jobs"].items() if v["status"] == "new"]
    print(f"{len(rows)} jobs awaiting review\n")
    for jid, j in sorted(rows, key=lambda x: (x[1]["company"], x[1]["title"])):
        p = CACHE / f"{safe(jid)}.txt"
        desc = p.read_text(encoding="utf-8") if p.exists() else ""
        yrs, flags, tech = summarize(desc)
        print(f"== {jid}\n   {j['company']} | {j['title']} | {j['loc'][:80]}\n   {j['url']}")
        print(f"   tech: {', '.join(tech)}")
        for s in yrs + flags:
            print(f"   - {s.strip()[:160]}")
        if show_all:
            print("   " + desc[:3000])
        print()


def parse_kv(args):
    out = {}
    for a in args:
        k, v = a.split("=", 1)
        out[k] = v
    return out


def cmd_set(jid, args):
    st = load()
    matches = [k for k in st["jobs"] if k == jid or k.endswith(":" + jid)]
    if len(matches) != 1:
        sys.exit(f"ID {jid!r} matched {len(matches)} jobs")
    kv = parse_kv(args)
    if "status" in kv and kv["status"] not in STATUSES:
        sys.exit(f"status must be one of {STATUSES}")
    st["jobs"][matches[0]].update(kv)
    save(st)
    render(st)
    print(f"updated {matches[0]}: {kv}")


def cmd_add(args):
    st = load()
    kv = parse_kv(args)
    for req in ("company", "title", "loc", "url"):
        if req not in kv:
            sys.exit(f"missing {req}=")
    jid = "manual:" + safe(kv["url"])[-60:]
    rec = dict(board="manual", status="active", tier="", exp="", why="", first_seen=TODAY, last_seen=TODAY)
    rec.update(kv)
    st["jobs"][jid] = rec
    save(st)
    render(st)
    print(f"added {jid}")


def cmd_list(status=None):
    st = load()
    for jid, j in sorted(st["jobs"].items(), key=lambda x: (x[1]["status"], x[1]["company"])):
        if status and j["status"] != status:
            continue
        print(f"{j['status']:12} {j.get('tier', ''):8} {j['company'][:18]:18} {j['title'][:60]:60} {jid}")


# ---------- render ----------

SALARY_NOTE = ("Est. salary = rough total-comp range in lakh/year for ~2–3 yrs experience in India, estimated from "
               "general market knowledge and the CTC figures in companies.md (older rows), or looked up on AmbitionBox / "
               "Glassdoor / Levels.fyi (rows that name a source). Not from the postings; verify before negotiating.")


def company_size(j):
    """'big' (big tech / large company / MNC) or 'startup' (startup or mid-size). Override per job with size=big|startup."""
    if j.get("size") in ("big", "startup"):
        return j["size"]
    ref = (j.get("referral") or "").lower()
    if "startup" in ref:
        return "startup"
    if ref.startswith(("high", "very high")) or re.search(r"\b(large|big|mnc|bank)\b", ref):
        return "big"
    return "startup"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Job Hunt Dashboard — Naman Damani</title>
<style>
  :root {
    --bg: #0b0f19;
    --bg-elev: #111827;
    --bg-card: #141c2e;
    --bg-card-hover: #19233a;
    --bg-soft: #1e293b;
    --border: rgba(148, 163, 184, 0.16);
    --border-strong: rgba(148, 163, 184, 0.30);
    --text: #f1f5f9;
    --text-muted: #94a3b8;
    --text-dim: #64748b;
    --accent: #6366f1;
    --accent-hover: #4f46e5;
    --accent-soft: rgba(99, 102, 241, 0.15);
    --strong-bg: rgba(16, 185, 129, 0.14);
    --strong-fg: #34d399;
    --strong-bd: rgba(16, 185, 129, 0.35);
    --good-bg: rgba(56, 189, 248, 0.14);
    --good-fg: #38bdf8;
    --good-bd: rgba(56, 189, 248, 0.35);
    --stretch-bg: rgba(245, 158, 11, 0.14);
    --stretch-fg: #fbbf24;
    --stretch-bd: rgba(245, 158, 11, 0.35);
    --danger-bg: rgba(244, 63, 94, 0.14);
    --danger-fg: #fb7185;
    --danger-bd: rgba(244, 63, 94, 0.35);
    --purple-bg: rgba(168, 85, 247, 0.16);
    --purple-fg: #c084fc;
    --shadow: 0 10px 30px -12px rgba(0, 0, 0, 0.55);
    --radius: 14px;
  }
  [data-theme="light"] {
    --bg: #f8fafc;
    --bg-elev: #ffffff;
    --bg-card: #ffffff;
    --bg-card-hover: #f8fafc;
    --bg-soft: #f1f5f9;
    --border: rgba(15, 23, 42, 0.10);
    --border-strong: rgba(15, 23, 42, 0.22);
    --text: #0f172a;
    --text-muted: #475569;
    --text-dim: #64748b;
    --accent: #4f46e5;
    --accent-hover: #4338ca;
    --accent-soft: rgba(79, 70, 229, 0.10);
    --strong-bg: rgba(5, 150, 105, 0.10);
    --strong-fg: #047857;
    --strong-bd: rgba(5, 150, 105, 0.30);
    --good-bg: rgba(2, 132, 199, 0.10);
    --good-fg: #0369a1;
    --good-bd: rgba(2, 132, 199, 0.30);
    --stretch-bg: rgba(217, 119, 6, 0.11);
    --stretch-fg: #b45309;
    --stretch-bd: rgba(217, 119, 6, 0.30);
    --danger-bg: rgba(225, 29, 72, 0.10);
    --danger-fg: #be123c;
    --danger-bd: rgba(225, 29, 72, 0.30);
    --purple-bg: rgba(147, 51, 234, 0.10);
    --purple-fg: #7e22ce;
    --shadow: 0 8px 24px -10px rgba(15, 23, 42, 0.12);
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
    line-height: 1.5;
  }
  .wrap { max-width: 1400px; margin: 0 auto; padding: 24px 20px 64px; }

  /* Header */
  .hero {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 16px; margin-bottom: 22px;
    padding: 22px 26px; border-radius: 18px;
    background: radial-gradient(1200px 300px at 0% 0%, rgba(99, 102, 241, 0.22), transparent 60%),
                radial-gradient(900px 260px at 100% 0%, rgba(16, 185, 129, 0.14), transparent 55%),
                var(--bg-elev);
    border: 1px solid var(--border);
    box-shadow: var(--shadow);
  }
  .hero h1 { margin: 0; font-size: 1.55rem; font-weight: 750; letter-spacing: -0.02em; }
  .hero-sub { margin: 4px 0 0; color: var(--text-muted); font-size: 0.9rem; }
  .hero-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .icon-btn {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 9px 14px; border-radius: 10px; cursor: pointer;
    border: 1px solid var(--border-strong); background: var(--bg-soft);
    color: var(--text); font-size: 0.85rem; font-weight: 600;
    transition: all .15s ease;
  }
  .icon-btn:hover { border-color: var(--accent); background: var(--accent-soft); }

  /* KPI Strip */
  .kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr));
    gap: 12px; margin-bottom: 20px;
  }
  .kpi {
    background: var(--bg-elev); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 14px 16px; cursor: pointer;
    transition: transform .15s ease, border-color .15s ease;
  }
  .kpi:hover { transform: translateY(-2px); border-color: var(--border-strong); }
  .kpi-label { font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-muted); font-weight: 650; }
  .kpi-val { font-size: 1.6rem; font-weight: 800; margin-top: 4px; letter-spacing: -0.02em; }
  .kpi-sub { font-size: 0.78rem; color: var(--text-dim); margin-top: 2px; }
  .kpi.kpi-strong .kpi-val { color: var(--strong-fg); }
  .kpi.kpi-new .kpi-val { color: var(--purple-fg); }
  .kpi.kpi-good .kpi-val { color: var(--good-fg); }

  /* Tabs */
  .tabs {
    display: flex; gap: 8px; flex-wrap: wrap;
    margin-bottom: 16px; padding-bottom: 12px;
    border-bottom: 1px solid var(--border);
  }
  .tab {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 9px 15px; border-radius: 10px; cursor: pointer;
    background: transparent; border: 1px solid transparent;
    color: var(--text-muted); font-weight: 600; font-size: 0.88rem;
    transition: all .15s ease;
  }
  .tab:hover { color: var(--text); background: var(--bg-soft); }
  .tab.active { background: var(--accent); color: #fff; box-shadow: 0 4px 14px -4px rgba(99, 102, 241, 0.7); }
  .tab .cnt {
    font-size: 0.75rem; font-weight: 700; padding: 2px 7px; border-radius: 999px;
    background: rgba(148, 163, 184, 0.18);
  }
  .tab.active .cnt { background: rgba(255, 255, 255, 0.24); color: #fff; }

  /* Filter toolbar */
  .toolbar {
    display: flex; flex-direction: column; gap: 12px;
    background: var(--bg-elev); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 14px 16px; margin-bottom: 18px;
  }
  .toolbar-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .search-box {
    flex: 1 1 280px; position: relative;
  }
  .search-box input {
    width: 100%; padding: 10px 14px 10px 38px; border-radius: 10px;
    border: 1px solid var(--border-strong); background: var(--bg);
    color: var(--text); font-size: 0.9rem; outline: none;
  }
  .search-box input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
  .search-box .s-ico {
    position: absolute; left: 12px; top: 50%; transform: translateY(-50%);
    color: var(--text-dim); pointer-events: none; font-size: 0.95rem;
  }
  select.ctrl {
    padding: 9px 12px; border-radius: 10px; border: 1px solid var(--border-strong);
    background: var(--bg); color: var(--text); font-size: 0.85rem; font-weight: 500;
    cursor: pointer; outline: none;
  }
  select.ctrl:focus { border-color: var(--accent); }
  .pills { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .pill {
    padding: 6px 12px; border-radius: 999px; font-size: 0.8rem; font-weight: 600;
    border: 1px solid var(--border-strong); background: transparent; color: var(--text-muted);
    cursor: pointer; transition: all .14s ease;
  }
  .pill:hover { color: var(--text); border-color: var(--accent); }
  .pill.active { background: var(--accent-soft); color: var(--text); border-color: var(--accent); }
  .pill.tier-Strong.active { background: var(--strong-bg); color: var(--strong-fg); border-color: var(--strong-bd); }
  .pill.tier-Good.active { background: var(--good-bg); color: var(--good-fg); border-color: var(--good-bd); }
  .pill.tier-Stretch.active { background: var(--stretch-bg); color: var(--stretch-fg); border-color: var(--stretch-bd); }

  .meta-bar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 14px; font-size: 0.85rem; color: var(--text-muted);
  }
  .salary-note {
    font-size: 0.78rem; color: var(--text-dim); margin: 0 0 16px;
    padding: 10px 14px; border-radius: 10px; background: var(--bg-soft); border: 1px solid var(--border);
  }

  /* Cards Grid */
  .grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(410px, 1fr));
    gap: 16px;
  }
  @media (max-width: 520px) { .grid { grid-template-columns: 1fr; } }

  .card {
    display: flex; flex-direction: column; gap: 12px;
    background: var(--bg-card); border: 1px solid var(--border);
    border-radius: 16px; padding: 18px 20px;
    box-shadow: var(--shadow);
    transition: transform .16s ease, border-color .16s ease, background .16s ease;
    position: relative;
  }
  .card:hover { transform: translateY(-2px); border-color: var(--border-strong); background: var(--bg-card-hover); }
  .card.is-new { border-left: 3.5px solid var(--purple-fg); }
  .card.local-applied { opacity: 0.68; }

  .card-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
  .company-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .company { font-size: 0.86rem; font-weight: 750; color: var(--text-muted); letter-spacing: 0.01em; }
  .role { margin: 4px 0 0; font-size: 1.08rem; font-weight: 750; color: var(--text); line-height: 1.3; }

  .badges { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; flex-shrink: 0; }
  .badge {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 3px 9px; border-radius: 999px; font-size: 0.72rem; font-weight: 700;
    border: 1px solid transparent; white-space: nowrap;
  }
  .b-Strong { background: var(--strong-bg); color: var(--strong-fg); border-color: var(--strong-bd); }
  .b-Good { background: var(--good-bg); color: var(--good-fg); border-color: var(--good-bd); }
  .b-Stretch { background: var(--stretch-bg); color: var(--stretch-fg); border-color: var(--stretch-bd); }
  .b-new { background: var(--purple-bg); color: var(--purple-fg); border-color: rgba(192,132,252,0.4); }
  .b-size { background: var(--bg-soft); color: var(--text-muted); border-color: var(--border); }
  .b-pune { background: rgba(16, 185, 129, 0.14); color: var(--strong-fg); border-color: var(--strong-bd); }
  .b-remote { background: rgba(99, 102, 241, 0.16); color: #a5b4fc; border-color: rgba(99, 102, 241, 0.35); }
  [data-theme="light"] .b-remote { color: #4338ca; }
  .b-status { background: var(--good-bg); color: var(--good-fg); border-color: var(--good-bd); text-transform: capitalize; }
  .b-status.s-rejected, .b-status.s-error { background: var(--danger-bg); color: var(--danger-fg); border-color: var(--danger-bd); }
  .b-status.s-archived, .b-status.s-empty { background: var(--bg-soft); color: var(--text-muted); border-color: var(--border); }
  .b-status.s-manual { background: var(--stretch-bg); color: var(--stretch-fg); border-color: var(--stretch-bd); }

  .facts {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px 12px;
    padding: 11px 13px; border-radius: 12px;
    background: var(--bg-soft); border: 1px solid var(--border);
    font-size: 0.82rem;
  }
  .fact { min-width: 0; }
  .fact-k { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-dim); font-weight: 700; }
  .fact-v { color: var(--text); font-weight: 550; margin-top: 1px; word-break: break-word; }
  .fact.full { grid-column: 1 / -1; }

  .why {
    font-size: 0.87rem; color: var(--text); line-height: 1.5;
    padding: 10px 12px; border-radius: 10px;
    background: rgba(99, 102, 241, 0.06); border: 1px solid var(--border);
  }
  .why-label { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-dim); font-weight: 750; margin-bottom: 3px; }
  .notes-box { font-size: 0.82rem; color: var(--text-muted); padding: 8px 11px; border-radius: 9px; background: var(--bg-soft); border-left: 3px solid var(--accent); }

  .card-foot {
    margin-top: auto; padding-top: 8px; border-top: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  }
  .dates { font-size: 0.76rem; color: var(--text-dim); }
  .actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .btn-apply {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 9px 16px; border-radius: 10px; text-decoration: none;
    background: linear-gradient(135deg, #6366f1, #4f46e5);
    color: #fff; font-weight: 700; font-size: 0.85rem;
    box-shadow: 0 6px 18px -6px rgba(99, 102, 241, 0.75);
    transition: transform .14s ease, filter .14s ease;
  }
  .btn-apply:hover { transform: translateY(-1px); filter: brightness(1.08); }
  .btn-sec {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 8px 11px; border-radius: 10px; cursor: pointer;
    border: 1px solid var(--border-strong); background: var(--bg-soft);
    color: var(--text-muted); font-size: 0.78rem; font-weight: 600;
    transition: all .14s ease;
  }
  .btn-sec:hover { color: var(--text); border-color: var(--accent); }
  .btn-sec.marked { background: var(--strong-bg); color: var(--strong-fg); border-color: var(--strong-bd); }

  /* Table view */
  .tbl-wrap {
    overflow-x: auto; border-radius: 14px; border: 1px solid var(--border);
    background: var(--bg-elev); box-shadow: var(--shadow);
  }
  table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
  th, td { padding: 12px 14px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { background: var(--bg-soft); font-size: 0.73rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); font-weight: 700; position: sticky; top: 0; }
  tr:hover td { background: var(--bg-card-hover); }
  td.col-why { max-width: 340px; }
  td.col-ref { max-width: 220px; }

  .empty {
    text-align: center; padding: 54px 20px; color: var(--text-muted);
    background: var(--bg-elev); border: 1px dashed var(--border-strong); border-radius: 16px;
  }
  .toast {
    position: fixed; bottom: 22px; right: 22px; z-index: 99;
    padding: 11px 16px; border-radius: 10px; background: #0f172a; color: #f8fafc;
    border: 1px solid var(--accent); box-shadow: 0 12px 28px rgba(0,0,0,0.45);
    font-size: 0.85rem; font-weight: 600; opacity: 0; pointer-events: none;
    transform: translateY(10px); transition: all .2s ease;
  }
  .toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <h1>Job Hunt Dashboard</h1>
      <p class="hero-sub" id="heroSub"></p>
    </div>
    <div class="hero-actions">
      <button class="icon-btn" id="viewBtn" title="Switch between Cards and Table view">Table View</button>
      <button class="icon-btn" id="themeBtn" title="Toggle Dark / Light theme">Light Mode</button>
    </div>
  </header>

  <section class="kpis" id="kpis"></section>
  <nav class="tabs" id="tabs"></nav>

  <section class="toolbar" id="toolbar">
    <div class="toolbar-row">
      <div class="search-box">
        <span class="s-ico">&#128269;</span>
        <input type="text" id="q" placeholder="Search company, role, location, Java, Kubernetes, Salesforce, Pune..." />
      </div>
      <select class="ctrl" id="sortSel">
        <option value="newest">Sort: Newest first</option>
        <option value="tier_newest">Sort: Tier &rarr; Newest</option>
        <option value="tier_alpha">Sort: Tier &rarr; Company A–Z</option>
        <option value="salary_desc">Sort: Est. Salary (High &rarr; Low)</option>
        <option value="company">Sort: Company A–Z</option>
      </select>
      <select class="ctrl" id="refSel">
        <option value="all">Referral: Any</option>
        <option value="high">Referral: Very high / High</option>
        <option value="medium">Referral: Medium</option>
        <option value="low">Referral: Low (direct)</option>
      </select>
    </div>
    <div class="toolbar-row">
      <div class="pills" id="tierPills">
        <button class="pill active" data-tier="all">All Tiers</button>
        <button class="pill tier-Strong" data-tier="Strong">Strong</button>
        <button class="pill tier-Good" data-tier="Good">Good</button>
        <button class="pill tier-Stretch" data-tier="Stretch">Stretch</button>
      </div>
      <div class="pills" id="locPills" style="margin-left:auto;">
        <button class="pill active" data-loc="all">All Cities</button>
        <button class="pill" data-loc="pune">Pune (Local)</button>
        <button class="pill" data-loc="bengaluru">Bengaluru</button>
        <button class="pill" data-loc="hyderabad">Hyderabad</button>
        <button class="pill" data-loc="remote">Remote</button>
        <button class="pill" data-loc="other">Other</button>
      </div>
    </div>
  </section>

  <div class="salary-note" id="salaryNote"></div>
  <div class="meta-bar">
    <div id="resultInfo"></div>
    <button class="btn-sec" id="resetBtn" style="display:none;">Reset filters</button>
  </div>

  <main id="content"></main>
</div>
<div class="toast" id="toast"></div>

<script id="job-data" type="application/json">__DATA_JSON__</script>
<script>
(() => {
  const DATA = JSON.parse(document.getElementById('job-data').textContent);
  const TIER_RANK = { Strong: 0, Good: 1, Stretch: 2 };
  const STORAGE_APPLIED = 'naman_jobs_local_applied_v1';
  const STORAGE_THEME = 'naman_jobs_theme_v1';

  let localApplied = new Set(JSON.parse(localStorage.getItem(STORAGE_APPLIED) || '[]'));
  let state = {
    tab: 'all',
    q: '',
    tier: 'all',
    loc: 'all',
    ref: 'all',
    sort: 'newest',
    view: 'cards',
  };

  // Theme init
  const savedTheme = localStorage.getItem(STORAGE_THEME) || 'dark';
  document.documentElement.setAttribute('data-theme', savedTheme);
  document.getElementById('themeBtn').textContent = savedTheme === 'dark' ? 'Light Mode' : 'Dark Mode';

  const latestDate = DATA.latest_date;
  const activeJobs = DATA.jobs.filter(j => j.status === 'active');
  const latestJobs = activeJobs.filter(j => j.first_seen === latestDate);
  const bigJobs = activeJobs.filter(j => j.size === 'big');
  const startupJobs = activeJobs.filter(j => j.size === 'startup');
  const trackedJobs = DATA.jobs.filter(j => ['applied','interviewing','offer','rejected'].includes(j.status));
  const archivedJobs = DATA.jobs.filter(j => j.status === 'archived');
  const strongCount = activeJobs.filter(j => j.tier === 'Strong').length;
  const puneRemoteCount = activeJobs.filter(j => /pune|remote|anywhere|worldwide/i.test(j.loc || '')).length;

  document.getElementById('heroSub').textContent =
    `Last refreshed: ${DATA.last_run} · Latest additions: ${latestDate} (${latestJobs.length} roles) · ${DATA.pending_count} awaiting review`;
  document.getElementById('salaryNote').textContent = DATA.salary_note;

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  function showToast(msg) {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(t._tid);
    t._tid = setTimeout(() => t.classList.remove('show'), 2200);
  }

  function parseMaxSalary(sal) {
    if (!sal) return -1;
    const nums = (sal.match(/\d+(?:\.\d+)?/g) || []).map(Number).filter(n => n >= 5 && n <= 150);
    return nums.length ? Math.max(...nums) : -1;
  }

  function locMatches(loc, filter) {
    const l = (loc || '').toLowerCase();
    if (filter === 'all') return true;
    if (filter === 'pune') return l.includes('pune');
    if (filter === 'bengaluru') return l.includes('bengal') || l.includes('bangalore');
    if (filter === 'hyderabad') return l.includes('hyderabad');
    if (filter === 'remote') return /remote|anywhere|worldwide|global/.test(l);
    return !l.includes('pune') && !l.includes('bengal') && !l.includes('bangalore') && !l.includes('hyderabad') && !/remote|anywhere|worldwide|global/.test(l);
  }

  function refMatches(ref, filter) {
    if (filter === 'all') return true;
    const r = (ref || '').toLowerCase();
    if (filter === 'high') return r.startsWith('high') || r.startsWith('very high');
    if (filter === 'medium') return r.startsWith('medium');
    if (filter === 'low') return r.startsWith('low');
    return true;
  }

  function renderKPIs() {
    const items = [
      { label: 'Active Jobs', val: activeJobs.length, sub: `${bigJobs.length} big tech · ${startupJobs.length} startups`, cls: '', onClick: () => setTab('all') },
      { label: `New (${latestDate})`, val: latestJobs.length, sub: 'Latest run findings', cls: 'kpi-new', onClick: () => setTab('latest') },
      { label: 'Strong Matches', val: strongCount, sub: 'Top tier fit', cls: 'kpi-strong', onClick: () => { setTab('all'); setTier('Strong'); } },
      { label: 'Pune / Remote', val: puneRemoteCount, sub: 'Local or remote India', cls: 'kpi-good', onClick: () => { setTab('all'); setLoc('pune'); } },
      { label: 'Applied / Active Track', val: trackedJobs.length, sub: `${archivedJobs.length} archived`, cls: '', onClick: () => setTab('tracked') },
    ];
    const el = document.getElementById('kpis');
    el.innerHTML = '';
    items.forEach(it => {
      const d = document.createElement('div');
      d.className = 'kpi ' + it.cls;
      d.innerHTML = `<div class="kpi-label">${esc(it.label)}</div><div class="kpi-val">${it.val}</div><div class="kpi-sub">${esc(it.sub)}</div>`;
      d.onclick = it.onClick;
      el.appendChild(d);
    });
  }

  function renderTabs() {
    const defs = [
      ['all', 'All Active', activeJobs.length],
      ['latest', `New (${latestDate})`, latestJobs.length],
      ['big', 'Big Tech & MNCs', bigJobs.length],
      ['startup', 'Startups & Mid-size', startupJobs.length],
      ['tracked', 'Applied / Interviewing', trackedJobs.length],
      ['archived', 'Archive (Closed)', archivedJobs.length],
      ['boards', 'Boards Needing Attention', DATA.boards.length],
    ];
    const nav = document.getElementById('tabs');
    nav.innerHTML = '';
    defs.forEach(([id, label, cnt]) => {
      const b = document.createElement('button');
      b.className = 'tab' + (state.tab === id ? ' active' : '');
      b.innerHTML = `${esc(label)} <span class="cnt">${cnt}</span>`;
      b.onclick = () => setTab(id);
      nav.appendChild(b);
    });
  }

  function setTab(t) {
    state.tab = t;
    renderTabs();
    renderMain();
  }
  function setTier(t) {
    state.tier = t;
    document.querySelectorAll('#tierPills .pill').forEach(p => p.classList.toggle('active', p.dataset.tier === t));
    renderMain();
  }
  function setLoc(l) {
    state.loc = l;
    document.querySelectorAll('#locPills .pill').forEach(p => p.classList.toggle('active', p.dataset.loc === l));
    renderMain();
  }

  function getFilteredJobs() {
    let list = [];
    if (state.tab === 'all') list = activeJobs;
    else if (state.tab === 'latest') list = latestJobs;
    else if (state.tab === 'big') list = bigJobs;
    else if (state.tab === 'startup') list = startupJobs;
    else if (state.tab === 'tracked') list = trackedJobs;
    else if (state.tab === 'archived') list = archivedJobs;

    const q = state.q.trim().toLowerCase();
    list = list.filter(j => {
      if (state.tier !== 'all' && j.tier !== state.tier) return false;
      if (!locMatches(j.loc, state.loc)) return false;
      if (!refMatches(j.referral, state.ref)) return false;
      if (q) {
        const hay = [j.company, j.title, j.loc, j.exp, j.salary, j.referral, j.why, j.notes, j.board, j.status, j.first_seen].join(' ').toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sorted = [...list];
    const rank = j => (TIER_RANK[j.tier] ?? 9);
    if (state.sort === 'newest') {
      sorted.sort((a, b) => (b.first_seen || '').localeCompare(a.first_seen || '') || rank(a) - rank(b) || a.company.localeCompare(b.company));
    } else if (state.sort === 'tier_newest') {
      sorted.sort((a, b) => rank(a) - rank(b) || (b.first_seen || '').localeCompare(a.first_seen || '') || a.company.localeCompare(b.company));
    } else if (state.sort === 'tier_alpha') {
      sorted.sort((a, b) => rank(a) - rank(b) || a.company.localeCompare(b.company) || a.title.localeCompare(b.title));
    } else if (state.sort === 'salary_desc') {
      sorted.sort((a, b) => parseMaxSalary(b.salary) - parseMaxSalary(a.salary) || rank(a) - rank(b));
    } else if (state.sort === 'company') {
      sorted.sort((a, b) => a.company.localeCompare(b.company) || rank(a) - rank(b));
    }
    return sorted;
  }

  function renderBoards() {
    const q = state.q.trim().toLowerCase();
    const rows = DATA.boards.filter(b => !q || (b.company + ' ' + b.status + ' ' + b.detail + ' ' + b.url).toLowerCase().includes(q));
    document.getElementById('resultInfo').textContent = `Showing ${rows.length} of ${DATA.boards.length} boards needing attention`;
    if (!rows.length) {
      document.getElementById('content').innerHTML = `<div class="empty">No boards match your search.</div>`;
      return;
    }
    document.getElementById('content').innerHTML = `
      <div class="tbl-wrap">
        <table>
          <thead><tr><th>Company</th><th>Status</th><th>Detail</th><th>Career Page</th></tr></thead>
          <tbody>
            ${rows.map(b => `
              <tr>
                <td><strong>${esc(b.company)}</strong></td>
                <td><span class="badge b-status s-${esc(b.status)}">${esc(b.status)}</span></td>
                <td>${esc(b.detail)}</td>
                <td><a class="btn-apply" style="padding:6px 12px;font-size:0.78rem;" href="${esc(b.url)}" target="_blank" rel="noopener noreferrer">Open &nearr;</a></td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>`;
  }

  function renderCards(rows) {
    const isTrackedTab = state.tab === 'tracked' || state.tab === 'archived';
    const html = rows.map(j => {
      const isNew = j.first_seen === latestDate && j.status === 'active';
      const isPune = /pune/i.test(j.loc || '');
      const isRemote = /remote|anywhere|worldwide|global/i.test(j.loc || '');
      const marked = localApplied.has(j.id);
      return `
      <article class="card ${isNew ? 'is-new' : ''} ${marked && !isTrackedTab ? 'local-applied' : ''}">
        <div class="card-top">
          <div style="min-width:0;">
            <div class="company-row">
              <span class="company">${esc(j.company)}</span>
              <span class="badge b-size">${j.size === 'big' ? 'Big Tech / MNC' : 'Startup / Mid'}</span>
              ${isNew ? '<span class="badge b-new">NEW</span>' : ''}
              ${isPune ? '<span class="badge b-pune">Pune Local</span>' : ''}
              ${isRemote ? '<span class="badge b-remote">Remote</span>' : ''}
            </div>
            <h2 class="role">${esc(j.title)}</h2>
          </div>
          <div class="badges">
            ${j.tier ? `<span class="badge b-${esc(j.tier)}">${esc(j.tier)}</span>` : ''}
            ${j.status !== 'active' ? `<span class="badge b-status s-${esc(j.status)}">${esc(j.status)}</span>` : ''}
          </div>
        </div>

        <div class="facts">
          <div class="fact"><div class="fact-k">Location</div><div class="fact-v">${esc(j.loc || '—')}</div></div>
          <div class="fact"><div class="fact-k">Experience Asked</div><div class="fact-v">${esc(j.exp || 'Not stated')}</div></div>
          <div class="fact full"><div class="fact-k">Est. Salary (LPA)</div><div class="fact-v">${esc(j.salary || 'Unverified')}</div></div>
          <div class="fact full"><div class="fact-k">Referral Importance</div><div class="fact-v">${esc(j.referral || '—')}</div></div>
        </div>

        ${j.why ? `<div class="why"><div class="why-label">Why It Fits</div>${esc(j.why)}</div>` : ''}
        ${j.notes ? `<div class="notes-box"><strong>Notes:</strong> ${esc(j.notes)}</div>` : ''}

        <div class="card-foot">
          <div class="dates">
            Seen: ${esc(j.first_seen || '—')}${j.expired_on ? ` · Closed: ${esc(j.expired_on)}` : ''}${j.board ? ` · ${esc(j.board)}` : ''}
          </div>
          <div class="actions">
            ${!isTrackedTab ? `<button class="btn-sec ${marked ? 'marked' : ''}" data-mark="${esc(j.id)}" title="Mark locally & copy CLI command">${marked ? '&#10003; Applied' : 'Mark Applied'}</button>` : ''}
            <button class="btn-sec" data-copy="${esc(j.url)}" title="Copy application URL">Copy Link</button>
            <a class="btn-apply" href="${esc(j.url)}" target="_blank" rel="noopener noreferrer">Apply Now &nearr;</a>
          </div>
        </div>
      </article>`;
    }).join('');
    document.getElementById('content').innerHTML = `<div class="grid">${html}</div>`;
  }

  function renderTable(rows) {
    const html = `
      <div class="tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>Tier</th><th>Company &amp; Role</th><th>Location</th><th>Experience</th>
              <th>Est. Salary (LPA)</th><th>Referral</th><th>Why It Fits</th><th>Seen</th><th>Apply</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map(j => {
              const isNew = j.first_seen === latestDate && j.status === 'active';
              return `
              <tr>
                <td>
                  ${j.tier ? `<span class="badge b-${esc(j.tier)}">${esc(j.tier)}</span>` : '—'}
                  ${isNew ? '<div style="margin-top:4px;"><span class="badge b-new">NEW</span></div>' : ''}
                  ${j.status !== 'active' ? `<div style="margin-top:4px;"><span class="badge b-status s-${esc(j.status)}">${esc(j.status)}</span></div>` : ''}
                </td>
                <td>
                  <strong>${esc(j.company)}</strong><br />
                  <span>${esc(j.title)}</span>
                  ${j.notes ? `<div style="font-size:0.76rem;color:var(--text-muted);margin-top:4px;">Note: ${esc(j.notes)}</div>` : ''}
                </td>
                <td>${esc(j.loc || '—')}</td>
                <td>${esc(j.exp || '—')}</td>
                <td>${esc(j.salary || '—')}</td>
                <td class="col-ref">${esc(j.referral || '—')}</td>
                <td class="col-why">${esc(j.why || '—')}</td>
                <td style="white-space:nowrap;">${esc(j.first_seen || '—')}${j.expired_on ? `<br/><small>Closed ${esc(j.expired_on)}</small>` : ''}</td>
                <td style="white-space:nowrap;">
                  <a class="btn-apply" style="padding:7px 12px;font-size:0.8rem;" href="${esc(j.url)}" target="_blank" rel="noopener noreferrer">Apply &nearr;</a>
                </td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>`;
    document.getElementById('content').innerHTML = html;
  }

  function renderMain() {
    const isBoards = state.tab === 'boards';
    document.getElementById('tierPills').style.display = isBoards ? 'none' : 'flex';
    document.getElementById('locPills').style.display = isBoards ? 'none' : 'flex';
    document.getElementById('sortSel').style.display = isBoards ? 'none' : '';
    document.getElementById('refSel').style.display = isBoards ? 'none' : '';

    const hasFilters = state.q || state.tier !== 'all' || state.loc !== 'all' || state.ref !== 'all';
    document.getElementById('resetBtn').style.display = hasFilters ? '' : 'none';

    if (isBoards) { renderBoards(); return; }

    const rows = getFilteredJobs();
    document.getElementById('resultInfo').textContent = `Showing ${rows.length} role${rows.length === 1 ? '' : 's'}`;
    if (!rows.length) {
      document.getElementById('content').innerHTML = `<div class="empty">No matching jobs. Try clearing search or filters.</div>`;
      return;
    }
    if (state.view === 'table') renderTable(rows);
    else renderCards(rows);
  }

  // Events
  document.getElementById('q').addEventListener('input', e => { state.q = e.target.value; renderMain(); });
  document.getElementById('sortSel').addEventListener('change', e => { state.sort = e.target.value; renderMain(); });
  document.getElementById('refSel').addEventListener('change', e => { state.ref = e.target.value; renderMain(); });
  document.getElementById('tierPills').addEventListener('click', e => {
    const b = e.target.closest('.pill'); if (b) setTier(b.dataset.tier);
  });
  document.getElementById('locPills').addEventListener('click', e => {
    const b = e.target.closest('.pill'); if (b) setLoc(b.dataset.loc);
  });
  document.getElementById('resetBtn').addEventListener('click', () => {
    state.q = ''; document.getElementById('q').value = '';
    state.ref = 'all'; document.getElementById('refSel').value = 'all';
    setTier('all'); setLoc('all');
  });
  document.getElementById('viewBtn').addEventListener('click', e => {
    state.view = state.view === 'cards' ? 'table' : 'cards';
    e.target.textContent = state.view === 'cards' ? 'Table View' : 'Card View';
    renderMain();
  });
  document.getElementById('themeBtn').addEventListener('click', e => {
    const cur = document.documentElement.getAttribute('data-theme');
    const nxt = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', nxt);
    localStorage.setItem(STORAGE_THEME, nxt);
    e.target.textContent = nxt === 'dark' ? 'Light Mode' : 'Dark Mode';
  });
  document.getElementById('content').addEventListener('click', e => {
    const cp = e.target.closest('[data-copy]');
    if (cp) {
      navigator.clipboard?.writeText(cp.dataset.copy).then(() => showToast('Application link copied!'));
      return;
    }
    const mk = e.target.closest('[data-mark]');
    if (mk) {
      const id = mk.dataset.mark;
      if (localApplied.has(id)) {
        localApplied.delete(id);
        showToast('Unmarked locally');
      } else {
        localApplied.add(id);
        const shortId = id.split(':').pop();
        navigator.clipboard?.writeText(`python jobs.py set ${shortId} status=applied`).catch(() => {});
        showToast('Marked applied! CLI sync command copied.');
      }
      localStorage.setItem(STORAGE_APPLIED, JSON.stringify([...localApplied]));
      renderMain();
    }
  });

  renderKPIs();
  renderTabs();
  renderMain();
})();
</script>
</body>
</html>
"""


def render(st=None):
    st = st or load()
    jobs = st["jobs"]
    outdir = ROOT / "output"
    outdir.mkdir(exist_ok=True)

    # Remove old markdown outputs so output/jobs.html is the single rendered artifact
    for old_md in ("active_jobs_big_tech.md", "active_jobs_startups.md", "other.md"):
        p = outdir / old_md
        if p.exists():
            p.unlink()

    visible_statuses = set(ACTIVE) | set(TRACKED) | {"rejected", "archived"}
    job_rows = []
    for jid, j in jobs.items():
        if j.get("status") not in visible_statuses:
            continue
        job_rows.append({
            "id": jid,
            "status": j.get("status", ""),
            "size": company_size(j),
            "tier": j.get("tier", ""),
            "company": j.get("company", ""),
            "title": j.get("title", ""),
            "loc": j.get("loc", ""),
            "exp": j.get("exp", ""),
            "salary": j.get("salary", ""),
            "referral": j.get("referral", ""),
            "why": j.get("why", ""),
            "notes": j.get("notes", ""),
            "first_seen": j.get("first_seen", ""),
            "last_seen": j.get("last_seen", ""),
            "expired_on": j.get("expired_on", ""),
            "board": j.get("board", ""),
            "url": j.get("url", ""),
        })

    active_dates = [r["first_seen"] for r in job_rows if r["status"] == "active" and r["first_seen"]]
    latest_date = max(active_dates) if active_dates else (st.get("last_run") or TODAY)
    pending_count = sum(1 for j in jobs.values() if j.get("status") == "new")

    bad_boards = [
        {"company": n, "status": v["status"], "detail": v.get("detail", ""), "url": v.get("url", "")}
        for n, v in sorted(st.get("boards", {}).items())
        if v.get("status") in ("error", "empty", "manual")
    ]

    payload = {
        "last_run": st.get("last_run") or TODAY,
        "latest_date": latest_date,
        "pending_count": pending_count,
        "salary_note": SALARY_NOTE,
        "jobs": job_rows,
        "boards": bad_boards,
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html_out = HTML_TEMPLATE.replace("__DATA_JSON__", safe_json)
    (outdir / "jobs.html").write_text(html_out, encoding="utf-8")


# ---------- main ----------

def post_date(url):
    # Both IDs are snowflakes: X status IDs carry ms since 2010-11-04 (Twitter epoch) above bit 22;
    # LinkedIn activity/share/ugcPost IDs carry ms since 1970 above bit 22.
    if g := re.search(r"(?:x|twitter)\.com/\w+/status(?:es)?/(\d{15,})", url):
        ms = (int(g.group(1)) >> 22) + 1288834974657
    elif g := re.search(r"linkedin\.com/.*?(?:activity|share|ugcPost)[-:](\d{18,20})", url):
        ms = int(g.group(1)) >> 22
    else:
        return None
    return date.fromtimestamp(ms / 1000)


def cmd_postdate(urls):
    for u in urls:
        d = post_date(u)
        print(f"{d.isoformat()}  {(date.today() - d).days:>4}d  {u}" if d else f"     ?       {u}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd, rest = a[0], a[1:]
    if cmd == "fetch":
        li = False if "--skip-linkedin" in rest else True if "--only-linkedin" in rest else None
        cmd_fetch({n.lower() for n in rest if not n.startswith("--")} or None, li)
    elif cmd == "review":
        cmd_review("--all" in rest)
    elif cmd == "set":
        cmd_set(rest[0], rest[1:])
    elif cmd == "add":
        cmd_add(rest)
    elif cmd == "list":
        cmd_list(rest[0] if rest else None)
    elif cmd == "render":
        render()
    elif cmd == "postdate":
        cmd_postdate(rest)
    else:
        sys.exit(__doc__)
