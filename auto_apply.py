"""
Auto-apply — sends applications for strong South-India matches, by email only.

Runs after each alert run on GitHub Actions. For every new match that is in
anywhere in India or remote, scored 4+/10 by Gemini and not a junior post:

  * If the posting or notice names an application email address, Gemini writes
    a tailored cover email from cv_profile.txt and it is sent from the applicant's
    Gmail with the CV attached and a BCC to the applicant.
  * Otherwise (LinkedIn Easy Apply, company portals, government online forms)
    a ready-to-paste kit — cover letter, standard answers, link — goes to
    Telegram, so applying takes a couple of minutes.

LinkedIn itself is never logged into: automated Easy Apply breaks LinkedIn's
terms and gets accounts restricted.

Sending needs the GMAIL_APP_PASSWORD secret (a Google App Password). Without
it the bot only sends kits. Every application is logged in applied_jobs.json,
and nothing is sent twice to the same organisation for the same role.
"""

import difflib
import hashlib
import io
import json
import os
import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_private_text(name, default):
    try:
        with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def configure(data_dir):
    """Point at the private data folder and load the applicant's details."""
    global DATA_DIR, APPLIED_FILE, LOG_FILE, LOG_URL, CV_FILE, CV_PROFILE_FILE, WRITER_SYSTEM
    global APPLICANT_NAME, APPLICANT_EMAIL, APPLICANT_PHONE, APPLICANT_LINKEDIN
    global EXPECTED_CTC, NOTICE_PERIOD, NEVER_APPLY_ORGS
    DATA_DIR        = data_dir
    APPLIED_FILE    = os.path.join(data_dir, "applied_jobs.json")
    LOG_FILE        = os.path.join(data_dir, "APPLICATIONS.md")
    CV_PROFILE_FILE = os.path.join(data_dir, "cv_profile.txt")
    try:
        with open(os.path.join(data_dir, "applicant.json"), encoding="utf-8") as f:
            a = json.load(f)
    except (OSError, ValueError):
        a = {}
    APPLICANT_NAME     = a.get("name", "")
    APPLICANT_EMAIL    = os.environ.get("GMAIL_ADDRESS") or a.get("email", "")
    APPLICANT_PHONE    = a.get("phone", "")
    APPLICANT_LINKEDIN = a.get("linkedin", "")
    EXPECTED_CTC       = a.get("expected_ctc", "negotiable")
    NOTICE_PERIOD      = a.get("notice_period", "")
    LOG_URL            = a.get("log_url", "")
    CV_FILE            = os.path.join(data_dir, a.get("cv_file", "cv/CV.pdf"))
    NEVER_APPLY_ORGS   = re.compile(a.get("never_apply_orgs_regex", r"(?!x)x"), re.IGNORECASE)
    WRITER_SYSTEM      = _load_private_text("writer_prompt.txt", WRITER_SYSTEM_DEFAULT)
    global STANDARD_ANSWERS, CV_VARIANTS
    STANDARD_ANSWERS   = a.get("standard_answers", [])
    CV_VARIANTS        = [(re.compile(v["title_regex"], re.IGNORECASE), os.path.join(data_dir, v["file"]), v.get("focus"))
                          for v in a.get("cv_variants", []) if os.path.exists(os.path.join(data_dir, v["file"]))]


DATA_DIR = HERE
STANDARD_ANSWERS = []
CV_VARIANTS = []          # (title regex, CV path, focus): Gemini's focus for the JD wins, then title, else CV_FILE
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")

MIN_AI_SCORE      = 4        # same bar as the alerts: apply to every India / remote alert
MAX_SENT_PER_DAY  = 10
MAX_KITS_PER_RUN  = 40
KITS_TO_TELEGRAM  = False    # kits go only to the log, where the Cowork browser agent applies from it
DESC_CHARS        = 6000

# Too junior for a mid-to-senior professional
JUNIOR_TITLE = re.compile(
    r'young professional|\byp[- ]?i\b|project associate|research associate|'
    r'\bassociate[- ]?i\b|intern|trainee|junior|\bjr\.?\b|entry[- ]level|fresher|'
    # "Assistant Director", "Executive Director" and "Senior Fellow" are senior
    r'assistant(?!\s+(director|general manager|vice president|professor))|'
    r'(?<!senior )fellow(ship)?\b|\bexecutive\b(?!\s+director)|'
    r'(?<!state )(?<!senior )coordinator\b',
    re.IGNORECASE)

