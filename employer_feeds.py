"""
Employer career pages — think tanks, foundations and consultancies that post
many roles only on their own job systems, not on LinkedIn.

Each employer runs a standard applicant-tracking system with a public job
feed: Workday (JSON "cxs" endpoint), Workable (widget API) or Zoho Recruit
(the career page embeds its job list). Only openings in India or remote are
kept. Never raises.
"""

import html
import json
import re
import urllib.request
from datetime import date

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
      "Accept": "application/json", "Content-Type": "application/json"}
SOURCE = "Employer careers"
INDIA = re.compile(r'\bindia\b|delhi|bengaluru|bangalore|mumbai|hyderabad|chennai|pune|gurugram|gurgaon|'
                   r'noida|kolkata|ahmedabad|jaipur|lucknow|patna|bhubaneswar|remote', re.I)

# (employer, host, tenant, site, search text)
WORKDAY = [
    ("WRI India",             "wri.wd501.myworkdayjobs.com",             "wri",             "WRI_India",                      ""),
    ("Gates Foundation",      "gatesfoundation.wd1.myworkdayjobs.com",   "gatesfoundation", "Gates",                          "India"),
    ("PATH",                  "path.wd1.myworkdayjobs.com",              "path",            "External",                       "India"),
    ("FHI 360",               "fhi.wd1.myworkdayjobs.com",               "fhi",             "FHI_360_External_Career_Portal", "India"),
    ("ERM",                   "erm.wd3.myworkdayjobs.com",               "erm",             "ERM_Careers",                    "India"),
    ("PwC India",             "pwc.wd3.myworkdayjobs.com",               "pwc",             "Global_Experienced_Careers",     "India government"),
    # Commodity research / market intelligence (Bengaluru, Hyderabad teams)
    ("S&P Global",            "spgi.wd5.myworkdayjobs.com",              "spgi",            "SPGI_Careers",                   "commodity"),
    ("S&P Global",            "spgi.wd5.myworkdayjobs.com",              "spgi",            "SPGI_Careers",                   "agriculture"),
    ("LSEG",                  "lseg.wd3.myworkdayjobs.com",              "lseg",            "Careers",                        "commodities"),
    # Agri and food multinationals: government affairs, regulatory, sourcing, sustainability
    ("Corteva Agriscience",   "corteva.wd5.myworkdayjobs.com",           "corteva",         "Corteva",                        "India"),
    ("Mondelez",              "mdlz.wd3.myworkdayjobs.com",              "mdlz",            "External",                       "India"),
    ("Unilever",              "unilever.wd3.myworkdayjobs.com",          "unilever",        "Unilever_Experienced_Professionals", "India"),
]
# (employer, Workable account)
WORKABLE = [
    ("Evidence Action",                 "evidence-action"),
    ("Nutrition International",         "nutritionintl"),
    ("International Water Management Institute", "international-water-management-institute"),
    ("CIMMYT",                          "cimmyt"),
]
# (employer, Zoho Recruit career host)
ZOHO = [
    ("CEEW",            "ceew.zohorecruit.in"),
    ("Swaniti Initiative", "swaniti.zohorecruit.in"),
    ("Indus Action",    "indusaction.zohorecruit.com"),
    ("Wadhwani AI",     "wadhwaniai.zohorecruit.in"),
    ("NSDC",            "nsdcindia.zohorecruit.in"),
]


def _get(url, data=None, timeout=25):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _job(title, org, location, url, description=""):
    return {"title": title.strip()[:160], "org": org, "location": (location or "India").strip()[:80],
            "url": url, "updated": "", "source": SOURCE, "description": description[:3000]}


def _workday(name, host, tenant, site, q):
    jobs, offset = [], 0
    while offset < 100:
        d = json.loads(_get(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                            {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q}))
        posts = d.get("jobPostings", [])
        for p in posts:
            loc = p.get("locationsText", "")
            if INDIA.search(loc) or (not q and "india" in site.lower()):
                jobs.append(_job(p["title"], name, loc, f"https://{host}/en-US/{site}{p['externalPath']}"))
        offset += 20
        if offset >= d.get("total", 0) or not posts:
            break
    return jobs


def _workable(name, account):
    d = json.loads(_get(f"https://apply.workable.com/api/v1/widget/accounts/{account}"))
    return [_job(j["title"], name, ", ".join(x for x in (j.get("city"), j.get("country")) if x) or
                 ("Remote" if j.get("telecommuting") else ""), j.get("url") or j.get("shortlink", ""))
            for j in d.get("jobs", [])
            if INDIA.search(f"{j.get('country','')} {j.get('city','')}") or j.get("telecommuting")]


