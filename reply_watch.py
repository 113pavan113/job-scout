"""
Reply watch — pings Telegram within the hour when an employer replies with an
interview invite, an assessment / questionnaire or an offer.

Reads Gmail over IMAP in read-only mode (BODY.PEEK: nothing is marked read,
moved or deleted). Job-board alert mails, newsletters and the applicant's own
sent mail are ignored. Message ids already alerted are kept (as hashes) in the
private data repo, so each mail is reported once. Rejections are only logged.

Prints nothing personal: the workflow log of this public repo stays empty.
"""

import email
import hashlib
import imaplib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime, parseaddr

DATA_DIR  = os.environ.get("JOB_DATA_DIR", "data")
SEEN_FILE = os.path.join(DATA_DIR, "replies_seen.json")
LOG_FILE  = os.path.join(DATA_DIR, "RESPONSES.md")
LOOKBACK_HOURS = 36

# Senders that are never an employer reply (job-board alerts, marketing, finance)
NOT_EMPLOYER = re.compile(
    r'naukrialerts|jobalert|jobalerts|jobs-listings@linkedin|jobs-noreply@linkedin|'
    r'notifications?@linkedin|messages-noreply@linkedin|@iimjobs|@foundit|@monster|@shine\.com|'
    r'indeed\.com|glassdoor|notify-noreply@google|calendar-notification@google|'
    r'@naukri\.com|naukri\.com>|@hirist|@instahyre|@apna|@timesjobs|@ambitionbox|michaelpage|newsletter|noreply@medium|'
    r'@nse\.co\.in|@bseindia|sharekhan|@axis|@hdfc|@icici|@sbi|makemytrip|flipkart|amazon\.in|'
    r'@(?!careers\.)(?:[\w-]+\.)*(?:swiggy|zomato|uber|olacabs|ola|paytm|phonepe)\.(?:com|in)|@substack|fyers|upstox|zerodha|groww|@quora|@youtube|@facebook|@instagram|@e\.read\.ai|read\.ai|whitecrow|otter\.ai|fireflies\.ai',
    re.IGNORECASE)

KINDS = [  # first match wins
    ("offer",      "🎉 OFFER",      re.compile(r'\boffer letter\b|\bpleased to offer\b|\boffer of employment\b|\bjob offer\b', re.I)),
    ("cancelled",  "⚠️ CANCELLED/RESCHEDULED", re.compile(
        r'^\W*(cancell?ed|updated) (event|invitation)|interview (has been |is )?(cancell?ed|postponed|rescheduled)|'
        r'(cancell?ed|postponed|rescheduled) (the |your )?interview|'
        r'(would like to|need to|have to|must|to) reschedule (the |your )?(interview|call|meeting)|reschedule your interview', re.I)),
    ("interview",  "🟢 INTERVIEW",  re.compile(
        r'(invite|invitation|invited|schedule[ds]?|shortlisted|selected)\W+(\w+\W+){0,6}interview|'
        r'interview (invite|invitation|schedule\b|slot|details|call|round|on \w+day)|'
        r'virtual (interview|meeting)|meeting invitation|schedule (a|your) (call|discussion|meeting)|'
        r'shortlisted|next round|confirm your availability|available for a (call|discussion)|'
        r'teams\.microsoft\.com/(l/)?meet|meet\.google\.com/[a-z]|zoom\.us/j/|telephonic (round|discussion)', re.I)),
    ("assessment", "🟡 ASSESSMENT", re.compile(
        r'\bassessment\b|questionnaire|\bassignment\b|case study|written test|online test|aptitude|'
        r'hackerrank|mettl|codility|\bshl\b|hirevue|video interview|complete the following', re.I)),
    ("rejection",  "🔴 rejected",   re.compile(
        r'unfortunately|we regret|move forward with (another|other|different)|regret to inform|not progressed further|not been selected|not (be )?moving forward|other candidates|'
        r'decided to proceed with|position has been filled|not shortlisted|'
        r'not (be )?(proceeding|going forward)|not be considering you|not considering you|pursue other|no longer (being )?considered|will not be progressing|'
        r'selected another candidate|(profile|application) did not match|more closely match|decided not to (take|move|proceed)|not to take your application ahead|not working out|cannot process your candidature|isn.t progressing|(has|have) not been successful|(was|were) unsuccessful|unsuccessful on this occasion|not (be )?taking your (application|candidacy) (forward|further)|will not be (moving|taking) (you )?forward', re.I)),
]
# "Thanks for applying, we will contact you if..." — an acknowledgement, not an invite
ACK = re.compile(r'thank you (very much )?for (your )?(interest|applying|application)|'
                 r'we have received your application|application (has been )?received|'
                 r'if (you are|you\'re|your application is) (not )?(contacted|successful|shortlisted)', re.I)
LINK = re.compile(r'teams\.microsoft\.com/(l/)?meet|meet\.google\.com/[a-z]|zoom\.us/j/|'
                  r'(complete|take) (the|your) (assessment|questionnaire|test)', re.I)
# The mail must look like it is about an application, not a random newsletter
ABOUT_APPLICATION = re.compile(
    r'\bappl(y|ied|ication)\b|\bcandida(te|cy)\b|\bposition\b|\brole\b|\bresume\b|\bcv\b|'
    r'\binterview\b|\brecruit|\bhiring\b|talent acquisition', re.I)