_EMAIL     = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
_BAD_EMAIL = re.compile(
    r'noreply|no-reply|donotreply|freejobalert|linkedin|example\.|privacy|'
    r'abuse|webmaster|support@|grievance|rti|vigilance|tender|sales@|'
    r'\.(png|jpg|jpeg|gif)$', re.IGNORECASE)
_APPLY_CUE = re.compile(
    r'appl|send|e-?mail|cv|resume|résumé|bio-?data|submit|share your|write to',
    re.IGNORECASE)


# ─── HELPERS ───────────────────────────────────────────────────────────────────

def _load_applied():
    try:
        with open(APPLIED_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save_applied(entries):
    with open(APPLIED_FILE, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=1, ensure_ascii=False)


def write_log(entries):
    """Human-readable record of every application, newest first."""
    emailed = [e for e in entries if e.get("method") == "email"]
    kits    = [e for e in entries if e.get("method") == "kit"]
    cell    = lambda v: str(v or "").replace("|", "/").replace("\n", " ")
    lines = [
        "# Applications log",
        "",
        f"_Updated {datetime.now().strftime('%d %b %Y, %H:%M')} (UTC) by the job bot._",
        "",
        f"**{len(emailed)} emailed automatically** · **{len(kits)} kits** for the browser agent. "
        "Open jobs are listed in COWORK_TODO.md.",
        "",
        "| ID | Date | Role | Organisation | How | Fit | Link |",
        "|---|---|---|---|---|---|---|",
    ]
    ordered = sorted(entries, key=lambda e: e.get("date", ""), reverse=True)
    for e in ordered:
        how = (f"✅ Emailed to {e.get('to')}" if e.get("method") == "email" else
               f"⛔ Screened out: {cell(e.get('reason'))}" if e.get("method") == "screened_out" else
               "📝 Kit" if (e.get("ai_score") or 0) >= MIN_QUEUE_SCORE else "⏭ Low fit — not queued")
        lines.append(f"| {kit_id(e)} | {e.get('date','')} | {cell(e.get('title'))} | {cell(e.get('org'))} | "
                     f"{how} | {e.get('ai_score') or ''} | [posting]({e.get('url','')}) |")
    lines += ["", "## Cover letters", ""]
    for e in ordered:
        if not e.get("body"):
            continue
        lines += [f"<details><summary>{kit_id(e)} · {e.get('date','')} — {cell(e.get('title'))}, {cell(e.get('org'))}</summary>",
                  "", f"**Subject:** {e.get('subject','')}", "",
                  f"**CV to attach:** {e.get('cv') or os.path.relpath(CV_FILE, DATA_DIR)}", "", "```", e["body"], "```", "", "</details>", ""]
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    write_todo(entries)


MIN_QUEUE_SCORE = 4      # same bar as the alerts and the browser agent
_REMOTE_TXT = re.compile(r'remote|work from home|\bwfh\b|anywhere|worldwide|home[- ]based|virtual', re.I)
_BLR_TXT = re.compile(r'bengaluru|bangalore', re.I)
# Goal: move to South India. South cities and remote first; a job tied to another
# city only when the fit is strong (NON_SOUTH_MIN_SCORE). Plain "India" counts as open.
_SOUTH_TXT = re.compile(r'bengaluru|bangalore|hyderabad|secunderabad|chennai|kochi|cochin|ernakulam|'
                        r'thiruvananthapuram|trivandrum|kozhikode|thrissur|coimbatore|madurai|tiruchirappalli|'
                        r'mysuru|mysore|mangaluru|mangalore|hubli|hubballi|dharwad|belagavi|visakhapatnam|'
                        r'vijayawada|guntur|tirupati|puducherry|pondicherry|karnataka|kerala|tamil nadu|'
                        r'telangana|andhra', re.I)
_NONSOUTH_TXT = re.compile(r'delhi|ncr|gurgaon|gurugram|noida|faridabad|ghaziabad|mumbai|navi mumbai|thane|'
                           r'pune|kolkata|ahmedabad|gandhinagar|jaipur|lucknow|chandigarh|mohali|indore|bhopal|'
                           r'patna|ranchi|bhubaneswar|guwahati|dehradun|nagpur|surat|vadodara|raipur|'
                           r'maharashtra|gujarat|rajasthan|uttar pradesh|bihar|haryana|punjab|odisha|'
                           r'west bengal|madhya pradesh|assam', re.I)
NON_SOUTH_MIN_SCORE = 7
# UN agencies, GIZ and similar international development employers (candidate's request, 2 Dec 2026): in South India,
# near the South (Goa, Pune) or remote, a "fairly relevant" fit of 3+ is enough to queue them, advisory
# roles included. Elsewhere in India they still need the normal non-South bar.
INTL_DEV_ORG = re.compile(
    r'united nations|\bun\b|\bundp\b|\bunicef\b|\bunops\b|\bunfpa\b|\bunhcr\b|\bunesco\b|\bunido\b|'
    r'\bunep\b|un women|un-habitat|\bfao\b|\bwfp\b|world food programme|\bifad\b|\bilo\b|\biom\b|'
    r'world health organi[sz]ation|\bgiz\b|deutsche gesellschaft|\bkfw\b|world bank|\bifc\b|\bjica\b|'
    r'\bfcdo\b|british high commission|german (embassy|consulate)', re.I)
_NEAR_SOUTH_TXT = re.compile(r'\bgoa\b|panaji|\bpune\b', re.I)
INTL_DEV_MIN_SCORE = 3


def intl_dev_near_south(job):
    """A UN / GIZ-type employer whose job is in South India, Goa/Pune, remote or an unnamed Indian city."""
    if not INTL_DEV_ORG.search(job.get("org", "") or ""):
        return False
    where = f"{job.get('location', '')} {job.get('title', '')}"
    return bool(_SOUTH_TXT.search(where) or _NEAR_SOUTH_TXT.search(where) or _REMOTE_TXT.search(where)
                or not _NONSOUTH_TXT.search(where))


# Mumbai and its suburbs are excluded outright (candidate's choice, 9 Dec 2026: cost of living), unless the same posting also offers a South India city or remote work.
_EXCLUDED_CITY_TXT = re.compile(r'mumbai|navi mumbai|thane|bandra|andheri|powai|bombay', re.I)


def south_ok(job):
    """South India, remote, or unspecified city: normal bar. Mumbai: never. Other cities: fit 7+ only."""
    where = f"{job.get('location', '')} {job.get('title', '')}"
    if _EXCLUDED_CITY_TXT.search(where) and not (_SOUTH_TXT.search(where) or _REMOTE_TXT.search(where)):
        return False
    if _SOUTH_TXT.search(where) or _REMOTE_TXT.search(where) or not _NONSOUTH_TXT.search(where):
        return True
    if intl_dev_near_south(job):
        return True
    return (job.get("ai_score") or 0) >= NON_SOUTH_MIN_SCORE


def _norm(s):
    return re.sub(r'[^a-z0-9]+', ' ', (s or "").lower()).strip()


def _tracker_rows():
    """Rows of the browser agent's tracker (APPLIED_BY_COWORK.md), as lower-case text."""
    rows = []
    for name in ("APPLIED_BY_COWORK.md", "APPLIED_ARCHIVE.md"):      # live tracker + old finished rows
        path = os.path.join(DATA_DIR, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                # "🔁 Retry" rows are sent back to the to-do list, so they don't count as logged.
                rows += [l for l in f if re.match(r'\|\s*\d+\s*\|', l) and "🔁 Retry" not in l]
    return rows


_ORG_NOISE = re.compile(r'\b(the|limited|ltd|pvt|private|llp|inc|llc|plc|corp|corporation|company|co|'
                        r'india|indian|group|global|international|foundation|services|solutions|'
                        r'consulting|technologies|acceleration center|centre|center)\b')
_TITLE_NOISE = re.compile(r'\b(new delhi|delhi|bengaluru|bangalore|mumbai|india|remote|hybrid|national|'
                          r'the|of|and|for|in|at|a|an|to|with|l\d|i{1,3}|iv|nb)\b')


def _org_key(org):
    o = re.sub(r'\(.*?\)', ' ', (org or "").lower())
    return re.sub(r'\s+', ' ', _ORG_NOISE.sub(' ', _norm(o))).strip()


def _title_words(title):
    return set(_TITLE_NOISE.sub(' ', _norm(title)).split())


def _head_words(title):
    """Words of the title before the first ' - ', ',', '(' or ':' (the role, not the team)."""
    t = re.sub(r'^\s*\([^)]*\)\s*', '', (title or "").lower())        # "(Associate) Director, ..." -> "Director, ..."
    head = re.split(r'\s[-–—|:]\s|,|\(|:', t, maxsplit=1)[0]
    return _title_words(head)


# Gemini sometimes invents dealbreakers ("requires education-sector experience",
# "asks 10+ years"). Only the hard rules in writer_prompt.txt may screen a job out.
_HARD_REASON = re.compile(
    r'sales|revenue|quota|fundrais|\bIT\b|software|data[- ]engineer|digital[- ]marketing|'
    r'finance|banking|M&A|deals|audit|insurance|pharma|health|clinical|medic|'
    r'engineering degree|technical (bachelor|degree)|\bB\.?E\b|B\.?Tech|law|LL\.?B|\bCA\b|chartered|'
    r'dairy techn|veterinar|carbon|GHG|energy model|urban plan|science degree|chemistry|'
    r'ph\.?d|doctorate|language|reside|work (rights|permit|authori)|visa|outside India|junior|under 4|intern',
    re.IGNORECASE)


def real_dealbreaker(reason):
    """True if Gemini's dealbreaker is one of the hard rules, not a domain preference."""
    if re.search(r'more than 12|15\+ years|director/head/VP', reason, re.I):
        return True                   # Gemini named the hard years rule itself
    nums = [int(n) for n in re.findall(r'\d{1,2}', reason)]
    if re.search(r'years?|yrs', reason, re.I) and nums:
        low = min(n for n in nums if n != 7) if any(n != 7 for n in nums) else 0
        if (low > 12 or (low == 12 and (max(nums) > 12 or re.search(r'more than 12', reason, re.I)))
                or re.search(r'1[3-9]\+|[2-9]\d\+', reason)):
            return True               # asks more than 12 years
        if low and low < 4 and re.search(r'junior|under|less than|0-|1-|2-|3-', reason, re.I):
            return True               # junior role
        if not _HARD_REASON.search(reason):
            return False              # 8-12 / 10+ / 11+ years alone is fine
    return bool(_HARD_REASON.search(reason))


def same_job(org1, title1, org2, title2):
    """Same employer and the same role, even when sites word the title differently."""
    a, b = _org_key(org1), _org_key(org2)
    abbr = lambda o: {_norm(x) for x in re.findall(r'\(([^)]+)\)', o or "")}   # "... (CEEW)"
    same_org = bool(a and b and (a[:12] in b or b[:12] in a)) or \
        _norm(org1) in abbr(org2) or _norm(org2) in abbr(org1)
    if not same_org:
        return False
    h1, h2 = _head_words(title1), _head_words(title2)          # the role itself: "Senior Manager", "AVP"...
    if h1 and h2:
        if min(len(h1), len(h2)) <= 1:
            if h1 != h2:
                return False
        elif len(h1 & h2) / min(len(h1), len(h2)) < 0.85:
            return False
    if difflib.SequenceMatcher(None, _norm(title1), _norm(title2)).ratio() >= 0.72:
        return True
    w1, w2 = _title_words(title1), _title_words(title2)
    small = min(len(w1), len(w2))
    return small >= 3 and len(w1 & w2) / small >= 0.85


def _row_cells(r):
    c = [x.strip() for x in r.split("|")]
    return (c[3], c[4]) if len(c) > 4 else ("", "")


def _logged(e, rows, ids):
    """Has the browser agent already logged this kit (by ID, link, or organisation + role)?"""
    if kit_id(e) in ids:
        return True
    url = (e.get("url") or "").split("?")[0].rstrip("/").lower()
    if "google.com/search" in url:                     # Google Jobs links differ only in the query
        url = (e.get("url") or "").rstrip("/").lower()
    for r in rows:
        if url and url in r.lower():
            return True
        role, org = _row_cells(r)
        if same_job(e.get("org"), e.get("title"), org, role):
            return True
    return False


def repeat_of(job, applied, rows, ids):
    """A short description of the earlier entry this job repeats, or None."""
    probe = {"key": _key(job), "url": job.get("url"), "org": job.get("org"), "title": job.get("title")}
    if _logged(probe, rows, ids):
        return "already in Cowork tracker"
    for e in applied:
        if same_job(job.get("org"), job.get("title"), e.get("org"), e.get("title")):
            return f"same as queued '{e.get('title')}'"
    return None


def write_todo(entries):
    """COWORK_TODO.md: only the kits still waiting, best first — the browser agent's work list."""
    rows = _tracker_rows()
    ids = set(re.findall(r'\bK[0-9A-F]{5}\b', "".join(rows)))
    rej_path = os.path.join(DATA_DIR, "REJECT.md")                     # IDs the user vetoed
    rejected = set(re.findall(r'\bK[0-9A-F]{5}\b', open(rej_path, encoding="utf-8").read().upper())) \
        if os.path.exists(rej_path) else set()
    todo = [e for e in entries if e.get("method") == "kit" and kit_id(e) not in rejected
            and (e.get("ai_score") or 0) >= MIN_QUEUE_SCORE and not _logged(e, rows, ids)]
    todo.sort(key=lambda e: -(e.get("ai_score") or 0))
    uniq = []
    for e in todo:                                                     # one row per real job
        if not any(same_job(e.get("org"), e.get("title"), u.get("org"), u.get("title")) for u in uniq):
            uniq.append(e)
    todo = uniq
    where = lambda e: f"{e.get('location','')} {e.get('title','')} {e.get('url','')}"
    rank = lambda e: (0 if _BLR_TXT.search(where(e)) else 1 if _SOUTH_TXT.search(where(e))
                      else 2 if _REMOTE_TXT.search(where(e)) else 3,
                      -(e.get("ai_score") or 0))
    todo.sort(key=lambda e: e.get("date", ""), reverse=True)          # newest first within a tier
    todo.sort(key=rank)
    cell = lambda v: str(v or "").replace("|", "/").replace("\n", " ")
    lines = ["# Cowork to-do", "",
             f"_Built {datetime.now().strftime('%d %b %Y, %H:%M')} (UTC) by the job bot from APPLICATIONS.md "
             "minus every job already in APPLIED_BY_COWORK.md._", "",
             f"**{len(todo)} jobs to apply to**, Bengaluru first, then other South India cities, then remote, then by fit. "
             "Put the ID at the start of the Notes column when you log each one.", "",
             "_Don't want one? Add its ID to REJECT.md and Cowork will skip it._", "",
             "| ID | Fit | Role | Organisation | Location | CV | Link |", "|---|---|---|---|---|---|---|"]
    for e in todo:
        lines.append(f"| {kit_id(e)} | {e.get('ai_score') or ''} | {cell(e.get('title'))} | {cell(e.get('org'))} | "
                     f"{cell(e.get('location'))} | {os.path.basename(e.get('cv') or '')} | [job]({e.get('url','')}) |")
    with open(os.path.join(DATA_DIR, "COWORK_TODO.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"[auto-apply] COWORK_TODO.md: {len(todo)} open job(s) for the browser agent.")


def kit_id(entry):
    """Short stable ID shared by the queue, the to-do list and Cowork's tracker."""
    return "K" + hashlib.sha1(entry["key"].encode()).hexdigest()[:5].upper()


def _key(job):
    norm = lambda s: re.sub(r'[^a-z0-9]+', ' ', (s or "").lower()).strip()
    return f"{norm(job.get('org'))}|{norm(job.get('title'))}"


def _strip_html(raw):
    import html as _html
    raw = re.sub(r'(?is)<(script|style|nav|header|footer)[^>]*>.*?</\1>', ' ', raw or "")
    raw = re.sub(r'(?i)<br\s*/?>|</p>|</li>', '\n', raw)
    return re.sub(r'[ \t]+', ' ', _html.unescape(re.sub(r'<[^>]+>', ' ', raw))).strip()


def _pdf_text(data):
    try:
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages[:6])
    except Exception:
        return ""


_LI_ID = re.compile(r'linkedin\.com/(?:comm/)?jobs/view/(?:[^/?]*?-)?(\d{6,})')


def linkedin_closed(job, fetch_page):
    """True when LinkedIn says the posting is 'No longer accepting applications'."""
    m = _LI_ID.search(job.get("url", ""))
    if not m:
        return False
    try:
        page = fetch_page(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}")
    except Exception:
        return False                      # can't tell — queue it and let the browser agent check
    time.sleep(1.0)
    return "no longer accepting applications" in page.lower()


def fetch_full_text(job, fetch_page, fetch_bytes):
    """Full posting text (LinkedIn description, web page or PDF notice)."""
    if len(job.get("description") or "") >= 300:     # carried in from an alert email
        return job["description"][:DESC_CHARS]
    url = job["url"]
    try:
        m = re.search(r'linkedin\.com/jobs/view/.*?-(\d{6,})(?:\?|$)', url)
        if m:
            page = ""
            for attempt in range(3):          # the guest API rate-limits bursts
                try:
                    page = fetch_page(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}")
                    break
                except Exception:
                    time.sleep(20 * (attempt + 1))
            if not page:
                return ""
            dm = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', page, re.DOTALL)
            return _strip_html(dm.group(1) if dm else page)[:DESC_CHARS]
        if re.search(r'\.pdf($|\?)', url, re.IGNORECASE):
            return _pdf_text(fetch_bytes(url))[:DESC_CHARS]
        text = _strip_html(fetch_page(url))
        # Aggregator articles link the official notice PDF — read that too
        pm = re.search(r'href="([^"]+\.pdf)"', fetch_page(url), re.IGNORECASE) if "freejobalert" in url else None
        if pm:
            text += "\n\nOFFICIAL NOTICE:\n" + _pdf_text(fetch_bytes(pm.group(1)))
        return text[:DESC_CHARS]
    except Exception as e:
        print(f"  [auto-apply] could not read {url}: {e}")
        return ""


def find_application_email(text):
    """An email address the posting asks applications to go to, or None.

    Only addresses with an application cue ("send your CV to", "apply at")
    within 150 characters count — a stray contact or webmaster address is never
    used as the application address.
    """
    for m in _EMAIL.finditer(text or ""):
        addr = m.group(0).rstrip(".")
        if _BAD_EMAIL.search(addr):
            continue
        window = text[max(0, m.start() - 150):m.end() + 60]
        if _APPLY_CUE.search(window):
            return addr
    return None


REMOTE = re.compile(r'remote|work from home|\bwfh\b|anywhere|worldwide|home[- ]based|telecommut|virtual', re.I)


def _MISSION(job):
    import sys
    main = sys.modules.get("job_alert") or sys.modules.get("__main__")
    fn = getattr(main, "is_mission_job", None)
    if fn is None:
        from job_alert import is_mission_job as fn
    return fn(job)


def eligible(job, is_bangalore):
    loc = (job.get("location") or "").lower()
    if not (is_bangalore(job) or REMOTE.search(loc + " " + job.get("title", ""))):
        return False
    score = job.get("ai_score")
    if score is None:
        if job.get("relevance") != "HIGH":
            return False
    elif score < (INTL_DEV_MIN_SCORE if intl_dev_near_south(job) else MIN_AI_SCORE):
        return False
    if JUNIOR_TITLE.search(job.get("title", "")) or NEVER_APPLY_ORGS.search(job.get("org", "")):
        return False
    return True


# ─── GEMINI: METHOD + COVER LETTER ─────────────────────────────────────────────

WRITER_SYSTEM_DEFAULT = ("""You prepare a truthful job application for one candidate.
CANDIDATE (the ONLY facts you may use): {profile}
Fixed details: name {name}; phone {phone}; email {email}; LinkedIn {linkedin}; notice period {notice}.
Never mention CTC or salary in the cover email.
Reply with ONLY a JSON object with keys method ("email"|"portal"|"unclear"), requires_format (bool), subject, body (170-230 word cover email), why_fit (one line).""")
WRITER_SYSTEM = WRITER_SYSTEM_DEFAULT


def write_application(job, text, ai_call, profile):
    system = WRITER_SYSTEM.format(
        profile=profile, name=APPLICANT_NAME, phone=APPLICANT_PHONE,
        email=APPLICANT_EMAIL, linkedin=APPLICANT_LINKEDIN,
        notice=NOTICE_PERIOD, ctc=EXPECTED_CTC)
    user = (f"JOB: {job['title']}\nEMPLOYER: {job['org']}\nLOCATION: {job.get('location','')}\n"
            f"LINK: {job['url']}\n\nPOSTING:\n{text or '(no description available)'}")
    raw = ai_call(system, user)
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])


# ─── SENDING ───────────────────────────────────────────────────────────────────

def pick_cv(job, app=None):
    """The CV version that fits the posting: Gemini's read of the JD, else the job title."""
    focus = (app or {}).get("cv_focus")
    return (next((path for _, path, f in CV_VARIANTS if focus and f == focus), None)
            or next((path for rx, path, _ in CV_VARIANTS if rx.search(job.get("title", ""))), CV_FILE))


def send_email(to_addr, subject, body, cv_path):
    msg = EmailMessage()
    msg["From"]     = f"{APPLICANT_NAME} <{APPLICANT_EMAIL}>"
    msg["To"]       = to_addr
    msg["Bcc"]      = APPLICANT_EMAIL
    msg["Reply-To"] = APPLICANT_EMAIL
    msg["Subject"]  = subject
    msg.set_content(body)
    with open(cv_path, "rb") as f:
        msg.add_attachment(f.read(), maintype="application", subtype="pdf",
                           filename=os.path.basename(cv_path))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(APPLICANT_EMAIL, GMAIL_APP_PASSWORD)
        s.send_message(msg)


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _kit_message(job, app):
    return "\n".join([
        "📝 <b>Application kit — apply in 2 min</b>",
        f"<b>{_esc(job['title'])}</b>",
        f"{_esc(job['org'])} · {_esc(job.get('location',''))}",
        f"Fit {job.get('ai_score','?')}/10: {_esc(app.get('why_fit',''))}",
        f"<a href=\"{job['url']}\">Open the job →</a>",
        "",
        "<b>Cover letter</b> — tap the block to copy it:",
        f"<pre>{_esc(app.get('body', ''))}</pre>",
        "",
        "<b>Standard answers</b>",
        f"Notice period: {NOTICE_PERIOD} · Expected CTC: {EXPECTED_CTC}",
        *[l for l in STANDARD_ANSWERS],
    ])[:4000]


# ─── ENTRY POINT ───────────────────────────────────────────────────────────────

def run(jobs, ai_call, fetch_page, fetch_bytes, notify, is_bangalore):
    """Apply to / prepare kits for eligible jobs. Never raises."""
    try:
        _run(jobs, ai_call, fetch_page, fetch_bytes, notify, is_bangalore)
    except Exception as e:
        print(f"[auto-apply] stopped: {type(e).__name__}: {e}")


def _run(jobs, ai_call, fetch_page, fetch_bytes, notify, is_bangalore):
    try:
        with open(CV_PROFILE_FILE, encoding="utf-8") as f:
            profile = f.read().strip()
    except OSError:
        print("[auto-apply] no cv_profile.txt — skipped.")
        return

    applied   = _load_applied()
    before    = len(applied)
    done_keys = {e["key"] for e in applied}
    today     = datetime.now().strftime("%Y-%m-%d")
    sent_today = sum(1 for e in applied if e.get("date") == today and e.get("method") == "email")
    can_send  = bool(GMAIL_APP_PASSWORD and APPLICANT_EMAIL) and os.path.exists(CV_FILE)

    # Embassy / trade-office jobs are alerted, never auto-applied: the candidate applies himself.
    todo = [j for j in jobs if eligible(j, is_bangalore) and _key(j) not in done_keys and not _MISSION(j)]
    north = [j for j in todo if not south_ok(j)]
    todo = [j for j in todo if south_ok(j)]
    if north:
        print(f"[auto-apply] {len(north)} job(s) outside South India with fit below {NON_SOUTH_MIN_SCORE}: not queued")
    # Why the rest were skipped — shown in the run log
    why = {"not in India/remote": 0, f"fit below {MIN_AI_SCORE}": 0, "junior title": 0, "already applied": 0}
    for j in jobs:
        loc = (j.get("location") or "").lower()
        if not (is_bangalore(j) or REMOTE.search(loc + " " + j.get("title", ""))):
            why["not in India/remote"] += 1
        elif (j.get("ai_score") if j.get("ai_score") is not None else (8 if j.get("relevance") == "HIGH" else 0)) < (
                INTL_DEV_MIN_SCORE if intl_dev_near_south(j) else MIN_AI_SCORE):
            why[f"fit below {MIN_AI_SCORE}"] += 1
        elif JUNIOR_TITLE.search(j.get("title", "")) or NEVER_APPLY_ORGS.search(j.get("org", "")):
            why["junior title"] += 1
        elif _key(j) in done_keys:
            why["already applied"] += 1
    print(f"[auto-apply] of {len(jobs)} matches, skipped: " + ", ".join(f"{k} {v}" for k, v in why.items() if v))
    print(f"\n[auto-apply] {len(todo)} eligible job(s); "
          f"{'email sending ON' if can_send else 'kits only (no GMAIL_APP_PASSWORD)'}.")
    kits = 0
    rows = _tracker_rows()
    ids = set(re.findall(r'\bK[0-9A-F]{5}\b', "".join(rows)))

    for job in todo:
        rep = repeat_of(job, applied, rows, ids)
        if rep:
            print(f"  [auto-apply] repeat, not queued ({rep}): {job['title']} — {job['org']}")
            continue
        if linkedin_closed(job, fetch_page):
            print(f"  [auto-apply] closed on LinkedIn, not queued: {job['title']}")
            continue
        text  = fetch_full_text(job, fetch_page, fetch_bytes)
        if len(text) < 300:
            # Google Jobs / Glassdoor / Indeed pages block scripts, so retrying never
            # helps. Queue it for the browser agent, which reads the page itself and
            # writes the cover letter from it.
            if kits >= MAX_KITS_PER_RUN or (job.get("ai_score") or 0) < MIN_QUEUE_SCORE:
                continue
            kits += 1
            applied.append({"key": _key(job), "title": job["title"], "org": job["org"],
                            "url": job["url"], "location": job.get("location", ""), "date": today, "ai_score": job.get("ai_score"),
                            "subject": f"Application for {job['title']}",
                            "body": ("(No cover letter yet: the bot could not read this posting. "
                                     "Cowork: open the job, read the description, and write 150–200 "
                                     "words from CV facts only if a cover letter is asked for.)"),
                            "cv": os.path.relpath(pick_cv(job), DATA_DIR), "method": "kit"})
            print(f"  [auto-apply] kit (no posting text, Cowork reads the page): {job['title']}")
            continue
        email = find_application_email(text)
        app = None
        for attempt in range(2):          # one retry: Gemini 503s are usually brief
            try:
                app = write_application(job, text, ai_call, profile)
                break
            except Exception as e:
                print(f"  [auto-apply] Gemini failed for {job['title']}: {e}")
                if attempt == 0:
                    time.sleep(20)
        if app is None:
            # Don't lose a fitting job: queue a kit and let Cowork read the page and apply its own rules
            if kits < MAX_KITS_PER_RUN and (job.get("ai_score") or 0) >= MIN_QUEUE_SCORE:
                kits += 1
                applied.append({"key": _key(job), "title": job["title"], "org": job["org"],
                                "url": job["url"], "location": job.get("location", ""), "date": today, "ai_score": job.get("ai_score"),
                                "subject": f"Application for {job['title']}",
                                "body": ("(No cover letter yet: the AI writer was unavailable. "
                                         "Cowork: open the job, read the description, check the skip rules, and write 150-200 "
                                         "words from CV facts only if a cover letter is asked for.)"),
                                "cv": os.path.relpath(pick_cv(job), DATA_DIR), "method": "kit"})
                print(f"  [auto-apply] kit (AI writer down, Cowork reads the page): {job['title']}")
            continue
        time.sleep(7)                     # Gemini free-tier pacing
        if app.get("dealbreaker") and not real_dealbreaker(str(app["dealbreaker"])):
            print(f"  [auto-apply] dealbreaker ignored (not a hard rule): {app['dealbreaker']} — {job['title']}")
            app["dealbreaker"] = None
        if app.get("dealbreaker"):
            # The full posting rules him out (years, seniority, sales targets, specialist degree...).
            applied.append({"key": _key(job), "title": job["title"], "org": job["org"], "url": job["url"],
                            "location": job.get("location", ""), "date": today, "ai_score": job.get("ai_score"),
                            "method": "screened_out", "reason": str(app["dealbreaker"])[:160]})
            print(f"  [auto-apply] screened out on full posting ({app['dealbreaker']}): {job['title']}")
            continue

        by_email = (email and app.get("method") == "email" and not app.get("requires_format")
                    and email.lower() in (text or "").lower())
        entry = {"key": _key(job), "title": job["title"], "org": job["org"],
                 "url": job["url"], "location": job.get("location", ""), "date": today, "ai_score": job.get("ai_score"),
                 "subject": app.get("subject", ""), "body": app.get("body", ""),
                 "cv": os.path.relpath(pick_cv(job, app), DATA_DIR)}

        if by_email and can_send and sent_today < MAX_SENT_PER_DAY:
            try:
                send_email(email, app["subject"], app["body"], pick_cv(job, app))
            except Exception as e:
                print(f"  [auto-apply] send to {email} failed: {e}")
                continue
            sent_today += 1
            applied.append({**entry, "method": "email", "to": email})
            notify("\n".join([
                "✅ <b>Applied automatically</b>",
                f"<b>{_esc(job['title'])}</b> — {_esc(job['org'])}",
                f"Sent to {_esc(email)} with your CV (copy in your Gmail).",
                f"Fit {job.get('ai_score','?')}/10: {_esc(app.get('why_fit',''))}",
                f"<a href=\"{job['url']}\">Posting →</a>",
            ]))
            print(f"  [auto-apply] SENT: {job['title']} → {email}")
        elif kits < MAX_KITS_PER_RUN and (job.get("ai_score") or 0) >= MIN_QUEUE_SCORE:
            if KITS_TO_TELEGRAM and notify(_kit_message(job, app)) is False:
                print(f"  [auto-apply] kit not delivered, will retry: {job['title']}")
                continue
            kits += 1
            applied.append({**entry, "method": "kit"})
            print(f"  [auto-apply] kit: {job['title']}")

    _save_applied(applied)
    write_log(applied)
    new = len(applied) - before
    if new:
        emailed = sum(1 for e in applied if e.get("method") == "email")
        notify(f"📒 <b>Applications log</b>: {new} new this run · {emailed} emailed in total · "
               f"{len(applied) - emailed} queued for the browser agent in total\n<a href=\"{LOG_URL}\">Open the full log →</a>")