def _zoho(name, host):
    page = _get(f"https://{host}/jobs/Careers", timeout=40)
    for m in re.finditer(r'<input type="hidden" value="(\[\{[^"]*?Posting_Title[^"]*)"', page):
        rows = json.loads(html.unescape(m.group(1)))
        return [_job(r.get("Posting_Title") or r.get("Job_Opening_Name", ""), name,
                     ", ".join(x for x in (r.get("City"), r.get("Country")) if x and x != "NA")
                     or ("Remote" if r.get("Remote_Job") else "India"),
                     f"https://{host}/jobs/Careers/{r['id']}")
                for r in rows if r.get("Publish", True) and (INDIA.search(str(r.get("Country", "")) + str(r.get("City", "")))
                                                         or r.get("Remote_Job"))]
    return []


# Public-sector bodies post notices, not ATS feeds: (employer, page, city, link pattern).
# Aggregator pages list one employer's notices each; links to individual notices are kept.
SK = "https://www.mysarkarinaukri.com/find/"
ORG_PAGES = [
    ("MPEDA",                      SK + "marine-products-export-development-authority-jobs", "Kochi",     None),
    ("Spices Board",               SK + "spices-board-of-india-jobs",                        "Kochi",     None),
    ("Coffee Board",               SK + "coffee-board-jobs",                                 "Bengaluru", None),
    ("Coconut Development Board",  SK + "coconut-development-board-jobs",                    "Kochi",     None),
    ("Rubber Board",               SK + "rubber-board-jobs",                                 "Kottayam",  None),
    ("APEDA",                      SK + "agricultural-and-processed-food-products-export-development-authority-jobs", "India", None),
    ("Tea Board",                  SK + "tea-board-jobs",                                    "India",     None),
    ("NDDB",                       SK + "national-dairy-development-board-jobs",            "India",     None),
    ("MANAGE",                     SK + "national-institute-of-agricultural-extension-management-jobs", "Hyderabad", None),
    ("NABCONS",                    SK + "nabard-consultancy-services-jobs",                  "India",     None),
    ("SFAC",                       SK + "small-farmers-agribusiness-consortium-jobs",        "India",     None),
    ("Kerala CMD (state projects incl. KERA)", "https://cmd.kerala.gov.in/recruitment/",     "Kerala",    r'cmd\.kerala\.gov\.in/recruitment/.+'),
    ("German Consulate Bengaluru", "https://india.diplo.de/in-en/ueber-uns/bengaluru",      "Bengaluru", r'/ueber-uns/bengaluru/.*\d{5,}'),
    ("German Consulate Chennai",   "https://india.diplo.de/in-en/ueber-uns/chennai",        "Chennai",   r'/ueber-uns/chennai/.*\d{5,}'),
]
_NOT_A_JOB = re.compile(r'view notification|rank list|corrigendum|addendum|result|answer key|admit card|'
                        r'interview schedule|shortlist|syllabus|^recruitment$|^careers?$', re.I)
_JUNIOR_POST = re.compile(r'\btrainee|clerk|driver|conductor|peon|attendant|multi.?tasking|data entry|'
                          r'library|typist|stenographer|security guard|lab assistant|apprentice|intern\b|teacher|professor|'
                          r'\bPRT\b|\bTGT\b|junior engineer|draughtsman', re.I)
_JOBISH = re.compile(r'recruit|vacanc|consultant|manager|officer|specialist|expert|engagement|post|'
                     r'advertis|walk.?in|executive|associate|director|adviser|advisor|job', re.I)


def _org_page(name, url, city, link_rx):
    if link_rx is None:                   # aggregator page: only this employer's own notices
        link_rx = re.escape(url.split("/find/", 1)[1]) + r'/\d+'
    page = _get(url, timeout=40)
    base = re.match(r'https?://[^/]+', url).group(0)
    jobs, seen = [], set()
    for href, text in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', page, re.S | re.I):
        title = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', text))).strip()
        link = href if href.startswith("http") else base + ("" if href.startswith("/") else "/") + href
        if (not re.search(link_rx, link) or link in seen or len(title) < 12 or _NOT_A_JOB.search(title)
                or _JUNIOR_POST.search(title) or not _JOBISH.search(title)):
            continue
        years = [int(y) for y in re.findall(r'\b(20\d\d)\b', title)]
        if years and max(years) < date.today().year:
            continue                      # an old notice still listed on the page
        seen.add(link)
        j = _job(title, name, city, link)
        j["public_body"] = True         # generic notice titles: let Gemini read them
        jobs.append(j)
    return jobs[:15]


def fetch_employer_jobs():
    print(f"\n[{SOURCE}] Checking {len(WORKDAY) + len(WORKABLE) + len(ZOHO) + len(ORG_PAGES)} employer career sites...")
    jobs = []
    for fn, rows in ((_workday, WORKDAY), (_workable, WORKABLE), (_zoho, ZOHO), (_org_page, ORG_PAGES)):
        for row in rows:
            try:
                found = fn(*row)
                print(f"  [{SOURCE}] {row[0]}: {len(found)}")
                jobs.extend(found)
            except Exception as e:
                print(f"  [{SOURCE}] {row[0]}: {type(e).__name__}: {str(e)[:80]}")
    print(f"[{SOURCE}] {len(jobs)} India / remote openings.")
    return jobs
