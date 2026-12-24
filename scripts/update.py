#!/usr/bin/env python3
"""
Nightly updater for the Illinois Education Bill Tracker.

Pulls bills that affect public education workers and students from:
  * Open States API v3  (Illinois General Assembly)   -> needs OPENSTATES_API_KEY
  * Congress.gov API v3 (U.S. House and Senate)        -> needs CONGRESS_API_KEY
  * House Clerk / Senate roll-call XML (member-by-member federal votes)

Then merges in data/curated.json (hand-maintained union positions, summaries,
extra bills) and writes:
  data/bills.json           index used by the site (no member lists, small)
  data/detail/<id>.json     full actions, sponsors, cosponsors, votes per bill
  data/changes.json         recent status changes (became law, passed, vetoed...)
  feed.xml                  Atom feed of those changes
  new_laws.json             bills that became law in THIS run (used by the workflow)

Standard library only. Either key may be missing; that source is skipped.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
DETAIL = os.path.join(DATA, "detail")
OS_KEY = os.environ.get("OPENSTATES_API_KEY", "").strip()
CG_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")

# Limits so a single run stays inside API quotas. Anything not reached is
# picked up on the next night (bills are processed most-recently-updated first).
OS_MAX_PAGES_PER_QUERY = int(os.environ.get("OS_MAX_PAGES", "30"))
OS_SLEEP = float(os.environ.get("OS_SLEEP", "6.5"))       # free tier ~10 req/min
CG_SLEEP = float(os.environ.get("CG_SLEEP", "0.8"))       # 5,000 req/hour
CG_MAX_DETAIL = int(os.environ.get("CG_MAX_DETAIL", "700"))  # bills fully refreshed per run

NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date().isoformat()

# --------------------------------------------------------------------------
# Relevance + topic tagging
# --------------------------------------------------------------------------
# Mental health: students' and school employees' mental and behavioral health, school counselors,
# psychologists and social workers, suicide prevention, crisis care and mental health coverage.
MENTAL_HEALTH = (r"mental (health|illness|wellness)|behavioral health|emotional (health|wellness|well-?being)|"
                 r"social[- ]emotional|suicid|\b988\b|crisis (line|lifeline|response|intervention|stabilization|services)|"
                 r"psychiatr|psycholog|school counsel|counseling services|guidance counsel|social work|"
                 r"substance use|trauma-(informed|responsive)|childhood trauma|anxiety|depression|eating disorder|"
                 r"self-harm|well-?being|employee assistance program")
# Immigration: ICE and immigration enforcement, deportation and detention, visas (including the J-1 and
# H-1B visas many teachers hold and student visas), DACA, asylum, refugees, TPS and immigrant rights.
# "ICE" is matched in capitals only, so "ice" (rinks, weather) doesn't count.
IMMIGRATION = (r"immigra|(?-i:\bICE\b)|customs enforcement|deport|detention center|detainer|civil arrest|"
               r"\bvisas?\b|H-1B|H-2[AB]|\bJ-1\b|\bF-1\b|work authorization|green card|"
               r"\bDACA\b|deferred action|dreamers?\b|undocumented|noncitizen|non-citizen|\baliens?\b|"
               r"asylum|refugee|temporary protected status|(?-i:\bTPS\b)|sanctuary|TRUST Act|Way Forward Act|"
               r"birthright citizenship|citizenship status|immigration status|border patrol|customs and border protection|"
               r"sensitive locations|protected areas|American Dream and Promise|\bDream Act")
# Housing: homeless students (McKinney-Vento), affordable and public housing, rent, eviction and tenants,
# housing for teachers and school staff, and college student housing.
HOUSING = (r"housing|homeless|unhoused|McKinney|unaccompanied youth|evict|\btenants?\b|landlord|\brent(s|al|ers?)?\b|"
           r"emergency shelter|homeless shelter|doubled[- ]up|section 8|housing choice voucher|foreclos|utility shut-?off|"
           r"residence hall|dormitor")
PUBLIC_UNIONS = (
    r"Illinois Public Labor Relations|Illinois Educational Labor Relations|Educational Labor Relations|Public Labor Relations|"
    r"Freedom to Negotiate|Public Service Freedom|Federal Service Labor|official time|union time|\bJanus\b|right[- ]to[- ]work|"
    r"(public (employee|employer|sector|servant|service worker)s?|state employees?|federal (employee|workforce|worker)s?|government (employee|worker)s?|"
    r"educational employees?|school (district )?(employee|staff)s?|teachers?|civil service|municipal employees?|public universit\w*|public school)"
    r"[^.;]{0,160}?(unions?\b|collective(ly)? bargain|bargaining|labor organizations?|exclusive (bargaining )?representative|union dues|\bdues\b|\bstrikes?\b|right to organize)|"
    r"(unions?\b|collective(ly)? bargain|bargaining|labor organizations?|exclusive (bargaining )?representative|union dues|right to organize)"
    r"[^.;]{0,160}?(public (employee|employer|sector)s?|state employees?|federal (employee|workforce|worker)s?|government (employee|worker)s?|"
    r"educational employees?|school (district )?(employee|staff)s?|teachers?|civil service|municipal employees?|public universit\w*|public school)")
TOPICS = {
    "pensions": r"\bpensions?\b|retirement|annuit|tier 2|tier ii|teachers'? retirement|\bTRS\b|\bSURS\b|\bIMRF\b|\bCTPF\b|municipal retirement|state universities retirement|social security|windfall elimination|government pension offset",
    "public-unions": PUBLIC_UNIONS,
    "labor": r"collective bargaining|labor relations|\bunion|right to organize|freedom to negotiate|\bstrike|dues|bargain|prevailing wage|unemployment insurance|workers'? compensation",
    "pay": r"minimum (salary|wage|hourly)|salary|compensation|\bwages?\b|pay paraprofessional|teacher pay|living wage",
    "funding": r"evidence-based funding|school funding|school finance|\btitle i\b|appropriat|state board of education|property tax|school district.*(levy|tax|bond)|\bEBF\b|education funding|labor, health and human services, and education",
    "workforce": r"teacher|educator|licens|endorsement|evaluation|substitute|tenure|dismissal|reduction in force|principal|faculty|professional development|teacher shortage",
    "support-staff": r"paraprofessional|education support|support staff|\bPSRP|custodi|bus driver|school bus|transportation employee|food service|cafeteria|school nurse|social worker|counselor|psycholog|secretar|classroom assistant",
    "health-insurance": r"health insurance|health benefit|health plan|health care coverage|health coverage|accident and health|group health|group insurance|affordable care act|premium tax credit|\bTRIP\b|\bTHIS fund|teachers'? health insurance|teacher health insurance security|retiree health|college insurance program|\bCIP\b|state employees group insurance|prescription drug|pharmacy benefit|\bPBM|insulin|medicare|dental|vision care|mental health parity|cobra|out-of-pocket|deductible|copay|health savings|ins cd|insurance code|\bHMO\b",
    "medicaid": r"medicaid|medical assistance|all kids|children'?s health insurance|\bCHIP\b|family ?care",
    "nutrition": r"supplemental nutrition|\bSNAP\b|school meal|school lunch|school breakfast|child nutrition|free lunch|\bWIC\b|food insecurity|food assistance|hunger",
    "students": r"student|pupil|child(ren)?|youth|minor|school safety|bullying|discipline|mental health|chronic absen|homeless|immigra|english learner|attendance",
    "special-ed": r"special education|individuals with disabilities|\bIDEA\b|disabilit|504|individualized education|IEP\b|dyslexia",
    "mental-health": MENTAL_HEALTH,
    "immigration": IMMIGRATION,
    "housing": HOUSING,
    "higher-ed": r"higher education|community college|universit|college|student loan|\bpell\b|financial aid|monetary award|\bMAP grant|loan forgiveness|adjunct|non-tenure",
    "privatization": r"(?<!housing )(?<!choice )(?<!section 8 )(?<!rental )voucher|tax credit scholarship|scholarship tax credit|invest in kids|school choice|educational choice|charter school|education savings account|education freedom",
    "early-childhood": r"early childhood|preschool|pre-k|prekindergarten|head start|child care|childcare|early intervention",
    "federal-ed-dept": r"department of education|interagency agreement|less bureaucracy",
    "unemployment": r"unemployment|jobless|reasonable assurance|between (academic )?terms|layoff|laid off|reduction in force|labor dispute|striking|\bstrikers?\b|on strike|\bstrike benefits|lockout|locked out|work stoppage",
    "ai": r"artificial intelligence|\bA\.?I\.?\b|machine learning|generative|chatbot|large language model|algorithmic|automated decision|deepfake|digital replica",
    "ai-tech": r"cell ?phone|smartphone|social media|technology in schools|screen time|data privacy|student data|online personal protection|cybersecurity|internet safety|digital",
    "curriculum": r"curricul|literacy|reading|instruction|assessment|testing|graduation requirement|civics|history",
}
TOPIC_LABELS = {
    "pensions": "Pensions & retirement", "labor": "Union & bargaining rights",
    "public-unions": "Public sector unions", "pay": "Pay & wages",
    "funding": "School funding & budget", "workforce": "Educator workforce & licensure",
    "support-staff": "PSRPs & support staff", "health-insurance": "Health insurance",
    "medicaid": "Medicaid & children's health", "nutrition": "SNAP & school meals",
    "students": "Students & school safety", "special-ed": "Special education & disability",
    "mental-health": "Mental health",
    "immigration": "Immigration, ICE & visas",
    "housing": "Housing & homelessness",
    "higher-ed": "Higher education", "privatization": "Vouchers & privatization",
    "early-childhood": "Early childhood & child care", "federal-ed-dept": "U.S. Dept. of Education",
    "unemployment": "Unemployment benefits",
    "ai": "Artificial intelligence",
    "ai-tech": "Tech & student privacy", "curriculum": "Curriculum, literacy & testing",
}
GROUPS = {
    "teachers": {"pensions", "labor", "pay", "workforce", "health-insurance", "funding", "curriculum", "ai", "ai-tech", "special-ed", "mental-health", "immigration", "housing"},
    "psrps": {"support-staff", "pensions", "labor", "pay", "health-insurance", "unemployment", "mental-health", "immigration", "housing"},
    "students": {"students", "special-ed", "mental-health", "immigration", "housing", "nutrition", "medicaid", "funding", "privatization", "early-childhood", "curriculum", "ai", "ai-tech", "federal-ed-dept"},
    "higher-ed": {"higher-ed", "unemployment", "immigration", "housing"},
    "retirees": {"pensions", "health-insurance"},
}

# Mental health searches. A bill they find is kept only if it touches students, schools, school or
# public employees, health coverage or crisis care (MH_AFFECTS), so unrelated bills stay out.
IL_MH_QUERIES = ["mental health", "behavioral health", "suicide prevention", "school counselor",
                 "school social worker", "school psychologist"]
MH_AFFECTS = re.compile(r"school|student|pupil|child|youth|minor|adolescen|teen|young adult|teacher|educator|"
                        r"paraprofessional|employee|worker|workforce|college|universit|campus|insurance|health plan|"
                        r"coverage|medicaid|medical assistance|all kids|\b988\b|crisis|parity|community mental health|"
                        r"early childhood|early intervention|disabilit", re.I)
# Immigration searches: ICE, deportation, visas, immigrant students and families. Kept whole, since
# immigration enforcement and status affect students, their families and members.
IL_IMM_QUERIES = ["immigration", "Immigration and Customs Enforcement", "immigrant", "undocumented",
                  "TRUST Act", "visa", "noncitizen"]
# Housing searches. A bill they find is kept only if it touches students, families, schools, school or
# college staff, homelessness or renters (HOUSING_AFFECTS) and isn't only about real estate licensing,
# condos or lenders (HOUSING_SKIP).
IL_HOUSING_QUERIES = ["homeless", "housing", "affordable housing", "eviction", "landlord", "McKinney-Vento"]
HOUSING_AFFECTS = re.compile(r"school|student|pupil|child|youth|minor|famil|homeless|unaccompanied|teacher|educator|"
                             r"employee|workforce housing|college|universit|campus|affordable|evict|tenant|\brent|"
                             r"low-income|public housing|shelter", re.I)
HOUSING_SKIP = re.compile(r"real estate (license|broker)|condominium|homeowners'? association|common interest community|"
                          r"mortgage (lender|licens|broker)|appraiser|timeshare", re.I)
NEW_QUERIES = IL_MH_QUERIES + IL_IMM_QUERIES + IL_HOUSING_QUERIES
# The first time a search is added it looks back over the whole session (newest bills first, up to
# this many pages) instead of only bills updated since the last run.
IL_NEW_QUERY_PAGES = int(os.environ.get("IL_NEW_QUERY_PAGES", "10"))

# Illinois: Open States full-text queries (title + synopsis). Kept specific to
# keep noise down; tagging below decides topics.
IL_QUERIES = [
    "School Code", "Illinois Pension Code", "Teachers' Retirement", "Tier 2",
    "Illinois Municipal Retirement", "State Universities Retirement",
    "Educational Labor Relations", "State Board of Education", "Evidence-Based Funding",
    "school district", "paraprofessional", "educator license", "teacher", "student",
    "community college", "Board of Higher Education", "public university",
    "Monetary Award Program", "Medicaid", "Supplemental Nutrition Assistance",
    "school meal", "All Kids", "child care", "early childhood", "collective bargaining",
    "special education", "school bus", "scholarship tax credit", "artificial intelligence",
    "State Employees Group Insurance", "Teachers' Retirement Insurance",
    "Teacher Health Insurance Security", "College Insurance Program", "group health insurance",
    "health insurance", "prescription drug", "pharmacy benefit manager", "retiree health",
    "elementary and secondary education", "appropriations relating to", "Illinois Community College Board",
    "Unemployment Insurance Act", "unemployment benefits", "labor dispute", "striking workers", "lockout",
] + IL_MH_QUERIES + IL_IMM_QUERIES + IL_HOUSING_QUERIES
# Pension bills only count if they touch an education system.
IL_PENSION_ED = re.compile(r"article (7|15|16|17)\b|teachers'? retirement|state universities|municipal retirement|\bIMRF\b|tier 2|all (5|five) state|five state-funded|each retirement system|chicago teachers|\bTRS\b|\bSURS\b|\bCTPF\b", re.I)

# Federal: title patterns that make a bill relevant.
US_TITLE = re.compile(
    r"\bschool|teacher|educator|\bstudent|paraprofessional|education|\bpupil|"
    r"head start|child care|childcare|early childhood|pre-?k\b|"
    r"child nutrition|school (meal|lunch|breakfast)|supplemental nutrition|\bSNAP\b|food security|"
    r"medicaid|children'?s health insurance|\bCHIP\b|premium tax credit|affordable care act|"
    r"collective bargaining|right to organize|freedom to negotiate|\bunion|labor relations|"
    r"social security fairness|windfall elimination|government pension offset|public pension|"
    r"\bpell\b|student loan|loan forgiveness|higher education|college|universit|"
    r"individuals with disabilities|\bIDEA\b|voucher|school choice|educational choice|"
    r"labor, health and human services|department of education|less bureaucracy|"
    r"health insurance|health coverage|health benefits|prescription drug|pharmacy benefit|medicare|"
    r"employer-sponsored|group health plan|health savings|retiree health|out-of-pocket|"
    r"artificial intelligence|\bA\.I\.|machine learning|"
    r"unemployment (insurance|compensation|benefits)|striking workers|\bstrikers?\b|labor dispute|lockout|work stoppage", re.I)
US_TYPES = {"HR", "S", "HJRES", "SJRES"}
# Federal mental health bills: kept when the title ties them to young people, schools, workers,
# coverage or crisis care. Bills only about veterans or the military are left out.
US_MH = re.compile(r"(mental|behavioral) health|suicide|\b988\b|substance use disorder|eating disorder", re.I)
US_MH_AFFECTS = re.compile(r"youth|child|kid|adolescent|teen|young|student|school|campus|college|educator|teacher|"
                           r"worker|employee|workplace|workforce|parity|coverage|insurance|medicaid|medicare|access|"
                           r"crisis|988|lifeline|community|famil|parent|social media|online", re.I)
US_MH_EXCLUDE = re.compile(r"veteran|armed forces|military|servicemember|service member|national guard|\bVA\b|"
                           r"department of defense|first responder|law enforcement|police|incarcerat|prison", re.I)
# Bump when the federal relevance rules change: the next run then rescans the whole Congress once.
# Federal immigration bills: ICE, deportation, visas, DACA, asylum, refugees, TPS. Private relief bills
# for one named person and bills only about drug cartels, tariffs or trade are left out.
US_IMM = re.compile(IMMIGRATION, re.I)
US_IMM_EXCLUDE = re.compile(r"^for the relief of|fentanyl|cartel|tariff|customs dut|counterfeit|export control", re.I)
# Federal housing bills: homelessness, affordable and public housing, rent, eviction, teacher housing.
# Mortgage, appraisal, flood insurance and veterans' or military housing bills are left out unless the
# title mentions teachers, educators or schools.
US_HOUSING = re.compile(r"housing|homeless|McKinney|evict|\btenants?\b|\brent(al|ers?)?\b|section 8|"
                        r"unaccompanied youth|foreclos", re.I)
US_HOUSING_EXCLUDE = re.compile(r"^for the relief of|mortgage|apprais|flood insurance|\bFHA\b|federal home loan|"
                                r"real estate|veteran|military|servicemember|armed forces|tribal|insurance", re.I)
US_HOUSING_EDU = re.compile(r"teacher|educator|school|student|college|child|youth|famil", re.I)
US_RELEVANCE_VERSION = "2026-12-mental-health-immigration-housing"


def us_relevant(title):
    if US_TITLE.search(title or ""):
        return True
    if US_IMM.search(title or "") and not US_IMM_EXCLUDE.search(title or ""):
        return True
    if US_HOUSING.search(title or "") and (US_HOUSING_EDU.search(title or "") or not US_HOUSING_EXCLUDE.search(title or "")):
        return True
    return bool(US_MH.search(title or "") and US_MH_AFFECTS.search(title or "")
                and not US_MH_EXCLUDE.search(title or ""))

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get_json(url, headers=None, sleep=0.0, tries=4):
    for attempt in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": "il-ed-bill-tracker", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            if sleep:
                time.sleep(sleep)
            return data
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                wait = 65 if e.code == 429 else 10 * (attempt + 1)
                log(f"  HTTP {e.code}; waiting {wait}s")
                time.sleep(wait)
                continue
            log(f"  HTTP {e.code} for {url.split('api_key')[0]}")
            return None
        except Exception as e:  # network hiccup
            if attempt < tries - 1:
                time.sleep(10)
                continue
            log(f"  error {e} for {url.split('api_key')[0]}")
            return None


def get_text(url, sleep=0.3):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "il-ed-bill-tracker"})
        with urllib.request.urlopen(req, timeout=60) as r:
            t = r.read().decode("utf-8", "replace")
        time.sleep(sleep)
        return t
    except Exception as e:
        log(f"  could not fetch {url}: {e}")
        return None


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def short_summary(text, limit=360):
    """First useful sentences of a synopsis/CRS summary, skipping boilerplate."""
    text = strip_html(text)
    if not text:
        return ""
    sents = re.split(r"(?<=[.;])\s+(?=[A-Z(])", text)
    boiler = re.compile(r"^(Amends the|Effective (immediately|January|July)|Makes conforming|Makes technical|Contains a severability|This bill may be cited|Introduced in|Reported to|Passed )", re.I)
    keep = [s for s in sents if not boiler.match(s)] or sents
    out = ""
    for s in keep:
        if len(out) + len(s) > limit and out:
            break
        out = (out + " " + s).strip()
    if len(out) > limit + 80:
        out = out[:limit].rsplit(" ", 1)[0] + "…"
    return out


def tag_topics(text):
    return [k for k, pat in TOPICS.items() if re.search(pat, text or "", re.I)]


def topics_with_synopsis(b):
    """Topics from the title plus the opening of the real synopsis (and of a rewriting amendment)."""
    syn = (b.get("summary") or "")[:450]
    am = (b.get("synopsis_amended") or {}).get("text") or ""
    txt = f"{b.get('title', '')} {b.get('official_title', '')} {syn} {am[:450]}"
    # the broad title patterns (students, workforce, pay...) misfire on long synopses, so the synopsis
    # only adds topics whose patterns are specific
    precise = {"pensions", "public-unions", "labor", "health-insurance", "medicaid", "nutrition", "special-ed",
               "mental-health", "immigration", "housing", "higher-ed", "privatization", "early-childhood",
               "federal-ed-dept", "unemployment", "ai", "ai-tech"}
    tighter = {"pensions": r"Pension Code|retirement system|\bpensions?\b|\bTier 2\b|annuit|windfall elimination|government pension offset",
               "special-ed": r"special education|individualized education|\bIEP\b|Individuals with Disabilities Education|\b504 plan",
               "housing": r"affordable housing|homeless|housing (authority|assistance|voucher|development)|multifamily|rental housing|tenant|landlord|evict",
               "labor": r"collective bargaining|labor relations|\bunions?\b|labor organization|right to organize|\bstrikes?\b|union dues|exclusive representative"}
    found = {t for t in tag_topics(txt) if t in precise and t not in tighter} | {t for t, pat in tighter.items() if re.search(pat, txt, re.I)}
    have = set(b.get("topics") or []) | found
    return [t for t in TOPICS if t in have] + [t for t in (b.get("topics") or []) if t not in TOPICS]


SECTORS = {
    "prek12": r"school code|sch cd|\bsch[- ]|\bsch ed\b|\beduc?[- ]|\bed-|kindergarten|student teach|school district|\bschools?\b|elementary|secondary|\bK-12\b|pre-?k|prekindergarten|preschool|early childhood|head start|state board of education|\bISBE\b|evidence-based funding|\btitle i\b|school (meal|lunch|breakfast)|paraprofessional|teacher|pupil|special education|individuals with disabilities|charter|voucher|scholarship tax credit|educational choice|invest in kids|chicago public schools|board of education|teachers'? retirement|\bTRS\b|\bCTPF\b|article 1[67]\b|chicago teachers|school bus|educator licens",
    "cc": r"community college|career and technical|perkins|adult education|cmnty col|comm coll|\bICCB\b|junior college|public community college act|state universities retirement|\bSURS\b|article 15\b|college insurance program",
    "higher-ed": r"higher education|higher ed|universit|\buni[- ]|\bst uni\b|\bwiu\b|\bsiu\b|student aid|direct admission|\bUNIV\b|board of higher education|state universities retirement|\bSURS\b|article 15\b|monetary award|\bMAP grant|student loan|\bpell\b|financial aid|loan forgiveness|postsecondary|\bcollege",
    "public-employees": r"pension code|pen cd|work comp|unemployment ins|wage payment|workplace|employment|employee|occupational safety|personnel cd|civil service|leave act|minimum wage|public employee|state employee|public service|public sector|labor relations|collective bargaining|freedom to negotiate|municipal retirement|\bIMRF\b|group insurance|tier 2|tier ii|retirement system|government pension offset|windfall elimination|social security fairness|\bpensions?\b",
}
SECTOR_LABELS = {"prek12": "Pre-K–12", "cc": "Community colleges", "higher-ed": "Universities & higher ed",
                 "public-employees": "Illinois public employees"}


def sectors_for(text, level):
    out = [k for k, pat in SECTORS.items() if re.search(pat, text or "", re.I)]
    if re.search(r"tier 2|tier ii|all (5|five) (state[- ]funded )?(retirement )?systems|each retirement system", text or "", re.I):
        out = list(dict.fromkeys(out + ["prek12", "cc", "higher-ed", "public-employees"]))
    if level == "US" and "public-employees" in out and not re.search(r"public|state|government|pension|social security", text or "", re.I):
        out.remove("public-employees")
    return [k for k in SECTORS if k in out]


def groups_for(topics):
    t = set(topics)
    return [g for g, s in GROUPS.items() if t & s]


STATUS_RANK = {"introduced": 1, "committee": 2, "passed-one": 3, "passed-both": 4,
               "to-executive": 5, "vetoed": 5, "law": 6}
STATUS_LABEL = {"introduced": "Introduced", "committee": "In committee", "passed-one": "Passed one chamber",
                "passed-both": "Passed both chambers", "to-executive": "Sent to governor/president",
                "vetoed": "Vetoed", "law": "Became law", "dead": "Did not pass"}


def tally(text):
    """'Do Pass Education; 014-000-000' -> (14, 0, 0)"""
    m = re.search(r"(\d{1,3})-(\d{1,3})-(\d{1,3})\s*$", text.strip())
    if m:
        return tuple(int(x) for x in m.groups())
    m = re.search(r"Yeas and Nays:\s*(\d+)\s*-\s*(\d+)", text)
    if m:
        return (int(m.group(1)), int(m.group(2)), 0)
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*\(Roll", text)
    if m:
        return (int(m.group(1)), int(m.group(2)), 0)
    return None


# --------------------------------------------------------------------------
# Illinois (Open States)
# --------------------------------------------------------------------------
def os_get(path, params):
    q = urllib.parse.urlencode(params, doseq=True)
    return get_json(f"https://v3.openstates.org{path}?{q}", headers={"X-API-KEY": OS_KEY}, sleep=OS_SLEEP)


def il_current_session():
    d = os_get("/jurisdictions/ocd-jurisdiction/country:us/state:il/government",
               {"include": "legislative_sessions"})
    sessions = [s for s in (d or {}).get("legislative_sessions", []) if s.get("classification") == "primary"]
    if not sessions:
        return "104th"
    sessions.sort(key=lambda s: s.get("start_date") or "")
    cur = sessions[-1]
    # A new General Assembly is created in Open States shortly before it convenes.
    if cur.get("start_date") and cur["start_date"] > TODAY and len(sessions) > 1:
        cur = sessions[-2]
    return cur["identifier"]


def il_bill_url(session_num, identifier):
    typ, num = identifier.replace(" ", "")[:2], re.sub(r"\D", "", identifier)
    return f"https://ilga.gov/ftp/legislation/{session_num}/BillStatus/HTML/{session_num}00{typ}{int(num):04d}.html"


def il_status(actions):
    status, law, law_date, vetoed = "introduced", None, None, False
    passed = set()
    for a in actions:
        d = a.get("description", "")
        cls = a.get("classification") or []
        chamber = (a.get("organization") or {}).get("classification")
        if re.search(r"Assigned to|Referred to .*Committee|Do Pass|Committee Amendment", d, re.I) and status == "introduced":
            status = "committee"
        if "passage" in cls or re.search(r"Third Reading - (Short Debate - )?Passed", d, re.I):
            if chamber in ("upper", "lower"):
                passed.add(chamber)
        if re.search(r"Passed Both Houses", d, re.I):
            passed |= {"upper", "lower"}
        if re.search(r"Sent to the Governor", d, re.I):
            status = "to-executive"
        if re.search(r"Total Veto|Amendatory Veto|Item/Reduction Veto", d, re.I) or "executive-veto" in cls:
            vetoed = True
        if re.search(r"Override.*Passed|Bill Becomes Law|Total Veto Stands", d, re.I) and "Override" in d:
            vetoed = False
        m = re.search(r"Public Act[ .]*(\d{2,3}-\d{3,4})", d)
        if m:
            law, law_date = "P.A. " + m.group(1), a.get("date", "")[:10]
    if law:
        return "law", law, law_date
    if vetoed:
        return "vetoed", None, None
    if status == "to-executive":
        return status, None, None
    if len(passed) == 2:
        return "passed-both", None, None
    if passed:
        return "passed-one", None, None
    return status, None, None


def il_passed(actions):
    out = set()
    for a in actions:
        d, org = a.get("description", ""), (a.get("organization") or {}).get("classification")
        if "passage" in (a.get("classification") or []) or re.search(r"Third Reading - (Short Debate - )?Passed", d, re.I):
            out.add({"upper": "Senate", "lower": "House"}.get(org, ""))
        if re.search(r"Passed Both Houses", d, re.I):
            out |= {"House", "Senate"}
    out.discard("")
    return sorted(out)


def il_versions(b):
    """Official bill text versions (introduced, engrossed, enrolled, amendments) as [{label, url}]."""
    out = []
    for v in b.get("versions", []) or []:
        links = v.get("links") or []
        link = next((l for l in links if "html" in (l.get("media_type") or "")), None) or (links[0] if links else None)
        if link and link.get("url"):
            out.append({"label": v.get("note") or "Bill text", "url": link["url"], "date": (v.get("date") or "")[:10]})
    return out


def il_normalize(b, session):
    ident = b["identifier"].replace(" ", "")
    session_num = re.sub(r"\D", "", session)
    bid = f"IL-{session_num}-{ident}"
    abstracts = " ".join(a.get("abstract", "") for a in b.get("abstracts", []))
    title = b.get("title", "")
    actions = sorted(b.get("actions", []), key=lambda a: (a.get("date") or "", a.get("order", 0)))
    status, law, law_date = il_status(actions)
    passed = il_passed(actions)
    sponsors = [{"name": s.get("name"), "primary": bool(s.get("primary")),
                 "role": s.get("classification", "")} for s in b.get("sponsorships", [])]
    chamber = "IL Senate" if ident.startswith("S") else "IL House"
    votes = []
    for v in b.get("votes", []) or []:
        org = v.get("organization") or {}
        members = {}
        for mv in v.get("votes", []):
            members.setdefault(mv.get("option", "other"), []).append(mv.get("voter_name"))
        counts = {c["option"]: c["value"] for c in v.get("counts", [])}
        votes.append({
            "date": (v.get("start_date") or "")[:10], "body": org.get("name") or chamber,
            "committee": org.get("classification") == "committee",
            "motion": v.get("motion_text", ""), "result": v.get("result", ""),
            "yes": counts.get("yes", len(members.get("yes", []))),
            "no": counts.get("no", len(members.get("no", []))),
            "other": sum(val for k, val in counts.items() if k not in ("yes", "no")),
            "members": members, "source": "Open States / ILGA",
        })
    # Committee & floor tallies that appear only as text in ILGA actions
    seen = {(x["date"], x["yes"], x["no"]) for x in votes}
    for a in actions:
        t = tally(a.get("description", ""))
        if not t:
            continue
        d = a.get("date", "")[:10]
        if (d, t[0], t[1]) in seen:
            continue
        desc = a["description"]
        org = (a.get("organization") or {}).get("classification")
        is_cmte = bool(re.search(r"Do Pass|Committee|Recommend", desc, re.I))
        votes.append({
            "date": d, "body": f"IL {'Senate' if org == 'upper' else 'House'} {'committee' if is_cmte else 'floor'}",
            "committee": is_cmte, "motion": re.sub(r"[;\s]*\d{1,3}-\d{1,3}-\d{1,3}\s*$", "", desc), "result": "pass" if re.search(r"Do Pass|Passed|Adopted|Concur", desc, re.I) else "",
            "yes": t[0], "no": t[1], "other": t[2], "members": {},
            "chamber": "IL Senate" if org == "upper" else "IL House" if org == "lower" else "",
            "source": "ILGA action history (tally only)",
        })
    votes.sort(key=lambda x: x["date"])
    text = f"{title} {abstracts}"
    index = {
        "id": bid, "level": "IL", "chamber": chamber, "session": session, "number": b["identifier"],
        "title": title.title() if title.isupper() else title,
        "summary": short_summary(abstracts) or title,
        "short_title": title.isupper(),
        "url": il_bill_url(session_num, b["identifier"]),
        "introduced": (b.get("first_action_date") or (actions[0]["date"] if actions else ""))[:10],
        "last_action": (b.get("latest_action_description") or ""), "last_action_date": (b.get("latest_action_date") or "")[:10],
        "status": status, "law": law, "law_date": law_date, "passed": passed,
        "sponsor": next((s["name"] for s in sponsors if s["primary"]), sponsors[0]["name"] if sponsors else ""),
        "sponsor_count": len(sponsors),
        "cosponsors": ", ".join(s["name"] for s in sponsors if not s["primary"])[:1500],
        "vote_count": len(votes), "committee_votes": sum(1 for v in votes if v["committee"]),
        "topics": tag_topics(text),
        "text": il_versions(b),
    }
    detail = {"id": bid, "actions": [{"date": a.get("date", "")[:10], "text": a.get("description", ""),
                                      "chamber": {"upper": "Senate", "lower": "House"}.get((a.get("organization") or {}).get("classification"), "")}
                                     for a in actions],
              "sponsors": sponsors, "votes": votes}
    return index, detail, text


def il_relevant(text, title):
    if re.search(r"Insurance Code", text, re.I) and not re.search(r"School Code|Pension Code|Higher Education", text, re.I):
        return bool(re.search(r"health|accident|group|prescription|pharmac|medical|dental|vision|mental", text, re.I))
    if re.search(r"-TECH$|TECHNICAL", title or "") and not re.search(r"Amendment No|Passed", text):
        return False
    if re.search(r"Pension Code", text, re.I) and not re.search(r"School Code|Higher Education", text, re.I):
        return bool(IL_PENSION_ED.search(text))
    return True


IL_QUERIES_RUN = set()  # searches that finished this run (saved in meta so new ones backfill once)


def fetch_illinois(prev_meta):
    if not OS_KEY:
        log("OPENSTATES_API_KEY not set - skipping Illinois")
        return {}, {}, None
    session = il_current_session()
    log(f"Illinois session: {session}")
    last_run = (prev_meta.get("il_last_run") or {}).get(session)
    done = set((prev_meta.get("il_queries_run") or {}).get(session) or [])
    if last_run and not done:  # runs before this list existed already covered the original searches
        done = {q for q in IL_QUERIES if q not in NEW_QUERIES}
    out_i, out_d = {}, {}
    for q in IL_QUERIES:
        since = last_run if q in done else None
        max_pages = OS_MAX_PAGES_PER_QUERY if (since or not last_run) else min(OS_MAX_PAGES_PER_QUERY, IL_NEW_QUERY_PAGES)
        if not since and last_run:
            log(f"  new search '{q}': looking back over the whole session (up to {max_pages} pages)")
        page = 1
        while page <= max_pages:
            params = {"jurisdiction": "il", "session": session, "q": q, "classification": "bill",
                      "page": page, "per_page": 20, "sort": "latest_action_desc",
                      "include": ["abstracts", "actions", "sponsorships", "votes", "versions"]}
            if since:
                params["updated_since"] = since
            d = os_get("/bills", params)
            if not d:
                break
            for b in d.get("results", []):
                idx, det, text = il_normalize(b, session)
                if q in IL_MH_QUERIES and idx["id"] not in out_i and not MH_AFFECTS.search(text):
                    continue
                if q in IL_HOUSING_QUERIES and idx["id"] not in out_i and (
                        not HOUSING_AFFECTS.search(text) or HOUSING_SKIP.search(text)):
                    continue
                if il_relevant(text, b.get("title", "")):
                    out_i[idx["id"]], out_d[idx["id"]] = idx, det
            maxp = (d.get("pagination") or {}).get("max_page", 1)
            log(f"  IL '{q}' page {page}/{maxp} ({len(out_i)} kept)")
            if page >= maxp:
                break
            page += 1
        IL_QUERIES_RUN.add(q)
    return out_i, out_d, session


# --------------------------------------------------------------------------
# Federal (Congress.gov + roll-call XML)
# --------------------------------------------------------------------------
def cg(path, **params):
    params.update({"format": "json", "api_key": CG_KEY})
    return get_json(f"https://api.congress.gov/v3{path}?{urllib.parse.urlencode(params)}", sleep=CG_SLEEP)


CG_TYPE_PATH = {"HR": "house-bill", "S": "senate-bill", "HJRES": "house-joint-resolution",
                "SJRES": "senate-joint-resolution", "HRES": "house-resolution", "SRES": "senate-resolution",
                "HCONRES": "house-concurrent-resolution", "SCONRES": "senate-concurrent-resolution"}
NUM_PREFIX = {"HR": "H.R.", "S": "S.", "HJRES": "H.J.Res.", "SJRES": "S.J.Res.", "HRES": "H.Res.",
              "SRES": "S.Res.", "HCONRES": "H.Con.Res.", "SCONRES": "S.Con.Res."}


def us_status(actions, laws):
    if laws:
        return "law"
    st, passed = "introduced", set()
    for a in actions:
        t = a.get("text", "")
        if re.search(r"Became Public Law|Signed by President", t):
            return "law"
        if re.search(r"Vetoed by President|Pocket Vetoed", t):
            st = "vetoed"
        if re.search(r"Presented to President", t) and st != "vetoed":
            st = "to-executive"
        if re.search(r"Referred to|Committee|Subcommittee", t) and st == "introduced":
            st = "committee"
        if re.search(r"Passed House|On passage Passed|On motion to suspend the rules and pass the bill.*Agreed", t, re.I):
            passed.add("House")
        if re.search(r"Passed Senate|Passed/agreed to in Senate", t, re.I):
            passed.add("Senate")
    if st in ("vetoed", "to-executive"):
        return st
    if len(passed) == 2:
        return "passed-both"
    if passed:
        return "passed-one"
    return st


def parse_house_roll(xml_text):
    root = ET.fromstring(xml_text)
    meta = root.find("vote-metadata")
    members = {}
    for rv in root.iter("recorded-vote"):
        leg = rv.find("legislator")
        vote = (rv.findtext("vote") or "").strip()
        key = {"Yea": "yes", "Aye": "yes", "Nay": "no", "No": "no"}.get(vote, "other")
        members.setdefault(key, []).append(f"{leg.text} ({leg.get('party')}-{leg.get('state')})")
    return {
        "motion": meta.findtext("vote-question", ""), "result": meta.findtext("vote-result", ""),
        "yes": len(members.get("yes", [])), "no": len(members.get("no", [])),
        "other": len(members.get("other", [])), "members": members,
    }


def parse_senate_roll(xml_text):
    root = ET.fromstring(xml_text)
    members = {}
    for m in root.iter("member"):
        vote = (m.findtext("vote_cast") or "").strip()
        key = {"Yea": "yes", "Nay": "no", "Guilty": "yes", "Not Guilty": "no"}.get(vote, "other")
        members.setdefault(key, []).append(f"{m.findtext('first_name')} {m.findtext('last_name')} ({m.findtext('party')}-{m.findtext('state')})")
    return {
        "motion": root.findtext("vote_question_text", "") or root.findtext("question", ""),
        "result": root.findtext("vote_result_text", "") or root.findtext("vote_result", ""),
        "yes": len(members.get("yes", [])), "no": len(members.get("no", [])),
        "other": len(members.get("other", [])), "members": members,
    }


def fed_detail(congress, typ, num, list_item):
    p = f"/bill/{congress}/{typ.lower()}/{num}"
    d = (cg(p) or {}).get("bill") or {}
    acts = (cg(p + "/actions", limit=250) or {}).get("actions", [])
    acts = sorted(acts, key=lambda a: (a.get("actionDate", ""), a.get("actionTime", "")))
    sums = (cg(p + "/summaries") or {}).get("summaries", [])
    cos = (cg(p + "/cosponsors", limit=250) or {}).get("cosponsors", []) if d.get("cosponsors", {}).get("count") else []
    sponsors = [{"name": f"{s.get('fullName')}", "primary": True, "role": "sponsor"} for s in d.get("sponsors", [])]
    sponsors += [{"name": f"{c.get('fullName')}", "primary": False, "role": "cosponsor",
                  "date": c.get("sponsorshipDate", ""), "original": c.get("isOriginalCosponsor", False)} for c in cos]
    votes, seen_rolls = [], set()
    for a in acts:
        for rv in a.get("recordedVotes", []) or []:
            url = rv.get("url")
            if not url or url in seen_rolls:
                continue
            seen_rolls.add(url)
            x = get_text(url)
            try:
                parsed = (parse_house_roll if rv.get("chamber") == "House" else parse_senate_roll)(x) if x else None
            except ET.ParseError:
                parsed = None
            v = {"date": (rv.get("date") or a.get("actionDate", ""))[:10], "body": f"U.S. {rv.get('chamber')}",
                 "committee": False, "roll": rv.get("rollNumber"), "url": url, "source": "House Clerk / Senate roll call"}
            v.update(parsed or {"motion": a.get("text", ""), "result": "", "yes": 0, "no": 0, "other": 0, "members": {}})
            votes.append(v)
        t = a.get("text", "")
        if not a.get("recordedVotes") and (re.search(r"Ordered to be Reported|reported", t, re.I) and tally(t)):
            y, n, o = tally(t)
            votes.append({"date": a.get("actionDate", ""), "body": (a.get("committees") or [{}])[0].get("name", "Committee"),
                          "committee": True, "motion": t, "result": "reported", "yes": y, "no": n, "other": o,
                          "members": {}, "source": "Congress.gov action (tally only)"})
    summary = ""
    if sums:
        sums.sort(key=lambda s: s.get("updateDate", ""))
        summary = short_summary(sums[-1].get("text", ""), 380)
    title = d.get("title") or list_item.get("title", "")
    laws = d.get("laws") or []
    status = us_status([{"text": a.get("text", "")} for a in acts], laws)
    passed = sorted({"House" for a in acts if re.search(r"Passed House|On passage Passed|suspend the rules and pass the bill.*Agreed", a.get("text", ""), re.I)} |
                    {"Senate" for a in acts if re.search(r"Passed Senate|Passed/agreed to in Senate", a.get("text", ""), re.I)})
    law = law_date = None
    if laws:
        law = f"Public Law {laws[0].get('number')}"
        law_date = next((a.get("actionDate") for a in acts if re.search(r"Became Public Law|Signed by President", a.get("text", ""))), None)
    bid = f"US-{congress}-{typ.upper()}{num}"
    chamber = "U.S. House" if typ.upper().startswith("H") else "U.S. Senate"
    la = d.get("latestAction") or list_item.get("latestAction") or {}
    text = f"{title} {summary} {(d.get('policyArea') or {}).get('name', '')}"
    index = {
        "id": bid, "level": "US", "chamber": chamber, "session": f"{congress}th Congress",
        "number": f"{NUM_PREFIX.get(typ.upper(), typ)} {num}", "title": title,
        "summary": summary or "Congressional Research Service summary not yet available.",
        "url": f"https://www.congress.gov/bill/{congress}th-congress/{CG_TYPE_PATH.get(typ.upper(), 'house-bill')}/{num}",
        "text": [{"label": "Bill text (all versions)", "url": f"https://www.congress.gov/bill/{congress}th-congress/{CG_TYPE_PATH.get(typ.upper(), 'house-bill')}/{num}/text"}],
        "introduced": d.get("introducedDate", ""), "last_action": la.get("text", ""), "last_action_date": la.get("actionDate", ""),
        "status": status, "law": law, "law_date": law_date, "passed": passed,
        "sponsor": sponsors[0]["name"] if sponsors else "", "sponsor_count": len(sponsors),
        "cosponsors": ", ".join(s["name"] for s in sponsors[1:])[:1500],
        "vote_count": len(votes), "committee_votes": sum(1 for v in votes if v["committee"]),
        "topics": tag_topics(text), "update_date": list_item.get("updateDate", ""),
        "policy_area": (d.get("policyArea") or {}).get("name", ""),
    }
    detail = {"id": bid, "actions": [{"date": a.get("actionDate", ""), "text": a.get("text", ""),
                                      "chamber": "House" if "House" in (a.get("sourceSystem") or {}).get("name", "") else
                                      "Senate" if "Senate" in (a.get("sourceSystem") or {}).get("name", "") else ""} for a in acts],
              "sponsors": sponsors, "votes": votes}
    return index, detail


def fetch_federal(prev_bills, prev_meta, extra_ids):
    if not CG_KEY:
        log("CONGRESS_API_KEY not set - skipping Congress")
        return {}, {}, None
    cur = (cg("/congress/current") or {}).get("congress", {})
    congress = cur.get("number") or 119
    log(f"Congress: {congress}")
    since = (prev_meta.get("us_last_run") or {}).get(str(congress))
    if prev_meta.get("us_relevance_version") != US_RELEVANCE_VERSION:
        log("  federal relevance rules changed: rescanning the whole Congress once")
        since = None
    candidates, offset = [], 0
    while True:
        params = {"limit": 250, "offset": offset, "sort": "updateDate+desc"}
        if since:
            params["fromDateTime"] = since
        d = cg(f"/bill/{congress}", **params)
        if not d:
            break
        bills = d.get("bills", [])
        for b in bills:
            bid = f"US-{congress}-{b['type']}{b['number']}"
            if bid in extra_ids or (b.get("type") in US_TYPES and us_relevant(b.get("title", ""))):
                old = prev_bills.get(bid)
                if old and old.get("update_date") == b.get("updateDate"):
                    continue
                candidates.append(b)
        log(f"  Congress list offset {offset}: {len(candidates)} candidates")
        if not (d.get("pagination") or {}).get("next") or not bills:
            break
        offset += 250
    # make sure curated federal bills are always refreshed
    have = {f"US-{congress}-{b['type']}{b['number']}" for b in candidates}
    for bid in extra_ids:
        m = re.match(rf"US-{congress}-([A-Z]+)(\d+)$", bid)
        if m and bid not in have:
            candidates.append({"type": m.group(1), "number": m.group(2)})
    out_i, out_d = {}, {}
    for n, b in enumerate(candidates[:CG_MAX_DETAIL]):
        try:
            idx, det = fed_detail(congress, b["type"], b["number"], b)
        except Exception as e:  # keep going on one bad bill
            log(f"  failed {b.get('type')}{b.get('number')}: {e}")
            continue
        out_i[idx["id"]], out_d[idx["id"]] = idx, det
        if n % 50 == 0:
            log(f"  federal detail {n}/{min(len(candidates), CG_MAX_DETAIL)}")
    complete = len(candidates) <= CG_MAX_DETAIL
    return out_i, out_d, (congress, complete)


# --------------------------------------------------------------------------
# Kyle's legislator map (iwukyle1/il-school-legislators): IFT witness slips,
# roll calls and watched bills. Used so every bill IFT took a position on is
# tracked here even before Open States returns it.
# --------------------------------------------------------------------------
LEG_URL = os.environ.get("LEG_URL", "https://iwukyle1.github.io/il-school-legislators/").rstrip("/") + "/"
LEG_DIR = os.environ.get("LEG_DIR", "")


def leg_load(name):
    if LEG_DIR:
        return load(os.path.join(LEG_DIR, "data", name), None)
    return get_json(LEG_URL + "data/" + name)


def legmap_bills(current_ga):
    """Minimal entries for current-GA bills that have IFT slips or are on the watch list."""
    slips = (leg_load("slips.json") or {}).get("b", {})
    votes = leg_load("votes.json") or {}
    watch = (leg_load("watch_status.json") or {}).get("b", [])
    gaid = current_ga - 86
    titles, events = {}, {}
    for i, b in enumerate(votes.get("b", [])):
        m = re.search(r"GA=(\d+)", b[2])
        if m and int(m.group(1)) == current_ga:
            titles[b[0].replace(" ", "")] = (b[1], i)
    for e in votes.get("e", []):
        events.setdefault(e[0], []).append(e)
    out = {}
    wanted = {k.split("-", 1)[1].replace("-", "") for k, v in slips.items() if k.startswith(f"{gaid}-") and any(x[0] == "I" for x in v)}
    wanted |= {w["bill"].replace(" ", "") for w in watch if w.get("ga") == current_ga}
    wmap = {w["bill"].replace(" ", ""): w for w in watch if w.get("ga") == current_ga}
    for num in sorted(wanted):
        typ = re.match(r"[A-Z]+", num).group(0)
        if typ not in ("HB", "SB"):
            continue  # resolutions
        n = num[len(typ):]
        bid = f"IL-{current_ga}-{num}"
        t, bi = titles.get(num, (None, None))
        w = wmap.get(num)
        title = (w or {}).get("title") or t or ""
        status, last, lastd = "committee", "", ""
        passed = set()
        for e in events.get(bi, []) if bi is not None else []:
            if not e[4] and "Third Reading" in e[2] and e[5]:
                passed.add(e[3])
            lastd, last = e[1], f"{'Senate' if e[3] == 'S' else 'House'} {('committee (' + e[4] + ')') if e[4] else 'floor'}: {e[2]} {e[6]}-{e[7]}-{e[8]}"
        if len(passed) == 2:
            status = "passed-both"
        elif passed:
            status = "passed-one"
        law = None
        if w:
            if w.get("last"):
                lastd, last = w["last"][0], f"{w['last'][1]}: {w['last'][2]}"
            st = (w.get("stage") or "").lower()
            if "public act" in st or w.get("pa"):
                status, law = "law", w.get("pa") and f"P.A. {w['pa']}"
            elif "governor" in st and "sent" in st and "not yet" not in st:
                status = "to-executive"
            elif "passed both" in st:
                status = "passed-both"
            elif "veto" in st:
                status = "vetoed"
        out[bid] = {
            "id": bid, "level": "IL", "chamber": "IL Senate" if typ == "SB" else "IL House",
            "session": f"{current_ga}th", "number": f"{typ} {n}",
            "title": title.title() if title.isupper() else title,
            "summary": (w or {}).get("note") or "",
            "short_title": title.isupper(), "url": il_bill_url(str(current_ga), f"{typ}{n}"),
            "status": status, "law": law, "last_action": last, "last_action_date": lastd,
            "passed": sorted({"S": "Senate", "H": "House"}[c] for c in passed),
            "sponsor": (w or {}).get("house") or (w or {}).get("senate") or "",
            "topics": tag_topics(title), "from_legmap": True,
        }
    return out


# --------------------------------------------------------------------------
# Direct witness-slip links: when a bill is posted for a committee hearing,
# its ilga.gov status page lists the hearing with a "create witness slip" icon.
# --------------------------------------------------------------------------
SLIP_MAX = int(os.environ.get("SLIP_MAX", "400"))


def il_status_page(bid):
    m = re.match(r"IL-(\d+)-(HB|SB)(\d+)$", bid)
    if not m:
        return None
    return f"https://www.ilga.gov/Legislation/BillStatus?DocNum={m.group(3)}&GAID={int(m.group(1)) - 86}&DocTypeID={m.group(2)}"


def il_slip_links(bid):
    """[{url, committee, date}] for hearings currently posted for this bill."""
    page = get_text(il_status_page(bid), sleep=0.5)
    if not page:
        return None
    out, seen = [], set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        for href in re.findall(r'href="([^"]*slip[^"]*)"', row, re.I):
            h = html.unescape(href)
            if re.search(r"BillStatus/WitnessSlips|ExportWitnessSlips|\.pdf", h, re.I):
                continue  # pages listing slips already filed, not the form
            url = h if h.startswith("http") else urllib.parse.urljoin("https://www.ilga.gov/", h)
            if url in seen:
                continue
            seen.add(url)
            cells = [strip_html(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
            date = next((c for c in cells if re.search(r"\d{1,2}/\d{1,2}/\d{4}", c)), "")
            committee = next((c for c in cells if re.search(r"[A-Za-z]{4}", c) and c != date), "")
            out.append({"url": url, "committee": committee[:80], "date": date[:40]})
    return out


# --------------------------------------------------------------------------
# Upcoming committee hearings (ilga.gov). Each committee's "Hearings" page lists
# its scheduled hearings; each hearing's details page lists the bills on it.
# The schedule API is also checked in case it lists hearings the pages miss.
# --------------------------------------------------------------------------
HEARING_DAYS = 14
HEARING_BILLS = set()


def _hearing_details(ch, cid, hid, ga_of_page):
    url = f"https://ilga.gov/{ch}/hearings/details/{cid}/{hid}"
    page = get_text(url, sleep=0.3)
    if not page:
        return None
    txt = strip_html(page)
    m = re.search(r"(?:House|Senate)\s+(.{3,90}?)\s+(?:Committee\s+)?Hearing Details\s*-\s*\d+", txt)
    committee = (m.group(1) if m else "").strip()
    m = re.search(r"Date:\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*(\d{1,2}:\d{2}\s*[AP]M)?", txt)
    if not m:
        return None
    date = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    time_ = (m.group(4) or "").replace("  ", " ")
    m = re.search(r"Location:\s*(.+?)\s+(?:Posting Date|Subject Matter|Clerk of the|Secretary of the)", txt)
    loc = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    m = re.search(r"Subject Matter:\s*(.*?)\s+(?:More ▼|Clerk of the|Secretary of the|Additional Hearings)", txt)
    subject = re.sub(r"\s*(More ▼|View Witness Slips)\s*", " ", m.group(1) if m else "").strip()[:300]
    bills, seen = [], set()
    for t, n, g in re.findall(r"DocTypeID=([A-Z]+)&(?:amp;)?DocNum=(\d+)&(?:amp;)?GAID=(\d+)", page, re.I):
        bid = f"IL-{int(g) + 86}-{t.upper()}{int(n)}"
        if bid not in seen:
            seen.add(bid)
            bills.append(bid)
    # subject-matter hearings name bills in plain text ("Subject Matter On: SB 3752HB 5330")
    for t, n in re.findall(r"(?<![A-Z])(HB|SB|HJR|SJR|HR|SR)\s?(\d{1,4})(?!\d)", subject):
        bid = f"IL-{ga_of_page}-{t}{int(n)}"
        if bid not in seen:
            seen.add(bid)
            bills.append(bid)
    head = txt[:txt.find("Bills Assigned")] if "Bills Assigned" in txt else txt[:3000]
    return {"id": f"{ch[0]}{hid}", "chamber": ch, "committee": committee, "date": date, "time": time_,
            "location": loc, "subject": subject, "url": url, "bills": bills,
            "cancelled": bool(re.search(r"\bcancell?ed\b", head, re.I))}


def fetch_hearings(bills, ga):
    today = NOW.date()
    end = today + dt.timedelta(days=HEARING_DAYS)
    gaid = int(ga) - 86
    found = {}
    for ch in ("House", "Senate"):
        idx = get_text(f"https://www.ilga.gov/{ch}/Committees", sleep=0.3) or ""
        cids = sorted(set(re.findall(rf"/{ch}/Committees/Members/(\d+)", idx, re.I)), key=int)
        for cid in cids:
            page = get_text(f"https://www.ilga.gov/{ch}/Committees/Hearings/{cid}", sleep=0.25) or ""
            a = page.find('id="scheduled"')
            b = page.find('id="previous"', a)
            part = page[a:b] if a >= 0 else ""
            for hid in re.findall(rf"hearings/details/{cid}/(\d+)", part, re.I):
                found[(ch, cid, hid)] = 1
        # the schedule API (returns only hearings that are still upcoming)
        api = (f"https://www.ilga.gov/API/Hearings/GetHearingsListByRange?ChamberId={ch[0].lower()}&GaId={gaid}"
               f"&BeginDate={today.month}/{today.day}/{today.year}&EndDate={end.month}/{end.day}/{end.year}")
        try:
            for h in get_json(api, tries=2) or []:
                cid, hid = h.get("committeeID") or h.get("CommitteeID"), h.get("hearingID") or h.get("HearingID")
                if cid and hid:
                    found[(ch, str(cid), str(hid))] = 1
        except Exception as e:
            log(f"  hearing API ({ch}) failed: {e}")
    out = []
    for ch, cid, hid in found:
        d = _hearing_details(ch, cid, hid, ga)
        if d and today.isoformat() <= d["date"] <= end.isoformat():
            out.append(d)
    out.sort(key=lambda h: (h["date"], dt.datetime.strptime(h["time"], "%I:%M %p").time() if h["time"] else dt.time(0), h["chamber"], h["committee"]))
    # remember each tracked bill's next hearing
    for b in bills.values():
        b.pop("hearing", None)
    for h in out:
        if h["cancelled"]:
            continue
        for bid in h["bills"]:
            if bid in bills:
                HEARING_BILLS.add(bid)
                bills[bid].setdefault("hearing", {"date": h["date"], "time": h["time"], "committee": f'{h["chamber"]} {h["committee"]}', "location": h["location"], "url": h["url"]})
    tracked = sum(1 for h in out for x in h["bills"] if x in bills)
    log(f"Hearings: {len(out)} in the next {HEARING_DAYS} days, {tracked} tracked-bill slots")
    return {"updated": TODAY, "days": HEARING_DAYS, "hearings": out}


# --------------------------------------------------------------------------
# "This week in D.C.": congressional committee hearings/markups (Congress.gov)
# and the House floor schedule (docs.house.gov) for the next 7 days.
# --------------------------------------------------------------------------
DC_DAYS = int(os.environ.get("DC_DAYS", "7"))
DC_MAX_MEETINGS = int(os.environ.get("DC_MAX_MEETINGS", "400"))
# committees whose hearings matter to educators even when no tracked bill is listed
DC_KEY_COMMITTEES = (r"Health, Education, Labor|Education and (the )?Workforce|"
                     r"Labor, Health and Human Services, Education|Labor, Health, and Human Services|"
                     r"Early Childhood, Elementary|Higher Education and Workforce|Workforce Protections|"
                     r"Health, Employment, Labor|Children and Families")


def chicago_dt(utc_iso):
    """Convert a UTC ISO time to Chicago local (date, '9:30 AM') without zoneinfo data files."""
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.fromisoformat(utc_iso.replace("Z", "+00:00")).astimezone(ZoneInfo("America/Chicago"))
    except Exception:
        t = dt.datetime.fromisoformat(utc_iso.replace("Z", "+00:00")) - dt.timedelta(hours=6)
    return t.date().isoformat(), t.strftime("%I:%M %p").lstrip("0")


def us_bill_id(congress, typ, num):
    typ = re.sub(r"[^A-Z]", "", (typ or "").upper())
    return f"US-{congress}-{typ}{int(num)}"


def parse_legis_num(s, congress):
    """'H.R. 1234' / 'S. 56' / 'H.Res. 7' / 'H.J.Res. 3' -> tracker id."""
    m = re.match(r"\s*(H\.?\s?R\.?|S\.?|H\.?\s?Res\.?|S\.?\s?Res\.?|H\.?\s?J\.?\s?Res\.?|S\.?\s?J\.?\s?Res\.?|"
                 r"H\.?\s?Con\.?\s?Res\.?|S\.?\s?Con\.?\s?Res\.?)\s*(\d+)", s or "", re.I)
    if not m:
        return None
    return us_bill_id(congress, m.group(1).replace(".", "").replace(" ", ""), m.group(2))


def fetch_house_floor(congress, bills):
    """Bills the House majority leader scheduled for floor action this week and next."""
    out, today = [], NOW.date()
    mondays = {today - dt.timedelta(days=today.weekday()), today + dt.timedelta(days=7 - today.weekday())}
    for mon in sorted(mondays):
        ds = mon.strftime("%Y%m%d")
        xml_text = get_text(f"https://docs.house.gov/floor/Download.aspx?file=/billsthisweek/{ds}/{ds}.xml", sleep=0.3)
        if not xml_text or "<floor" not in xml_text.lower():
            continue
        try:
            root = ET.fromstring(xml_text.encode("utf-8"))
        except ET.ParseError as e:
            log(f"  House floor XML {ds} unreadable: {e}")
            continue
        for item in root.iter():
            if not item.tag.lower().endswith("floor-item"):
                continue
            num = text = ""
            for ch in item.iter():
                tg = ch.tag.lower()
                if tg.endswith("legis-num"):
                    num = " ".join("".join(ch.itertext()).split())
                elif tg.endswith("floor-text"):
                    text = " ".join("".join(ch.itertext()).split())
            bid = parse_legis_num(num, congress)
            if bid:
                out.append({"week": mon.isoformat(), "number": num, "id": bid, "text": text[:300],
                            "tracked": bid in bills,
                            "url": f"https://docs.house.gov/floor/Default.aspx?date={mon.isoformat()}"})
    log(f"House floor schedule: {len(out)} items, {sum(1 for x in out if x['tracked'])} tracked")
    return out


def fetch_committee_meetings(congress, bills):
    today = NOW.date()
    end = today + dt.timedelta(days=DC_DAYS)
    since = (NOW - dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out, n = [], 0
    for chamber in ("house", "senate"):
        offset = 0
        while n < DC_MAX_MEETINGS:
            d = cg(f"/committee-meeting/{congress}/{chamber}", limit=250, offset=offset, fromDateTime=since)
            items = (d or {}).get("committeeMeetings", [])
            for it in items:
                if n >= DC_MAX_MEETINGS:
                    break
                n += 1
                det = (cg(f"/committee-meeting/{congress}/{chamber}/{it.get('eventId')}") or {}).get("committeeMeeting") or {}
                if not det.get("date"):
                    continue
                date, tm = chicago_dt(det["date"])
                if not (today.isoformat() <= date <= end.isoformat()):
                    continue
                comms = [c.get("name", "") for c in det.get("committees") or []]
                rel = []
                for b in ((det.get("relatedItems") or {}).get("bills") or []):
                    try:
                        rel.append(us_bill_id(b.get("congress", congress), b.get("type"), b.get("number")))
                    except (TypeError, ValueError):
                        pass
                tracked = [x for x in rel if x in bills]
                key = bool(re.search(DC_KEY_COMMITTEES, " ".join(comms), re.I))
                if not tracked and not key:
                    continue
                loc = det.get("location") or {}
                loc = ", ".join(x for x in (loc.get("room"), loc.get("building")) if x)
                status = det.get("meetingStatus") or ""
                out.append({"id": f"{chamber[0].upper()}{it.get('eventId')}", "chamber": chamber.title(),
                            "committee": "; ".join(comms), "type": det.get("type") or "Meeting",
                            "title": " ".join((det.get("title") or "").split())[:400], "date": date, "time": tm,
                            "location": loc, "status": status,
                            "cancelled": bool(re.search(r"cancel|postpon", status, re.I)),
                            "url": f"https://www.congress.gov/event/{congress}th-congress/{chamber}-event/{it.get('eventId')}",
                            "bills": tracked, "other_bills": len(rel) - len(tracked)})
            if not (d or {}).get("pagination", {}).get("next") or not items:
                break
            offset += 250
    out.sort(key=lambda m: (m["date"], dt.datetime.strptime(m["time"], "%I:%M %p").time() if m["time"] else dt.time(0)))
    log(f"Congress committee meetings: checked {n}, kept {len(out)} in the next {DC_DAYS} days")
    return out


def fetch_dc(bills, congress):
    res = {"updated": TODAY, "days": DC_DAYS, "congress": congress, "meetings": [], "house_floor": []}
    if CG_KEY:
        try:
            res["meetings"] = fetch_committee_meetings(congress, bills)
        except Exception as e:
            log(f"committee meetings failed: {e}")
            res["meetings_error"] = True
    try:
        res["house_floor"] = fetch_house_floor(congress, bills)
    except Exception as e:
        log(f"House floor schedule failed: {e}")
        res["floor_error"] = True
    return res


def refresh_slip_links(bills, ga):
    sess = f"{ga}th"
    todo = [b for b in bills.values() if b.get("level") == "IL" and b.get("session") == sess
            and b.get("status") in ("introduced", "committee", "passed-one", "passed-both")
            and re.match(r"(HB|SB) ", b.get("number", ""))]
    # bills IFT cares about and recently active bills first
    todo.sort(key=lambda b: (b["id"] not in HEARING_BILLS, not (b.get("ift") or b.get("from_legmap")), -(int(re.sub(r"\D", "", b.get("last_action_date") or "0") or 0))))
    for b in bills.values():
        b.pop("slip_links", None)
    n = 0
    for b in todo[:SLIP_MAX]:
        links = il_slip_links(b["id"])
        if links:
            b["slip_links"] = links
            n += 1
    log(f"Witness slip forms: checked {min(len(todo), SLIP_MAX)} bills, {n} have a hearing posted")


# --------------------------------------------------------------------------
# ISBE and other Title 23 (education) rulemaking
#   * ISBE "Proposed Rules and Amendments" chart (SharePoint list feed)
#   * JCAR second notices (rules under legislative review) for Title 23
#   * JCAR list of Title 23 Parts (names, links to the rules in effect)
# --------------------------------------------------------------------------
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
ISBE_FEED = ("https://www.isbe.net/_api/web/lists/getByTitle('ProposedAmendments')/items"
             "?$select=Id,Title,Status,TextofRulemaking,SummaryOfAction,Created,Modified"
             "&$filter=Archive%20ne%201&$orderby=Created%20asc&$top=500")
JCAR_SECOND = "https://ilga.gov/agencies/JCAR/SecondNotice"
JCAR_PARTS = "https://ilga.gov/agencies/JCAR/Parts?TitleID=023&TitleDescription=TITLE%2023:%20%20EDUCATION%20AND%20CULTURAL%20RESOURCES"
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}


def part_url(num):
    return f"https://ilga.gov/agencies/JCAR/Sections?PartID=023{int(num):05d}&TitleDescription=TITLE%2023:%20%20EDUCATION%20AND%20CULTURAL%20RESOURCES"


def part_agency(num):
    n = int(num)
    if n < 1000:
        return "ISBE"
    if 1500 <= n < 1600:
        return "ICCB (community colleges)"
    if 1000 <= n < 1200:
        return "IBHE (higher education)"
    if 2700 <= n < 2800:
        return "ISAC (student aid)"
    if 2000 <= n < 2100:
        return "Early childhood & child care"
    return "Other education agency"


def fetch_text(url, ua=BROWSER_UA, accept="text/html"):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        log(f"  could not fetch {url}: {e}")
        return None


def pa_numbers(text):
    """'Public Act 104-0032', 'P.A. 104-20' -> {'104-32', '104-20'}"""
    return sorted({f"{int(a)}-{int(b)}" for a, b in re.findall(r"(?:Public\s+Act|P\.\s?A\.)\s*(\d{2,3})\s*-\s*0*(\d{1,4})", text or "", re.I)})


def deadline_from(status, created):
    m = re.search(r"ends on ([A-Za-z]+)\.?\s+(\d{1,2})(?:,\s*(\d{4}))?", status or "")
    if not m or m.group(1).lower() not in MONTHS:
        return ""
    mon, day = MONTHS[m.group(1).lower()], int(m.group(2))
    if m.group(3):
        return f"{int(m.group(3)):04d}-{mon:02d}-{day:02d}"
    base = dt.date.fromisoformat((created or TODAY)[:10])
    for yr in (base.year, base.year + 1):
        try:
            d = dt.date(yr, mon, day)
        except ValueError:
            continue
        if d >= base:
            return d.isoformat()
    return ""


def fetch_rules(prev):
    """Return the new rules.json dict (keeps finished rulemakings for a while)."""
    items = {r["id"]: r for r in prev.get("items", [])}
    parts = dict(prev.get("parts", {}))
    # Part names
    page = fetch_text(JCAR_PARTS)
    if page:
        for pid, name in re.findall(r"PartID=023(\d{5})[^\"']*[\"'][^>]*>\s*PART\s+\d+\s+(.*?)</a>", page, re.S | re.I):
            parts[str(int(pid))] = re.sub(r"\s+", " ", strip_html(name)).title()
    # JCAR second notices (rules under review), Title 23 only
    second = {}
    page = fetch_text(JCAR_SECOND)
    if page:
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
            cells = [strip_html(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
            if len(cells) >= 4 and cells[0] == "23":
                href = re.search(r'href="([^"]+\.pdf)"', row, re.I)
                url = urllib.parse.urljoin("https://ilga.gov/", html.unescape(href.group(1))) if href else ""
                second[str(int(cells[1]))] = {"register": f"{int(cells[2])} Ill. Reg. {int(cells[3])}", "pdf": url}
    # ISBE's chart
    feed = get_json(ISBE_FEED, headers={"Accept": "application/json;odata=nometadata", "User-Agent": BROWSER_UA})
    live_ids = set()
    if feed and "value" in feed:
        for it in feed["value"]:
            rid = f"isbe-{it['Id']}"
            live_ids.add(rid)
            title = re.sub(r"\s+", " ", it.get("Title") or "").strip()
            summary = strip_html(it.get("SummaryOfAction") or "").replace("​", "")
            nums = re.findall(r"(?:Parts?\s+|&\s*|,\s*|and\s+)(\d{1,4})\s*\(", title)
            other_code = re.search(r"\d+\s+Ill\.\s*Adm\.\s*Code\s+\d+", title)
            old = items.get(rid, {})
            r = {
                "id": rid, "source": "ISBE", "agency": "ISBE", "title": title,
                "parts": [{"num": n, "name": parts.get(str(int(n)), ""), "url": part_url(n)} for n in dict.fromkeys(nums)],
                "other_code": other_code.group(0) if other_code else "",
                "summary": summary, "short": short_summary(summary, 320),
                "status_text": (it.get("Status") or "").strip(),
                "comment_deadline": deadline_from(it.get("Status"), it.get("Created")),
                "text_url": ((it.get("TextofRulemaking") or {}).get("Url") or ""),
                "public_acts": pa_numbers(summary + " " + title),
                "posted": (it.get("Created") or "")[:10], "modified": (it.get("Modified") or "")[:10],
                "first_seen": old.get("first_seen") or TODAY, "last_seen": TODAY,
            }
            jc = [second[n] for n in nums if n in second]
            all_at_jcar = bool(nums) and all(n in second for n in nums)
            r["jcar"] = jc[0] if jc and all_at_jcar else None
            if r["comment_deadline"] and r["comment_deadline"] >= TODAY:
                r["stage"] = "comment"
                r["jcar"] = None
            elif r["jcar"]:
                r["stage"] = "jcar"
            else:
                r["stage"] = "review"   # comment closed, ISBE preparing final version
            if old and old.get("stage") == r["stage"]:
                r["stage_since"] = old.get("stage_since") or old.get("modified") or old.get("posted") or old.get("first_seen") or TODAY
            elif not old:
                r["stage_since"] = r["posted"] if r["stage"] == "comment" and r["posted"] else TODAY
            else:
                r["stage_since"] = TODAY  # stage changed today
            items[rid] = r
        # rulemakings that left ISBE's chart were adopted or withdrawn
        for rid, r in items.items():
            if r["source"] == "ISBE" and rid not in live_ids and r.get("stage") != "done":
                r["stage"], r["finished"], r["stage_since"] = "done", TODAY, TODAY
    else:
        log("ISBE rules feed not available this run; keeping last known rules")
    # JCAR second notices for Title 23 parts not on ISBE's chart (e.g. ICCB, IBHE, ISAC)
    covered = {p["num"] for r in items.values() if r["source"] == "ISBE" and r.get("stage") != "done" for p in r["parts"]}
    live_jcar = set()
    for num, sn in second.items():
        if num in covered:
            continue
        rid = f"jcar-23-{num}-{sn['register'].replace(' ', '').replace('.', '')}"
        live_jcar.add(rid)
        old = items.get(rid, {})
        items[rid] = {
            "id": rid, "source": "JCAR", "agency": part_agency(num),
            "title": f"Changes to 23 Ill. Adm. Code {num}" + (f" ({parts.get(num)})" if parts.get(num) else ""),
            "parts": [{"num": num, "name": parts.get(num, ""), "url": part_url(num)}], "other_code": "",
            "summary": "", "short": "Rule changes now under review by the legislature's Joint Committee on Administrative Rules (second notice).",
            "status_text": "Under review by JCAR (second notice)", "comment_deadline": "", "text_url": sn["pdf"],
            "public_acts": old.get("public_acts", []), "posted": old.get("posted", ""), "modified": "",
            "first_seen": old.get("first_seen") or TODAY, "last_seen": TODAY, "jcar": sn, "stage": "jcar",
            "stage_since": old.get("stage_since") or old.get("first_seen") or TODAY,
        }
    for rid, r in items.items():
        if r["source"] == "JCAR" and rid not in live_jcar and r.get("stage") != "done":
            r["stage"], r["finished"], r["stage_since"] = "done", TODAY, TODAY
    # forget finished rulemakings after 18 months
    cutoff = (NOW - dt.timedelta(days=548)).date().isoformat()
    items = {k: v for k, v in items.items() if not (v.get("stage") == "done" and v.get("finished", TODAY) < cutoff)}
    return {"updated": NOW.isoformat(timespec="minutes"), "parts": parts,
            "items": sorted(items.values(), key=lambda r: (r.get("stage") == "done", r.get("posted") or r.get("first_seen")), reverse=False)}


# --------------------------------------------------------------------------
# JCAR membership (data/jcar.json), refreshed from JCAR's official member list PDF
# --------------------------------------------------------------------------
JCAR_PDF = "https://ilga.gov/documents/commission/jcar/Member.pdf"


def pdf_to_text(data):
    """Text of a PDF using pdftotext (poppler) if installed, else pypdf if installed."""
    import subprocess, tempfile
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(data)
        path = f.name
    try:
        return subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, text=True, timeout=60).stdout
    except Exception:
        try:
            import pypdf
            return "\n".join(pg.extract_text() or "" for pg in pypdf.PdfReader(path).pages)
        except Exception as e:
            log(f"  could not read PDF: {e}")
            return ""


def parse_jcar(text, rosters=None):
    """[[chamber, district, name, party, role, springfield_phone], ...]"""
    rosters = rosters or {}
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"\s*(SENATOR|REPRESENTATIVE)\s+(.+?)(?:,\s*((?:CO-)?CHAIR(?:PERSON)?))?\s*$", line)
        if m:
            cur = {"ch": "Senate" if m.group(1) == "SENATOR" else "House", "name": m.group(2).strip(),
                   "role": (m.group(3) or "").title().replace("Co-Chair", "Co-Chair"), "phones": []}
            continue
        if cur is None:
            continue
        cur["phones"] += re.findall(r"\(\d{3}\)\s*\d{3}-\d{4}", line)
        m = re.match(r"\s*([DRI])\s*-\s*(\d{1,3})\s*$", line)
        if m:
            d = int(m.group(2))
            raw = cur["name"]
            # proper capitalization: take the roster's spelling when the last names match
            ros = rosters.get((cur["ch"], d))
            if ros and ros.split()[-1].strip(",").lower().replace(",", "") in raw.lower():
                name = ros if raw.replace(",", "").split()[-1].lower() in ros.lower() else raw.title()
            else:
                name = " ".join(w if re.fullmatch(r"[IVX]+", w) else
                                re.sub(r"^(Mc|Mac|De|O')([a-z])", lambda x: x.group(1) + x.group(2).upper(), w.capitalize())
                                for w in raw.split())
            springfield = next((p for p in cur["phones"] if p.startswith("(217)")), cur["phones"][-1] if cur["phones"] else "")
            out.append([cur["ch"], d, name, m.group(1), cur["role"], springfield])
            cur = None
    return out


def refresh_jcar():
    path = os.path.join(DATA, "jcar.json")
    old = load(path, {})
    try:
        req = urllib.request.Request(JCAR_PDF, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            data, modified = r.read(), r.headers.get("Last-Modified", "")
    except Exception as e:
        log(f"JCAR member list not available: {e}")
        return
    rosters = {}
    for fname, ch in (("house_reps.json", "House"), ("senate_reps.json", "Senate")):
        for row in leg_load(fname) or []:
            rosters[(ch, row[0])] = row[1]
    members = parse_jcar(pdf_to_text(data), rosters)
    if len(members) < 10:
        log(f"JCAR member list: only {len(members)} members parsed; keeping the saved list")
        return
    as_of = old.get("as_of", TODAY)
    if [m[:3] for m in members] != [m[:3] for m in old.get("members", [])]:
        as_of = TODAY
        log(f"JCAR membership changed: {[m[2] for m in members]}")
    try:
        as_of = dt.datetime.strptime(modified, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat() if modified else as_of
    except ValueError:
        pass
    old.update({"members": members, "as_of": as_of, "source": JCAR_PDF, "checked": TODAY})
    old.setdefault("staff", {"email": "jcar@ilga.gov", "phone": "(217) 785-2254", "address": "700 Stratton Building, Springfield IL 62706"})
    old["note"] = ("Members of the Joint Committee on Administrative Rules (JCAR), refreshed nightly from JCAR's official list "
                   "(" + JCAR_PDF + "). Each entry: [chamber, district, name, party, role, Springfield office phone].")
    save(path, old)


# --------------------------------------------------------------------------
# merge, change log, feed
# --------------------------------------------------------------------------
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, obj, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, ensure_ascii=False, indent=1)


def session_end(b):
    """Date a bill's session ends: Illinois GAs end the second Wednesday of January of the odd year after
    their second year (104th -> Jan 13, 2027); a Congress ends at noon Jan 3 of the odd year (119th -> 2027)."""
    m = re.match(r"(IL|US)-(\d+)-", b.get("id", ""))
    if not m:
        return ""
    n = int(m.group(2))
    if m.group(1) == "US":
        return f"{2 * n + 1789}-01-03"
    yr = 2 * n + 1819
    jan1 = dt.date(yr, 1, 1)
    first_wed = jan1 + dt.timedelta(days=(2 - jan1.weekday()) % 7)
    return (first_wed + dt.timedelta(days=7)).isoformat()


def session_over(b, il_session, us_info):
    end = session_end(b)
    if end and TODAY >= end:
        return True
    if b.get("level") == "IL" and il_session and b.get("session") and b["session"] != il_session:
        return True
    if b.get("level") == "US" and us_info and b.get("session") and not b["session"].startswith(str(us_info[0])):
        return True
    return False


def apply_curated(bill, cur, live=False):
    """Curated fields win for positions/summary/topics; live API data wins for status."""
    for k in ("ift", "aft", "note", "featured"):
        if cur.get(k):
            bill[k] = cur[k]
    if cur.get("summary"):
        bill["summary"] = cur["summary"]
        bill["curated_summary"] = True
    if cur.get("title"):
        bill["title"] = cur["title"]
        bill["short_title"] = False
    if cur.get("topics"):
        bill["topics"] = sorted(set(bill.get("topics", [])) | set(cur["topics"]))
    for k in ("chamber", "level", "session", "number", "url", "introduced", "sponsor", "status",
              "last_action", "last_action_date", "law", "law_date"):
        if cur.get(k) and (not bill.get(k) or (not live and k in ("status", "law", "law_date", "last_action", "last_action_date", "sponsor"))):
            bill[k] = cur[k]
    return bill


# --------------------------------------------------------------------------
# ISBE news, State Board meetings, and working group / council / task force
# meetings (all from isbe.net's public SharePoint list feeds)
# --------------------------------------------------------------------------
ISBE_API = "https://www.isbe.net/_api/web/lists/getByTitle('{}')/items?{}"
ISBE_HDR = {"Accept": "application/json;odata=nometadata", "User-Agent": BROWSER_UA}
ISBE_TAGS = [
    ("English learners", r"English learner|bilingual|\bACCESS\b|multilingual|dual language"),
    ("Educator evaluation", r"evaluat|PERA|Professional Review Panel"),
    ("Licensure", r"licens|\bPEL\b|\bILTS\b|edTPA|educator prep|endorsement|substitute"),
    ("Support staff", r"paraprofessional|PSRP|support staff|support professional|school support personnel|bus driver|custodian"),
    ("Special education", r"special ed|IEP|disabilit|deaf|blind|\bIDEA\b|504"),
    ("School funding", r"funding|\bEBF\b|Evidence-Based|budget|appropriation|\bgrants?\b|financial oversight|\btax"),
    ("Teacher shortage", r"shortage|vacanc|recruit|retention|pipeline|workforce"),
    ("Assessment & accountability", r"assessment|accountab|\bIAR\b|\bSAT\b|\btest|growth model|Report Card|designation"),
    ("AI & technology", r"artificial intelligence|\bAI\b|technology|cyber|data privacy"),
    ("Health & safety", r"mental health|safety|restraint|seclusion|nutrition|meal|allerg|health"),
]


def isbe_tags(text):
    return [t for t, rx in ISBE_TAGS if re.search(rx, text or "", re.I)]


def isbe_kind(title):
    t = title or ""
    if re.search(r"State Board of Education|Board Meeting|Business Meeting|Board Retreat|Board Budget|Budget Hearing", t, re.I) \
            and not re.search(r"Advisory|Council|Task Force|Committee|Commission|Panel|Working Group", t, re.I):
        return "board"
    if re.search(r"Financial Oversight Panel|Oversight", t, re.I):
        return "oversight"
    return "group"


ISBE_APPLY_RX = re.compile(r"(seek(?:s|ing)?|accept(?:s|ing)?|invit(?:e|es|ing)|call for|now open|request(?:s|ing)?|recruit(?:s|ing)?|looking for|apply|application|nominat|interest form|volunteer|serve on|join)", re.I)
ISBE_BODY_RX = re.compile(r"(committee|working group|work group|council|task force|panel|commission|advisory|cohort|network|reviewers?|item[- ]writ|bias review|standards review|fellow|ambassador|focus group|board)", re.I)
ISBE_NOT_RX = re.compile(r"(presidential scholar|award|grant application|competition|scholarship|conference registration|job posting|careers?)", re.I)


def isbe_deadline(text, posted):
    """'due by Jan. 15', 'deadline is February 3, 2027' -> ISO date (or '')."""
    m = re.search(r"(?:by|due|deadline[^.]{0,20}?|before|until|through|thru|ends(?: on)?|no later than|closes?(?: on)?)\s+(?:\w+day,?\s+)?"
                  r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:,?\s*(\d{4}))?", text or "", re.I)
    if not m:
        return ""
    mon = MONTHS.get(next((k for k in MONTHS if k.startswith(m.group(1).lower()[:3])), ""), 0)
    if not mon:
        return ""
    day = int(m.group(2))
    base = dt.date.fromisoformat((posted or TODAY)[:10])
    years = [int(m.group(3))] if m.group(3) else [base.year, base.year + 1]
    for yr in years:
        try:
            d = dt.date(yr, mon, day)
        except ValueError:
            continue
        if m.group(3) or d >= base - dt.timedelta(days=7):
            return d.isoformat()
    return ""


def first_link(html_text):
    m = re.search(r'href="([^"]+)"', html_text or "", re.I)
    if not m:
        return ""
    return urllib.parse.urljoin("https://www.isbe.net/", html.unescape(m.group(1)))


def fetch_isbe_applications(prev, news_raw):
    """Calls for applications / nominations to serve on ISBE working groups, councils, committees, panels."""
    seen = {x["id"]: x.get("first_seen") for x in prev.get("applications", [])}
    found = []
    since = (NOW.date() - dt.timedelta(days=100)).isoformat()

    def consider(aid, title, body_html, date, url, source):
        text = strip_html(body_html or "").replace("\u200b", "")
        both = f"{title} {text}"
        if not (ISBE_APPLY_RX.search(both) and ISBE_BODY_RX.search(both)) or ISBE_NOT_RX.search(title or ""):
            return
        # the application language and the group words must appear near each other
        if not re.search(r"(?:seek|accept|invit|call for|recruit|looking for|apply|applica|nominat|interest form|volunteer|serve on|join)[^.]{0,160}?"
                         r"(?:committee|working group|work group|council|task force|panel|commission|advisory|cohort|network|reviewer|item[- ]writ|bias review|standards review|fellow|ambassador|focus group)"
                         r"|(?:committee|working group|work group|council|task force|panel|commission|advisory|cohort|network|reviewer|item[- ]writ|bias review|standards review|fellow|ambassador|focus group)[^.]{0,160}?"
                         r"(?:seek|accept|invit|applica|nominat|interest form|volunteer|apply)", both, re.I):
            return
        dl = isbe_deadline(text, date)
        if dl and dl < TODAY:
            return
        if not dl and date < (NOW.date() - dt.timedelta(days=60)).isoformat():
            return
        found.append({"id": aid, "title": re.sub(r"\s+", " ", title or "").strip(), "date": date, "deadline": dl,
                      "url": url or first_link(body_html), "short": short_summary(text, 320), "source": source,
                      "tags": isbe_tags(both), "first_seen": seen.get(aid) or TODAY})

    for it in news_raw or []:
        date = (it.get("Publish_x0020_Date") or it.get("Created") or "")[:10]
        if date >= since:
            consider(f"news-{it['Id']}", it.get("Title"), it.get("Content") or it.get("ShortDescription"), date,
                     f"https://www.isbe.net/Lists/News/NewsDisplay.aspx?ID={it['Id']}", "ISBE news release")
    feed = get_json(ISBE_API.format("WMArticles2025", "$select=Id,Title,Heading,ArticleText,ReadMoreText,Created&$orderby=Id%20desc&$top=400"), headers=ISBE_HDR)
    if feed and "value" in feed:
        for it in feed["value"]:
            date = (it.get("Created") or "")[:10]
            if date >= since:
                consider(f"wm-{it['Id']}", it.get("Title") or it.get("Heading"),
                         (it.get("ArticleText") or "") + " " + (it.get("ReadMoreText") or ""), date, "", "ISBE weekly message")
    feed = get_json(ISBE_API.format("WhatsNew", "$select=Id,Header,Content,Archive,ArchiveDate,DisplayPage,Created&$orderby=Id%20desc&$top=200"), headers=ISBE_HDR)
    if feed and "value" in feed:
        for it in feed["value"]:
            date = (it.get("Created") or "")[:10]
            if date >= since and not it.get("Archive"):
                text = strip_html(it.get("Content") or "")
                consider(f"wn-{it['Id']}", it.get("Header") or short_summary(text, 90), it.get("Content"), date, "", "ISBE What's New")
    if feed is None and not found:
        return prev.get("applications", [])
    # one entry per call (the same call often runs in several weekly messages)
    uniq = {}
    for a in sorted(found, key=lambda a: a["date"], reverse=True):
        k = re.sub(r"\W+", "", a["title"].lower())[:60]
        if k not in uniq:
            uniq[k] = a
    return sorted(uniq.values(), key=lambda a: (a["deadline"] or "9999", a["title"]))


ISBE_COMMENT_RX = re.compile(
    r"(public comment|comment period|accepting comments|submit (?:written )?comments|public hearing|budget hearing|"
    r"(?:written|oral) testimony|listening session|town hall|we want to hear|share your (?:feedback|input|thoughts|voice)|"
    r"(?:take|complete) (?:the|our|a|this) [\w\s-]{0,40}?survey|provide (?:feedback|input|comments?)|feedback (?:form|survey)|"
    r"input survey|stakeholder (?:input|feedback|survey))", re.I)


def fetch_isbe_comments(prev, news_raw, app_ids):
    """Open calls for public comment, testimony, hearings and surveys (other than rule comment periods,
    which come from rules.json, and State Board public participation, which comes from the meeting list)."""
    seen = {x["id"]: x.get("first_seen") for x in prev.get("comments", [])}
    first_run = "comments" not in prev
    found = []
    since = (NOW.date() - dt.timedelta(days=100)).isoformat()

    def consider(cid, title, body_html, date, url, source):
        if cid in app_ids:
            return
        text = strip_html(body_html or "").replace("\u200b", "")
        both = f"{title} {text}"
        if not ISBE_COMMENT_RX.search(both) or re.search(r"agenda for|announces agenda|proposed (?:rules|amendments)", title or "", re.I):
            return
        if re.search(r"\bIWAS\b|application window|\bRFP\b|\bNOFO\b|grant application|superintendents? (?:receive|must)", both, re.I):
            return  # district paperwork, not public comment
        if re.search(r"USDA|federal register|fns\.usda|ed\.gov", both, re.I) and not re.search(r"ISBE|State Board", title or "", re.I):
            kind = "federal"
        else:
            kind = "isbe"
        dl = isbe_deadline(text, date)
        if dl and dl < TODAY:
            return
        if not dl and date < (NOW.date() - dt.timedelta(days=45)).isoformat():
            return
        found.append({"id": cid, "title": re.sub(r"\s+", " ", title or "").strip(), "date": date, "deadline": dl,
                      "url": url or first_link(body_html), "short": short_summary(text, 320), "source": source,
                      "kind": kind,
                      "type": ("comment" if re.search(r"public comment|comment period", title or "", re.I) else
                               "survey" if re.search(r"survey", both, re.I) else
                               "hearing" if re.search(r"hearing|testimony|listening session|town hall", both, re.I) else "comment"),
                      "tags": isbe_tags(both),
                      "first_seen": seen.get(cid) or (date if first_run else TODAY)})

    for it in news_raw or []:
        date = (it.get("Publish_x0020_Date") or it.get("Created") or "")[:10]
        if date >= since:
            consider(f"news-{it['Id']}", it.get("Title"), it.get("Content") or it.get("ShortDescription"), date,
                     f"https://www.isbe.net/Lists/News/NewsDisplay.aspx?ID={it['Id']}", "ISBE news release")
    feed = get_json(ISBE_API.format("WMArticles2025", "$select=Id,Title,Heading,ArticleText,ReadMoreText,Created&$orderby=Id%20desc&$top=400"), headers=ISBE_HDR)
    for it in (feed or {}).get("value") or []:
        date = (it.get("Created") or "")[:10]
        if date >= since:
            consider(f"wm-{it['Id']}", it.get("Title") or it.get("Heading"),
                     (it.get("ArticleText") or "") + " " + (it.get("ReadMoreText") or ""), date, "", "ISBE weekly message")
    feed2 = get_json(ISBE_API.format("WhatsNew", "$select=Id,Header,Content,Archive,Created&$orderby=Id%20desc&$top=200"), headers=ISBE_HDR)
    for it in (feed2 or {}).get("value") or []:
        date = (it.get("Created") or "")[:10]
        if date >= since and not it.get("Archive"):
            consider(f"wn-{it['Id']}", it.get("Header") or short_summary(strip_html(it.get("Content") or ""), 90),
                     it.get("Content"), date, "", "ISBE What's New")
    if feed is None and feed2 is None:
        return prev.get("comments", [])
    uniq = {}
    for c in sorted(found, key=lambda c: c["date"], reverse=True):
        k = re.sub(r"\W+", "", c["title"].lower())[:60]
        if k not in uniq:
            uniq[k] = c
    return sorted(uniq.values(), key=lambda c: (c["kind"] != "isbe", c["deadline"] or "9999", c["title"]))


def fetch_isbe(prev):
    """News releases, State Board meetings and advisory body meetings -> isbe.json."""
    seen = {x["id"]: x.get("first_seen") for x in prev.get("news", []) + prev.get("meetings", [])}
    first_run = not seen  # on the first run nothing is "new": use the item's own date
    out = {"updated": NOW.isoformat(timespec="minutes"), "news": prev.get("news", []),
           "meetings": prev.get("meetings", []), "groups": prev.get("groups", [])}
    # news releases
    q = ("$select=Id,Title,Publish_x0020_Date,ShortDescription,TagLine,Content,Archive,Created"
         "&$orderby=Publish_x0020_Date%20desc&$top=40")
    feed = get_json(ISBE_API.format("News", q), headers=ISBE_HDR)
    news_raw = (feed or {}).get("value") or []
    if feed and "value" in feed:
        news = []
        cutoff = (NOW.date() - dt.timedelta(days=120)).isoformat()
        for it in feed["value"]:
            if it.get("Archive"):
                continue
            date = (it.get("Publish_x0020_Date") or it.get("Created") or "")[:10]
            if date and date < cutoff:
                continue
            title = re.sub(r"\s+", " ", it.get("Title") or "").strip()
            body = strip_html(it.get("ShortDescription") or it.get("TagLine") or it.get("Content") or "").replace("\u200b", "")
            nid = f"news-{it['Id']}"
            news.append({"id": nid, "title": title, "date": date,
                         "url": f"https://www.isbe.net/Lists/News/NewsDisplay.aspx?ID={it['Id']}",
                         "short": short_summary(body, 300),
                         "tags": isbe_tags(title + " " + body),
                         "first_seen": seen.get(nid) or (date if first_run else TODAY)})
        out["news"] = news
    else:
        log("ISBE news feed not available this run; keeping last known news")
    # advisory bodies (names and pages), used to label meetings
    groups = {}
    feed = get_json(ISBE_API.format("CommissionList", "$select=Id,Title,CommissionAbbreviation,Completed,Webpage&$top=300"), headers=ISBE_HDR)
    if feed and "value" in feed:
        for it in feed["value"]:
            groups[it["Id"]] = {"id": it["Id"], "name": re.sub(r"\s+", " ", it.get("Title") or "").strip(),
                                "abbr": (it.get("CommissionAbbreviation") or "").strip(),
                                "done": bool(it.get("Completed")),
                                "url": ((it.get("Webpage") or {}).get("Url") or "")}
        out["groups"] = sorted((g for g in groups.values() if not g["done"] and g["name"]), key=lambda g: g["name"].lower())
    else:
        groups = {g["id"]: g for g in out["groups"]}
    # meetings (State Board, working groups, councils, task forces...)
    q = ("$select=Id,Title,MeetingBeginDate,MeetingEndDate,PrimaryLocation,AgendaLink,PacketLink,MinutesLink,"
         "Webpage,CommissionListId,CalendarFilter,Archive,Created,Modified&$orderby=Id%20desc&$top=250")
    feed = get_json(ISBE_API.format("ISBECalendar", q), headers=ISBE_HDR)
    if feed and "value" in feed:
        meetings = []
        lo = (NOW.date() - dt.timedelta(days=45)).isoformat()
        hi = (NOW.date() + dt.timedelta(days=120)).isoformat()
        for it in feed["value"]:
            if it.get("Archive") or not it.get("MeetingBeginDate"):
                continue
            if (it.get("CalendarFilter") or "Meetings") not in ("Meetings", "Meeting", ""):
                continue
            day, tm = chicago_dt(it["MeetingBeginDate"])
            if not (lo <= day <= hi):
                continue
            title = re.sub(r"\s+", " ", it.get("Title") or "").strip()
            g = groups.get(it.get("CommissionListId")) or {}
            link = lambda k: ((it.get(k) or {}).get("Url") or "")
            loc = strip_html(it.get("PrimaryLocation") or "")
            mid = f"mtg-{it['Id']}"
            meetings.append({
                "id": mid, "title": title, "date": day, "time": tm,
                "end": chicago_dt(it["MeetingEndDate"])[1] if it.get("MeetingEndDate") else "",
                "kind": isbe_kind(title), "group": g.get("name", ""),
                "online": bool(re.search(r"online|virtual|webex|zoom|goto|teams|webinar", loc, re.I)),
                "location": loc[:240],
                "agenda": link("AgendaLink"), "packet": link("PacketLink"),
                "packet_label": ((it.get("PacketLink") or {}).get("Description") or ""),
                "minutes": link("MinutesLink"),
                "page": link("Webpage") or g.get("url", ""),
                "tags": isbe_tags(title + " " + g.get("name", "")),
                "posted": (it.get("Created") or "")[:10],
                "first_seen": seen.get(mid) or (((it.get("Created") or "")[:10] or TODAY) if first_run else TODAY)})
        def _tk(m):
            try:
                return dt.datetime.strptime(m["time"], "%I:%M %p").time().isoformat()
            except Exception:
                return m["time"]
        meetings.sort(key=lambda m: (m["date"], _tk(m)))
        out["meetings"] = meetings
    else:
        log("ISBE calendar feed not available this run; keeping last known meetings")
    try:
        out["applications"] = fetch_isbe_applications(prev, news_raw)
    except Exception as e:
        log(f"ISBE applications check failed: {e}")
        out["applications"] = prev.get("applications", [])
    try:
        out["comments"] = fetch_isbe_comments(prev, news_raw, {a["id"] for a in out.get("applications", [])})
    except Exception as e:
        log(f"ISBE public comment check failed: {e}")
        out["comments"] = prev.get("comments", [])
    log(f"ISBE: {len(out.get('comments', []))} public comment calls, {len(out.get('applications', []))} open applications, {len(out['news'])} news, {len(out['meetings'])} meetings, {len(out['groups'])} active groups")
    return out


# --------------------------------------------------------------------------
# Illinois synopses (what each bill actually does) from ilga.gov's bill status XML,
# and official titles for federal bills that have no CRS summary yet
# --------------------------------------------------------------------------
import ssl as _ssl
_ILGA_CTX = _ssl.create_default_context()
_ILGA_CTX.check_hostname = False
_ILGA_CTX.verify_mode = _ssl.CERT_NONE  # ilga.gov's certificate chain is incomplete for Python


def ilga_status_xml(bid):
    m = re.match(r"IL-(\d+)-([A-Z]+)(\d+)$", bid)
    if not m:
        return None
    sess, typ, num = m.groups()
    url = f"https://ilga.gov/ftp/legislation/{sess}/BillStatus/XML/{sess}00{typ}{int(num):04d}.xml"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=40, context=_ILGA_CTX) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        log(f"  synopsis for {bid} not available: {e}")
        return None


def parse_synopses(xml_text):
    """-> list of {"title", "text"}: the synopsis as introduced first, then each amendment's
    (each SynopsisText follows the synopsistitle it belongs to, e.g. "Senate Floor Amendment No. 2")."""
    out = []
    for blk in re.findall(r"<synopsis>(.*?)</synopsis>", xml_text or "", re.S | re.I):
        title = ""
        for kind, val in re.findall(r"<(synopsistitle|SynopsisText)>(.*?)</\1>", blk, re.S | re.I):
            val = re.sub(r"\s+", " ", html.unescape(strip_html(val))).strip()
            if kind.lower() == "synopsistitle":
                title = val
            elif val:
                out.append({"title": title, "text": val})
    return out


def add_il_synopses(bills, limit=2500):
    """Fill in real synopses for Illinois bills (cached in data/il_synopsis.json; refetched after new action)."""
    path = os.path.join(DATA, "il_synopsis.json")
    cache = load(path, {})
    todo = [b for b in bills.values() if b.get("level") == "IL" and re.match(r"IL-\d+-(HB|SB)\d+$", b["id"])
            and (b["id"] not in cache or cache[b["id"]].get("action") != (b.get("last_action_date") or "")
                 or (cache[b["id"]].get("v", 1) < 2 and len(cache[b["id"]].get("syn") or []) > 1))]
    todo.sort(key=lambda b: (b["id"] in cache, b.get("status") in ("dead",), b.get("last_action_date") or ""), reverse=False)
    got = 0
    for b in todo[:limit]:
        xml_text = ilga_status_xml(b["id"])
        if xml_text is None:
            continue
        syn = parse_synopses(xml_text)
        cache[b["id"]] = {"action": b.get("last_action_date") or "", "fetched": TODAY, "syn": syn, "v": 2}
        got += 1
        time.sleep(0.15)
    if got:
        save(path, cache, compact=True)
    log(f"Illinois synopses: fetched {got}, cached {len(cache)}")
    applied = 0
    for b in bills.values():
        c = cache.get(b["id"])
        if not c or not c.get("syn"):
            continue
        intro = next((x for x in c["syn"] if not re.search(r"amendment", x["title"], re.I)), c["syn"][0])
        amends = [x for x in c["syn"] if re.search(r"amendment", x["title"], re.I)]
        if amends:  # only amendments the chamber actually adopted change what the bill does
            acts = " | ".join(a.get("text", "") if isinstance(a, dict) else str(a)
                              for a in load(os.path.join(DETAIL, f"{b['id']}.json"), {}).get("actions", []))
            amends = [x for x in amends if re.search(re.escape(x["title"].strip()) + r"\s*(Adopted|Concur)", acts, re.I)
                      or re.search(r"Amendment No\.\s*(\d+)", x["title"]) and re.search(
                          re.escape(re.sub(r"\s+", " ", x["title"]).strip()) + r"[^|]{0,40}Adopted", acts, re.I)]
        cur = (b.get("summary") or "").strip()
        weak = not cur or cur.lower().rstrip(".") == (b.get("title") or "").lower().rstrip(".") or len(cur) < 60 \
            or cur.upper() == cur
        if weak and not b.get("curated_summary"):
            b["summary"] = intro["text"]
            applied += 1
        b["synopsis_amended"] = {"title": amends[-1]["title"], "text": amends[-1]["text"]} if amends else None
    log(f"Illinois synopses applied to {applied} bills")


def add_us_official_titles(bills, limit=1500):
    """Federal bills with no CRS summary: use the official title ('To amend ... to ...') as the description."""
    if not CG_KEY:
        return
    path = os.path.join(DATA, "us_titles.json")
    cache = load(path, {})
    todo = [b for b in bills.values() if b.get("level") == "US" and b["id"] not in cache
            and (not b.get("summary") or "not yet available" in (b.get("summary") or ""))
            and not re.match(r"^To ", b.get("title") or "")]
    got = 0
    for b in todo[:limit]:
        m = re.match(r"US-(\d+)-([A-Z]+)(\d+)$", b["id"])
        if not m:
            continue
        d = cg(f"/bill/{m.group(1)}/{m.group(2).lower()}/{m.group(3)}/titles") or {}
        off = [t.get("title") for t in d.get("titles", []) if re.search(r"official title", t.get("titleType") or "", re.I)]
        cache[b["id"]] = off[-1] if off else ""
        got += 1
    if got:
        save(path, cache, compact=True)
    for b in bills.values():
        t = cache.get(b["id"])
        if t and b.get("level") == "US":
            b["official_title"] = t
    log(f"Federal official titles: fetched {got}, cached {len(cache)}")


def main():
    prev = load(os.path.join(DATA, "bills.json"), {"meta": {}, "bills": []})
    prev_meta = prev.get("meta", {})
    prev_bills = {b["id"]: b for b in prev.get("bills", [])}
    curated = {c["id"]: c for c in load(os.path.join(DATA, "curated.json"), [])}

    # keep everything we've seen before (older sessions too), except placeholder
    # entries from the legislator map, which are rebuilt below each run
    bills = {k: v for k, v in prev_bills.items() if not v.get("from_legmap")}

    il_i, il_d, il_session = fetch_illinois(prev_meta)
    us_i, us_d, us_info = fetch_federal(prev_bills, prev_meta, {k for k in curated if k.startswith("US-")})

    ga = int(re.sub(r"\D", "", il_session or prev_meta.get("il_session") or "104"))
    try:
        for bid, b in legmap_bills(ga).items():
            if bid not in il_i and (bid not in bills or bills[bid].get("from_legmap")):
                bills[bid] = b
    except Exception as e:
        log(f"legislator-map data not available: {e}")

    for src_i, src_d in ((il_i, il_d), (us_i, us_d)):
        for bid, idx in src_i.items():
            bills[bid] = idx
            save(os.path.join(DETAIL, f"{bid}.json"), src_d[bid], compact=True)

    for bid, cur in curated.items():
        bills[bid] = apply_curated(dict(bills.get(bid, {"id": bid})), cur, live=bid in il_i or bid in us_i)
        dpath = os.path.join(DETAIL, f"{bid}.json")
        if (cur.get("votes") or cur.get("actions")) and bid not in il_i and bid not in us_i \
                and (not os.path.exists(dpath) or load(dpath, {}).get("curated")):
            # seed detail from hand-entered data until the APIs provide the real record
            save(dpath, {"id": bid, "curated": True, "actions": cur.get("actions", []),
                         "sponsors": cur.get("sponsors", []), "votes": cur.get("votes", [])}, compact=True)
            bills[bid]["vote_count"] = len(cur.get("votes", []))
            bills[bid]["committee_votes"] = sum(1 for v in cur.get("votes", []) if v.get("committee"))

    try:
        add_il_synopses(bills)
    except Exception as e:
        log(f"Illinois synopsis step failed: {e}")
    try:
        add_us_official_titles(bills)
    except Exception as e:
        log(f"Federal official title step failed: {e}")

    # derived fields
    il_ended = []
    for b in bills.values():
        # fill basic fields for hand-added bills that only have an id
        mm = re.match(r"(IL|US)-(\d+)-([A-Z]+)(\d+)$", b["id"])
        if mm:
            lvl, sess, typ, num = mm.groups()
            b.setdefault("level", lvl)
            if lvl == "IL":
                b.setdefault("number", f"{typ} {num}")
                b.setdefault("chamber", "IL Senate" if typ.startswith("S") else "IL House")
                b.setdefault("session", f"{sess}th")
                b.setdefault("url", il_bill_url(sess, f"{typ}{num}"))
            else:
                b.setdefault("number", f"{NUM_PREFIX.get(typ, typ)} {num}")
                b.setdefault("chamber", "U.S. Senate" if typ.startswith("S") else "U.S. House")
                b.setdefault("session", f"{sess}th Congress")
        b.setdefault("title", b.get("number", b["id"]))
        b.setdefault("summary", "")
        b["topics"] = topics_with_synopsis(b)
        for t, pat in (("mental-health", MENTAL_HEALTH), ("immigration", IMMIGRATION), ("housing", HOUSING),
                       ("public-unions", PUBLIC_UNIONS)):
            if t not in b["topics"] and re.search(pat, f"{b.get('title', '')} {b.get('summary', '')} {b.get('official_title', '')} {(b.get('synopsis_amended') or {}).get('text', '')}", re.I):
                b["topics"] = b["topics"] + [t]  # also tags bills saved before these topics existed
        if "privatization" in b["topics"] and "housing" in b["topics"] and not re.search(
                TOPICS["privatization"], f"{b.get('title', '')} {b.get('summary', '')}", re.I):
            b["topics"] = [t for t in b["topics"] if t != "privatization"]  # housing vouchers aren't school vouchers
        b["groups"] = groups_for(b["topics"])
        b["sectors"] = curated.get(b["id"], {}).get("sectors") or sectors_for(
            f"{b.get('title', '')} {b.get('summary', '')} {b.get('last_action', '')}", b.get("level"))
        b["status_label"] = STATUS_LABEL.get(b.get("status", "introduced"), b.get("status", ""))
        origin = "Senate" if re.search(r"^(S|SB|SJR|S\.)", (b.get("number") or "").replace(" ", "")) else "House"
        if b.get("status") in ("passed-both", "to-executive", "law", "vetoed"):
            b["passed"] = ["House", "Senate"]
        elif b.get("status") == "passed-one" and not b.get("passed"):
            b["passed"] = [origin]
        b["origin"] = origin
        mm = re.match(r"US-(\d+)-([A-Z]+)(\d+)$", b["id"])
        if mm and not b.get("url") and mm.group(2) in CG_TYPE_PATH:
            b["url"] = f"https://www.congress.gov/bill/{mm.group(1)}th-congress/{CG_TYPE_PATH[mm.group(2)]}/{mm.group(3)}"
        b["has_detail"] = os.path.exists(os.path.join(DETAIL, f"{b['id']}.json"))
        # Bills whose session has ended without becoming law did not pass (archived).
        if b.get("status") != "law" and session_over(b, il_session, us_info):
            if b.get("status") != "dead":
                b["died_reason"] = "Vetoed and not overridden" if b.get("status") == "vetoed" else "Session ended before it became law"
                b["died_date"] = session_end(b) or TODAY
            b["status"], b["status_label"] = "dead", STATUS_LABEL["dead"]
        b["level"] = b.get("level") or ("IL" if b["id"].startswith("IL") else "US")

    # ISBE / Title 23 rulemaking, linked to the laws they implement
    prev_rules = load(os.path.join(DATA, "rules.json"), {"items": []})
    rules = prev_rules
    if os.environ.get("SKIP_RULES") != "1":
        try:
            rules = fetch_rules(prev_rules)
        except Exception as e:
            log(f"rules check failed: {e}")
    by_pa = {}
    for b in bills.values():
        m = re.search(r"(\d{2,3})-0*(\d{1,4})", b.get("law") or "")
        if b.get("level") == "IL" and m:
            by_pa[f"{int(m.group(1))}-{int(m.group(2))}"] = b["id"]
    for b in bills.values():
        b.pop("rules", None)
    for r in rules.get("items", []):
        r["bills"] = [by_pa[pa] for pa in r.get("public_acts", []) if pa in by_pa]
        for bid in r["bills"]:
            bills[bid].setdefault("rules", []).append(r["id"])
    save(os.path.join(DATA, "rules.json"), rules)

    if os.environ.get("SKIP_ISBE") != "1":
        try:
            save(os.path.join(DATA, "isbe.json"), fetch_isbe(load(os.path.join(DATA, "isbe.json"), {})))
        except Exception as e:
            log(f"ISBE news/meetings check failed: {e}")

    if os.environ.get("SKIP_JCAR") != "1":
        try:
            refresh_jcar()
        except Exception as e:
            log(f"JCAR member refresh failed: {e}")

    if os.environ.get("SKIP_HEARINGS") != "1":
        try:
            save(os.path.join(DATA, "hearings.json"), fetch_hearings(bills, ga))
        except Exception as e:
            log(f"hearing schedule failed: {e}")

    if os.environ.get("SKIP_DC") != "1":
        try:
            congress = (us_info or (None,))[0] or prev_meta.get("congress") or 119
            save(os.path.join(DATA, "dc.json"), fetch_dc(bills, congress))
        except Exception as e:
            log(f"D.C. schedule failed: {e}")

    if os.environ.get("SKIP_SLIPS") != "1":
        try:
            refresh_slip_links(bills, ga)
        except Exception as e:
            log(f"witness slip check failed: {e}")

    # change detection
    changes = load(os.path.join(DATA, "changes.json"), [])
    new_laws = []
    for bid, b in bills.items():
        old = prev_bills.get(bid)
        if old is None:
            continue  # brand-new bills are not "changes" (avoids a flood on first run)
        recent_cut = (NOW - dt.timedelta(days=14)).date().isoformat()
        stale_law = b.get("status") in ("law", "vetoed") and (
            (b.get("law_date") and b["law_date"] < recent_cut) or
            (not b.get("law_date") and (b.get("last_action_date") or "") and b["last_action_date"] < recent_cut))
        if old.get("status") != b.get("status") and b.get("status") in ("law", "vetoed", "passed-one", "passed-both", "to-executive") \
                and not stale_law:
            ch = {"date": TODAY, "id": bid, "number": b.get("number"), "title": b.get("title"),
                  "level": b.get("level"), "status": b["status"], "status_label": b["status_label"],
                  "law": b.get("law"), "url": b.get("url")}
            changes.insert(0, ch)
            if b["status"] == "law":
                new_laws.append(ch)
        for org in ("ift", "aft"):
            if (old.get(org) or {}).get("position") != (b.get(org) or {}).get("position") and (b.get(org) or {}).get("position"):
                changes.insert(0, {"date": TODAY, "id": bid, "number": b.get("number"), "title": b.get("title"),
                                   "level": b.get("level"), "status": "position",
                                   "status_label": f"{org.upper()} position: {b[org]['position']}", "url": b.get("url")})
    prev_stage = {r["id"]: r.get("stage") for r in prev_rules.get("items", [])}
    STAGE_LABEL = {"comment": "ISBE rule proposed - public comment open", "review": "ISBE rule: comment period closed",
                   "jcar": "Rule under JCAR review (second notice)", "done": "Rulemaking finished (adopted or withdrawn)"}
    if prev_rules.get("items"):  # skip on the very first run to avoid a flood
        for r in rules.get("items", []):
            if prev_stage.get(r["id"]) != r.get("stage"):
                changes.insert(0, {"date": TODAY, "id": r["id"], "number": (r.get("agency") or "Rule"),
                                   "title": r.get("title"), "level": "RULE", "status": "rule-" + (r.get("stage") or ""),
                                   "status_label": STAGE_LABEL.get(r.get("stage"), r.get("stage")),
                                   "url": r.get("text_url"), "law": ""})
    changes = changes[:300]

    meta = dict(prev_meta)
    meta["updated"] = NOW.isoformat(timespec="minutes")
    meta["sources"] = {"illinois": bool(OS_KEY), "federal": bool(CG_KEY)}
    if il_session:
        meta["il_session"] = il_session
        meta.setdefault("il_last_run", {})[il_session] = TODAY
        prev_q = set((prev_meta.get("il_queries_run") or {}).get(il_session) or [])
        if not prev_q and (prev_meta.get("il_last_run") or {}).get(il_session):
            prev_q = {q for q in IL_QUERIES if q not in NEW_QUERIES}
        meta.setdefault("il_queries_run", {})[il_session] = sorted(prev_q | IL_QUERIES_RUN)
    if us_info:
        meta["congress"] = us_info[0]
        if us_info[1]:  # only advance the cursor if every candidate was processed
            meta.setdefault("us_last_run", {})[str(us_info[0])] = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
            meta["us_relevance_version"] = US_RELEVANCE_VERSION
    meta["topic_labels"] = TOPIC_LABELS
    meta["sector_labels"] = SECTOR_LABELS
    meta["status_labels"] = STATUS_LABEL

    ordered = sorted(bills.values(), key=lambda b: (b.get("last_action_date") or "", b["id"]), reverse=True)
    save(os.path.join(DATA, "bills.json"), {"meta": meta, "bills": ordered}, compact=True)
    save(os.path.join(DATA, "changes.json"), changes)
    save(os.path.join(ROOT, "new_laws.json"), new_laws)
    write_feed(changes)
    log(f"Done: {len(ordered)} bills, {len(new_laws)} new laws, {len(changes)} logged changes")


def write_feed(changes):
    base = SITE_URL or "."
    esc = html.escape
    items = []
    for c in changes[:60]:
        title = f"{c.get('number')}: {c.get('status_label')}" + (f" ({c['law']})" if c.get("law") else "")
        items.append(f"""  <entry>
    <title>{esc(title)}</title>
    <id>{esc(c['id'])}-{esc(c['status'])}-{esc(c['date'])}</id>
    <updated>{esc(c['date'])}T12:00:00Z</updated>
    <link href="{esc(base)}/#bill={esc(c['id'])}"/>
    <summary>{esc((c.get('title') or '')[:300])}</summary>
  </entry>""")
    feed = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Illinois Education Bill Tracker - status changes</title>
  <id>{esc(base)}/feed.xml</id>
  <updated>{NOW.strftime('%Y-%m-%dT%H:%M:%SZ')}</updated>
  <link href="{esc(base)}/"/>
{chr(10).join(items)}
</feed>
"""
    with open(os.path.join(ROOT, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(feed)


if __name__ == "__main__":
    if "--synopses-only" in sys.argv:
        bj = load(os.path.join(DATA, "bills.json"), {"meta": {}, "bills": []})
        bills = {b["id"]: b for b in bj["bills"]}
        add_il_synopses(bills)
        add_us_official_titles(bills)
        for b in bills.values():
            b["topics"] = topics_with_synopsis(b)
            b["groups"] = groups_for(b["topics"])
        for b in bills.values():  # tag topics that depend on the fuller text
            txt = f"{b.get('title', '')} {b.get('summary', '')} {b.get('official_title', '')} {(b.get('synopsis_amended') or {}).get('text', '')}"
            for t, pat in (("public-unions", PUBLIC_UNIONS),):
                if t not in (b.get("topics") or []) and re.search(pat, txt, re.I):
                    b["topics"] = (b.get("topics") or []) + [t]
        bj.setdefault("meta", {})["topic_labels"] = TOPIC_LABELS
        bj["bills"] = list(bills.values())
        save(os.path.join(DATA, "bills.json"), bj, compact=True)
        sys.exit(0)
    if "--isbe-only" in sys.argv:
        save(os.path.join(DATA, "isbe.json"), fetch_isbe(load(os.path.join(DATA, "isbe.json"), {})))
        try:  # new ISBE rules and stage changes show up twice a day, not only overnight
            prev_rules = load(os.path.join(DATA, "rules.json"), {})
            new_rules = fetch_rules(prev_rules)
            if new_rules.get("items") or not prev_rules.get("items"):
                save(os.path.join(DATA, "rules.json"), new_rules)
                # log stage changes here too, so the nightly run doesn't miss them
                prev_stage = {r["id"]: r.get("stage") for r in prev_rules.get("items", [])}
                label = {"comment": "ISBE rule proposed - public comment open", "review": "ISBE rule: comment period closed",
                         "jcar": "Rule under JCAR review (second notice)", "done": "Rulemaking finished (adopted or withdrawn)"}
                ch = load(os.path.join(DATA, "changes.json"), [])
                added = 0
                if prev_rules.get("items"):
                    for r in new_rules.get("items", []):
                        if prev_stage.get(r["id"]) != r.get("stage"):
                            ch.insert(0, {"date": TODAY, "id": r["id"], "number": r.get("agency") or "Rule",
                                          "title": r.get("title"), "level": "RULE", "status": "rule-" + (r.get("stage") or ""),
                                          "status_label": label.get(r.get("stage"), r.get("stage")),
                                          "url": r.get("text_url"), "law": ""})
                            added += 1
                if added:
                    save(os.path.join(DATA, "changes.json"), ch[:300])
        except Exception as e:
            log(f"ISBE rules check failed: {e}")
    else:
        main()
