"""
Funnel report — which channel, CV and week actually earn employer replies.

Reads the private data repo (tracker tables and RESPONSES.md), matches each
employer reply to the application it answers, and writes FUNNEL.md there.
Prints counts only, so the public workflow log stays empty of personal data.
"""

import json
import os
import re
from collections import defaultdict
from datetime import datetime

DATA_DIR = os.environ.get("JOB_DATA_DIR", "data")
TRACKERS = ["APPLIED_ARCHIVE.md", "APPLIED_BY_COWORK.md"]
OUT = os.path.join(DATA_DIR, "FUNNEL.md")

# Order matters: the first rule that matches the row's text decides the channel.
CHANNELS = [
    ("Email to HR",          r'direct: email|e-?mailed (the )?(cv|application)|sent (by|via) e-?mail|application e-?mail'),
    ("UN / GIZ / intl portal", r'found on (unjobs|undp|unops|giz)|inspira|quantum|giz-jobs|jobs\.giz|impactpool|tal\.net|'
                             r'fcdo|cgiar|world bank'),
    ("Company site / ATS",   r'direct: company site|company site|careers (site|portal|page)|workday|greenhouse|lever\.co|'
                             r'smartrecruiters|successfactors|taleo|icims|oracle|ashby|zoho recruit|workable|keka|darwinbox|'
                             r'kula\.ai|guest form|zohorecruit|amazon\.jobs|pinpointhq|docs\.google\.com/forms|'
                             r'form submitted|applied via|portal'),
    ("Glassdoor Easy Apply", r'glassdoor'),
    ("Indeed",               r'indeed'),
    ("LinkedIn Easy Apply",  r'easy apply|found on linkedin'),
    ("Naukri",               r'naukri'),
    ("foundit",              r'foundit'),
    ("iimjobs",              r'iimjobs'),
]
STAGE_RANK = {"interview": 3, "assessment": 2, "rejected": 1}


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


BOARDS = r'linkedin\.com|naukri\.com|glassdoor|indeed\.com|foundit|iimjobs|shine\.com|google\.com/search'


def channel_of(text):
    t = text.lower()
    for name, rx in CHANNELS:
        if re.search(rx, t):
            return name
    link = re.findall(r'\((https?://[^)]+)\)', t)
    if link and not re.search(BOARDS, link[-1]):
        return "Company site / ATS"          # the job link itself is the employer's own page
    return "Other / unclear"


def cv_of(text):
    s = (text or "").lower()
    if re.search(r'profile|saved|resume on file', s) and not re.search(r'policy|govt|government|agri|bd|strateg|programme|program|pmu|sustain', s):
        return "Site profile CV"
    for name, rx in [("GovtRelations", r'govt|government'), ("Policy", r'policy'), ("AgriTrade", r'agri'),
                     ("BD_Strategy", r'\bbd\b|strateg'), ("Programme_PMU", r'programme|program|pmu'),
                     ("Sustainability", r'sustain'), ("Custom / tailored", r'custom|cover|giz|cargill')]:
        if re.search(rx, s):
            return name
    return "Not recorded"


ALIASES = {"fcdo": "british", "uk": "british"}


def _norm(org):
    o = re.sub(r'\(.*?\)', ' ', (org or "").lower())
    o = re.sub(r'[^a-z0-9 ]+', ' ', o)
    stop = {"the", "of", "india", "pvt", "ltd", "limited", "private", "inc", "llp", "foundation", "group", "and"}
    words = [w for w in o.split() if w not in stop and len(w) > 1]
    words = [ALIASES.get(w, w) for w in words]
    return " ".join(words[:2])


def load_applications():
    apps = []
    for name in TRACKERS:
        path = os.path.join(DATA_DIR, name)
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            if not line.startswith("| ") or "✅" not in line:
                continue
            c = _cells(line)
            if len(c) < 8:
                continue
            apps.append({"org": c[3], "role": c[2], "date": c[1], "cv": c[7] if len(c) > 7 else "",
                         "channel": channel_of(line)})
    # Emails the bot sent itself (not in the Cowork trackers)
    try:
        for e in json.load(open(os.path.join(DATA_DIR, "applied_jobs.json"), encoding="utf-8")):
            if e.get("method") == "email":
                apps.append({"org": e.get("org", ""), "role": e.get("title", ""), "date": e.get("date", ""),
                             "cv": os.path.basename(e.get("cv", "")), "channel": "Email to HR"})
    except Exception:
        pass
    return apps