def _subject(msg):
    try:
        return str(make_header(decode_header(msg.get("Subject", ""))))
    except Exception:
        return msg.get("Subject", "") or ""


def _body(msg):
    for want in ("text/plain", "text/html"):
        for part in msg.walk():
            if part.get_content_type() == want:
                raw = part.get_payload(decode=True) or b""
                text = raw.decode(part.get_content_charset() or "utf-8", "replace")
                if want == "text/html":
                    text = re.sub(r'<[^>]+>', ' ', text)
                return re.sub(r'\s+', ' ', text)
    return ""


def classify(sender, subject, body):
    """Return (kind, label) for an employer reply, or None."""
    # Indeed relays real employer replies: "An update on your application from <company>"
    indeed_update = re.search(r'indeed\.com', sender, re.I) and re.search(
        r'update on your application from|your application (to|for) ', subject, re.I)
    if NOT_EMPLOYER.search(sender) and not indeed_update:
        return None
    if re.match(r'\W*job\s*[|/]', subject, re.I):     # job-board recruiter broadcast ("Job | X in Y")
        return None
    if re.search(r'^\W*reminder\W.*complete (your |the )?application', subject, re.I):
        return None                                   # "finish your application" nudge, not an employer reply
    head = f"{subject} {body[:4000]}"
    if not ABOUT_APPLICATION.search(head):
        return None
    # Ignore the quoted earlier mails in a reply chain when judging the newest message
    newest = re.split(r'\bOn .{5,80} wrote:|-{3,}\s*Original Message\s*-{3,}|_{5,}\s*From:', head, maxsplit=1)[0]
    plain_ack = ACK.search(newest) and not LINK.search(newest)
    rejected = next((rx for k, _, rx in KINDS if k == "rejection"), None)
    for kind, label, rx in KINDS:
        # Rejection boilerplate often warns about 'job offer' scams; a clear rejection beats a weak offer match
        if kind == "offer" and rejected and rejected.search(newest):
            continue
        if plain_ack and kind in ("interview", "assessment"):
            continue
        if rx.search(newest):
            return kind, label
    return None


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
            return json.load(r).get("ok", False)
    except Exception:
        return False


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def log_row(when, org, subject, label):
    """Append to the 'Auto-detected' section of RESPONSES.md (private repo)."""
    head = "## Auto-detected by reply watch (newest first, review in the nightly report)"
    row = f"| {when} | {org} | {subject.replace('|', '/')[:120]} | {label} |"
    text = open(LOG_FILE, encoding="utf-8").read() if os.path.exists(LOG_FILE) else "# Employer responses\n"
    if head not in text:
        text = text.rstrip() + f"\n\n{head}\n\n| Received | From | Subject | Kind |\n|---|---|---|---|\n"
    a = text.index(head)
    b = text.index("|---|---|---|---|", a) + len("|---|---|---|---|")
    text = text[:b] + "\n" + row + text[b:]
    open(LOG_FILE, "w", encoding="utf-8").write(text)


def main():
    address = ""
    try:
        address = json.load(open(os.path.join(DATA_DIR, "applicant.json"), encoding="utf-8")).get("email", "")
    except Exception:
        pass
    password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not address or not password:
        print("reply-watch: no mailbox credentials")
        return 0
    seen = set(json.load(open(SEEN_FILE))) if os.path.exists(SEEN_FILE) else set()
    since = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    found = alerted = 0
    box = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        box.login(address, password)
        box.select('"[Gmail]/All Mail"', readonly=True)
        typ, data = box.search(None, "X-GM-RAW", '"newer_than:2d -in:sent -in:spam -in:trash"')
        for mid in (data[0] or b"").split()[-300:]:
            typ, parts = box.fetch(mid, "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            msg = email.message_from_bytes(parts[0][1])
            msg_id = (msg.get("Message-ID") or "").strip()
            key = hashlib.sha1(msg_id.encode()).hexdigest()[:16]
            if not msg_id or key in seen:
                continue
            try:
                when = parsedate_to_datetime(msg.get("Date"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if when < since:
                continue
            name, sender = parseaddr(msg.get("From", ""))
            if sender.lower() == address.lower():
                continue
            subject = _subject(msg)
            hit = classify(sender.lower(), subject, _body(msg))
            if not hit:
                continue
            kind, label = hit
            seen.add(key)
            found += 1
            ist = when.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M")
            org = name or sender.split("@")[-1]
            log_row(ist, org, subject, label)
            if kind != "rejection":
                link = "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote(f"rfc822msgid:{msg_id.strip('<>')}")
                text = (f"<b>{label}</b> — employer reply\n"
                        f"<b>From:</b> {_esc(org)} ({_esc(sender)})\n"
                        f"<b>Subject:</b> {_esc(subject[:200])}\n"
                        f"<b>Received:</b> {ist} IST\n"
                        f'<a href="{link}">Open in Gmail</a>\n\nReply soon — most invites expect an answer the same day.')
                alerted += send_telegram(text)
    finally:
        try:
            box.logout()
        except Exception:
            pass
    json.dump(sorted(seen)[-5000:], open(SEEN_FILE, "w"))
    print(f"reply-watch: {found} employer replies, {alerted} alerts sent")   # counts only
    return 0


if __name__ == "__main__":
    sys.exit(main())