def load_replies():
    path = os.path.join(DATA_DIR, "RESPONSES.md")
    if not os.path.exists(path):
        return []
    text = open(path, encoding="utf-8").read()
    if "## All replies" not in text:
        return []
    block = text.split("## All replies", 1)[1].split("\n## ", 1)[0]
    best = {}
    for line in block.splitlines():
        if not line.startswith("| ") or line.startswith("| Date") or "---" in line:
            continue
        c = _cells(line)
        if len(c) < 4:
            continue
        stage = c[3]
        kind = ("interview" if "🟢" in stage else "assessment" if "🟡" in stage
                else "rejected" if "🔴" in stage else None)
        if not kind:
            continue                                   # acknowledgements don't count
        key = _norm(c[1])
        if key and STAGE_RANK[kind] > STAGE_RANK.get(best.get(key, {}).get("kind"), 0):
            best[key] = {"org": c[1], "kind": kind}
    return list(best.values())


def main():
    apps, replies = load_applications(), load_replies()
    by_org = defaultdict(list)
    for a in apps:
        by_org[_norm(a["org"])].append(a)

    stats = defaultdict(lambda: {"applied": 0, "reply": 0, "positive": 0})
    cv_stats = defaultdict(lambda: {"applied": 0, "reply": 0, "positive": 0})
    for a in apps:
        stats[a["channel"]]["applied"] += 1
        cv = cv_of(a["cv"])
        a["cv_key"] = cv
        cv_stats[cv]["applied"] += 1

    unmatched = []
    for r in replies:
        key = _norm(r["org"])
        matches = by_org.get(key)
        if not matches and key:                         # fall back to the first word ("mckinsey" ~ "mckinsey company")
            first = key.split()[0]
            cands = [k for k in by_org if k.split() and k.split()[0] == first]
            if len(cands) == 1:
                matches = by_org[cands[0]]
        if not matches:
            unmatched.append(r)
            continue
        a = matches[-1]                                 # the latest application to that employer
        for table, key in ((stats, a["channel"]), (cv_stats, a["cv_key"])):
            table[key]["reply"] += 1
            if r["kind"] in ("interview", "assessment"):
                table[key]["positive"] += 1

    def rows(table):
        out = []
        for k, v in sorted(table.items(), key=lambda kv: (-kv[1]["positive"], -kv[1]["reply"], -kv[1]["applied"])):
            rate = f"{100 * v['positive'] / v['applied']:.1f}%" if v["applied"] else "–"
            out.append(f"| {k} | {v['applied']} | {v['reply']} | {v['positive']} | {rate} |")
        return out

    now = datetime.now().strftime("%d %b %Y, %H:%M")
    lines = [
        "# Funnel: what earns replies",
        "",
        f"_Rebuilt by the job bot, {now} (UTC). Applied = ✅ rows in the trackers plus the bot's own emails. "
        "Any reply = interview, assessment or rejection by a person or process (plain acknowledgements don't count). "
        "Positive = interview or assessment._",
        "",
        "## By channel",
        "",
        "| Channel | Applied | Any reply | Positive | Positive rate |",
        "|---|---|---|---|---|",
        *rows(stats),
        "",
        "## By CV",
        "",
        "| CV | Applied | Any reply | Positive | Positive rate |",
        "|---|---|---|---|---|",
        *rows(cv_stats),
        "",
    ]
    if unmatched:
        lines += ["## Replies not matched to a tracker row", "",
                  *[f"- {r['org']} ({r['kind']})" for r in unmatched], ""]
    lines += ["_How to use: shift daily targets toward the channels with the highest positive rate; "
              "a channel with 50+ applications and no positive reply is a candidate to cut._", ""]
    open(OUT, "w", encoding="utf-8").write("\n".join(lines))
    print(f"funnel: {len(apps)} applications, {len(replies)} replies, {len(unmatched)} unmatched")


if __name__ == "__main__":
    main()
