import logging
import os
import re
import time
import difflib
import unicodedata
from datetime import datetime, timedelta, timezone
import requests

USER_AGENT = "ProofSource/5.0 (https://proofsource.toolforge.org; User:MS_Sakib)"


def ascii_digits(s) -> str:
    """The same text with every script's decimal digits as 0-9 ("১২" -> "12"). Superscripts and the like stay
    as they are: they are not decimal digits."""
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in str(s or ""))


def _ascii_int(s) -> bool:
    """Only plain 0-9 (str.isdigit() also accepts superscripts, which int() rejects)."""
    return bool(s) and s.isascii() and s.isdigit()


def _title_key(name: str) -> str:
    n = re.sub(r"[\s_]+", " ", unicodedata.normalize("NFC", str(name or ""))).strip()
    return n[:1].upper() + n[1:]


def page_number_of(title: str, base_name: str):
    """Page number of a page of this book, or None for anything else below the same name (Book.pdf/12/notes,
    Book.pdf/012). Many wikis write the number in their own digits: পাতা:Book.pdf/১২ on bn.wikisource."""
    head, slash, tail = str(title or "").rpartition("/")
    if not slash or not tail.isdecimal() or not (tail.isascii() or not any(ch.isascii() for ch in tail)):
        return None
    number = ascii_digits(tail)
    if number.startswith("0") or len(number) > 6:
        return None
    base = _title_key(base_name)
    if _title_key(head) != base and _title_key(head.partition(":")[2]) != base:
        return None
    return int(number)


_BIDI_MARKS = dict.fromkeys(map(ord, "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"))


def canonical_username(name) -> str:
    """MediaWiki canonical form: Unicode NFC (so a typed ড়/ঢ়/য় becomes base letter + nukta, as the wiki
    stores it), invisible direction marks removed, '_' and odd spaces -> ' ', single spaces, first letter
    upper-case. Usernames are case-sensitive after the first letter, so 'MS Sakib' != 'Ms sakib'."""
    n = unicodedata.normalize("NFC", str(name or "")).translate(_BIDI_MARKS)
    n = re.sub(r"[\s_]+", " ", n).strip()
    if not n:
        return ""
    first = n[0].upper()
    if len(first) != 1 or "\u10d0" <= n[0] <= "\u10ff":      # like MediaWiki: "ß" and Georgian letters stay as they are
        first = n[0]
    return first + n[1:]


def _load_super_admins() -> frozenset:
    raw = os.environ.get("PROOFSOURCE_SUPER_ADMINS", "MS Sakib")
    return frozenset(canonical_username(u) for u in raw.split(",") if u.strip())


# Tool admins. Matched EXACTLY (canonical form), never case-insensitively, so a look-alike
# account such as "Ms sakib" can never gain tool-admin rights.
SUPER_ADMINS = _load_super_admins()


_admin_provider = None   # set by the app: returns the tool admins stored in the database


def set_admin_provider(fn):
    global _admin_provider
    _admin_provider = fn


def is_super_admin_name(username) -> bool:
    """Root tool admins (PROOFSOURCE_SUPER_ADMINS) plus the tool admins added from the UI."""
    if not username:
        return False
    name = canonical_username(username)
    if name in SUPER_ADMINS:
        return True
    if _admin_provider is not None:
        try:
            return name in _admin_provider()
        except Exception:
            return False
    return False


def global_account_exists(username: str):
    """True / False from Meta-Wiki's global account list; None when it cannot be checked."""
    try:
        res = requests.get("https://meta.wikimedia.org/w/api.php", params={
            "action": "query", "meta": "globaluserinfo", "guiuser": username, "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=8).json()
        info = res.get("query", {}).get("globaluserinfo", {})
        if "missing" in info:
            return False
        if info.get("name"):
            return True
    except Exception:
        pass
    return None


# Only Wikisource wikis may be contacted. This blocks SSRF and, above all, prevents a contest
# pointing at a foreign server that would receive reviewers' OAuth tokens or lie about who is
# a sysop there.
WIKISOURCE_DOMAIN_RE = re.compile(r"^(?:[a-z0-9-]{1,30}\.)?wikisource\.org$")


def normalize_wiki_domain(raw):
    """Returns the clean domain (e.g. 'bn.wikisource.org') or None if it is not a Wikisource."""
    d = str(raw or "").strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.rstrip("/")
    return d if WIKISOURCE_DOMAIN_RE.match(d) else None


def is_valid_wiki_domain(raw) -> bool:
    return normalize_wiki_domain(raw) is not None


# ---------------------------------------------------------------------------
#  The list of Wikisource wikis
#  Taken live from Meta-Wiki's site matrix, so a newly created Wikisource shows up in the
#  contest form without any change to this tool. The short list below is only the fallback
#  for the first minutes after a restart with Meta unreachable; whatever happens, any
#  "<code>.wikisource.org" domain typed by hand is accepted too (see WIKISOURCE_DOMAIN_RE).
# ---------------------------------------------------------------------------
SITEMATRIX_API = "https://meta.wikimedia.org/w/api.php"
WIKI_LIST_TTL = 24 * 3600        # a fresh list is fetched once a day ...
WIKI_LIST_RETRY = 600            # ... and a failed fetch is retried after ten minutes
MULTILINGUAL_DOMAIN = "wikisource.org"

FALLBACK_WIKISOURCES = [
    ("bn", "বাংলা উইকিসংকলন", "Bangla"), ("en", "English Wikisource", "English"),
    ("hi", "हिन्दी विकिस्रोत", "Hindi"), ("as", "অসমীয়া ৱিকিউৎস", "Assamese"),
    ("or", "ଓଡ଼ିଆ ଉଇକିପାଠାଗାର", "Odia"), ("ta", "தமிழ் விக்கிமூலம்", "Tamil"),
    ("ml", "മലയാളം വിക്കിഗ്രന്ഥശാല", "Malayalam"), ("gu", "ગુજરાતી વિકિસ્રોત", "Gujarati"),
    ("mr", "मराठी विकिस्रोत", "Marathi"), ("te", "తెలుగు వికీసోర్స్", "Telugu"),
    ("kn", "ಕನ್ನಡ ವಿಕಿಸೋರ್ಸ್", "Kannada"), ("pa", "ਪੰਜਾਬੀ ਵਿਕੀਸਰੋਤ", "Punjabi"),
    ("sa", "संस्कृतम् विकिस्रोत", "Sanskrit"), ("fr", "Français Wikisource", "French"),
    ("de", "Deutsch Wikisource", "German"), ("ar", "العربية ويكي مصدر", "Arabic"),
]
_WIKI_LIST = {"at": None, "ok": False, "wikis": None}


def _multilingual_entry() -> dict:
    return {"domain": MULTILINGUAL_DOMAIN, "code": "mul", "label": "Multilingual Wikisource", "name_en": "Multilingual"}


def fallback_wikisources() -> list:
    out = [{"domain": f"{code}.wikisource.org", "code": code, "label": label, "name_en": name_en}
           for code, label, name_en in FALLBACK_WIKISOURCES]
    out.sort(key=lambda w: w["code"])
    return out + [_multilingual_entry()]


def parse_sitematrix(matrix: dict) -> list:
    """Open, public Wikisource wikis out of an `action=sitematrix` answer."""
    found = {}
    for key, group in (matrix or {}).items():
        if key in ("count", "specials") or not isinstance(group, dict):
            continue
        for site in group.get("site") or []:
            if not isinstance(site, dict) or site.get("code") != "wikisource":
                continue
            if "closed" in site or "private" in site or "fishbowl" in site:
                continue
            domain = normalize_wiki_domain(site.get("url"))
            if not domain or domain == MULTILINGUAL_DOMAIN:
                continue
            code = domain.split(".")[0]
            name = str(group.get("name") or code).strip()
            sitename = str(site.get("sitename") or "Wikisource").strip()
            found[domain] = {"domain": domain, "code": code, "label": f"{name} {sitename}"[:120],
                             "name_en": str(group.get("localname") or "").strip()[:80]}
    wikis = sorted(found.values(), key=lambda w: w["code"])
    for site in (matrix or {}).get("specials") or []:
        if isinstance(site, dict) and normalize_wiki_domain(site.get("url")) == MULTILINGUAL_DOMAIN \
                and "closed" not in site:
            wikis.append(_multilingual_entry())
            break
    return wikis


def fetch_wikisources() -> list:
    """Asks Meta-Wiki for every Wikisource. Raises when the answer is unusable."""
    wikis, cont = {}, None
    for _ in range(10):
        params = {"action": "sitematrix", "smtype": "language|special", "smlangprop": "code|name|site|localname",
                  "smsiteprop": "url|sitename|code", "smlimit": "max", "format": "json"}
        if cont:
            params["smcontinue"] = cont
        res = requests.get(SITEMATRIX_API, params=params, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        for w in parse_sitematrix(res.get("sitematrix") or {}):
            wikis[w["domain"]] = w
        cont = (res.get("continue") or {}).get("smcontinue")
        if not cont:
            break
    if len(wikis) < 5:
        raise RuntimeError("site matrix returned no Wikisource list")
    multi = wikis.pop(MULTILINGUAL_DOMAIN, None) or _multilingual_entry()
    return sorted(wikis.values(), key=lambda w: w["code"]) + [multi]


def list_wikisources() -> dict:
    """{"wikis": [...], "live": bool}. Cached per process; never raises and never returns an
    empty list (the last good list, else the built-in fallback, is served when Meta is down)."""
    now = time.monotonic()
    at = _WIKI_LIST["at"]
    fresh = at is not None and now - at < (WIKI_LIST_TTL if _WIKI_LIST["ok"] else WIKI_LIST_RETRY)
    if not fresh:
        try:
            _WIKI_LIST.update(at=now, ok=True, wikis=fetch_wikisources())
        except Exception:
            _WIKI_LIST.update(at=now, ok=False)
    return {"wikis": _WIKI_LIST["wikis"] or fallback_wikisources(), "live": _WIKI_LIST["wikis"] is not None}


PAGEQUALITY_TAG_REGEX = re.compile(r'<pagequality\s+level=["\'](\d)["\']\s+user=["\'](.*?)["\']\s*/>')
_PQ_PREFIX_RE = re.compile(r'<noinclude><pagequality level="(\d)" user="')
_PQ_TAG_END_RE = re.compile(r'"\s*/>')

NS_CACHE = {}
ADMIN_CACHE = {}
BOT_CACHE = {}
ADMIN_CACHE_TTL = 600   # seconds; a removed sysop loses approval rights quickly


def get_api_url(wiki_domain: str) -> str:
    domain = normalize_wiki_domain(wiki_domain)
    if not domain:
        raise ValueError("invalid_wiki_domain")
    return f"https://{domain}/w/api.php"

def parse_wiki_timestamp(ts_str: str) -> datetime:
    if not ts_str:
        return datetime(1970, 1, 1)
    return datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ")

MAX_PAGE_NUMBER = 100000
MAX_EXCLUDED_PAGES = 20000


def parse_excluded_pages_spec(spec: str) -> set:
    result = set()
    if not spec:
        return result
    cleaned = ascii_digits(spec).replace(";", ",").replace("\n", ",").replace("\u2013", "-").replace("\u2014", "-")
    for token in cleaned.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if _ascii_int(bounds[0].strip()) and _ascii_int(bounds[1].strip()):
                start_p = int(bounds[0].strip())
                end_p = int(bounds[1].strip())
                if start_p <= end_p <= MAX_PAGE_NUMBER and (end_p - start_p) <= 5000:
                    result.update(range(start_p, end_p + 1))
        elif _ascii_int(part) and int(part) <= MAX_PAGE_NUMBER:
            result.add(int(part))
        if len(result) > MAX_EXCLUDED_PAGES:
            break
    return result

def parse_excluded_pages_strict(spec: str, max_page: int = 0):
    """Returns (set_of_pages, list_of_invalid_tokens). Accepts '1-5, 12; 20-22'."""
    pages, errors = set(), []
    if not spec or not spec.strip():
        return pages, errors
    for token in re.split(r'[,;\n]+', ascii_digits(spec)):
        part = token.strip().replace("\u2013", "-").replace("\u2014", "-")
        if not part:
            continue
        m = re.fullmatch(r'(\d+)\s*-\s*(\d+)', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b < a or (b - a) > 5000 or b > MAX_PAGE_NUMBER or (max_page and a > max_page):
                errors.append(part)
                continue
            pages.update(range(a, b + 1))
        elif _ascii_int(part) and int(part) >= 1:
            if (max_page and int(part) > max_page) or int(part) > MAX_PAGE_NUMBER:
                errors.append(part)
                continue
            pages.add(int(part))
        else:
            errors.append(part[:40])
        if len(pages) > MAX_EXCLUDED_PAGES or len(errors) > 50:
            errors.append("too_many")
            break
    return pages, errors

def is_user_wiki_admin(wiki_domain: str, username: str) -> bool:
    if not username:
        return False
    u_clean = canonical_username(username)
    if is_super_admin_name(u_clean):
        return True
    if not is_valid_wiki_domain(wiki_domain):
        return False
    cache_key = f"{normalize_wiki_domain(wiki_domain)}:{u_clean}"
    hit = ADMIN_CACHE.get(cache_key)
    if hit and time.monotonic() - hit[1] < ADMIN_CACHE_TTL:
        return hit[0]
    api_url = get_api_url(wiki_domain)
    try:
        res = requests.get(api_url, params={
            "action": "query",
            "list": "users",
            "ususers": u_clean,
            "usprop": "groups",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=8).json()
        users = res.get("query", {}).get("users", [])
        if users:
            groups = set(users[0].get("groups", []))
            is_sysop = bool(groups.intersection({"sysop", "bureaucrat", "steward"}))
            ADMIN_CACHE[cache_key] = (is_sysop, time.monotonic())
            return is_sysop
    except Exception:
        pass
    # unknown user or wiki unreachable: remember "no" for a minute, so a slow or broken wiki
    # is not asked again on every request
    ADMIN_CACHE[cache_key] = (False, time.monotonic() - ADMIN_CACHE_TTL + 60)
    return False

class BotCheckFailed(Exception):
    """The wiki could not say whether some users are bots (raised only with strict=True)."""


BOT_RETRY_SECONDS = 60
BOT_CACHE_TTL = 6 * 3600     # an account can get or lose the bot flag while the tool keeps running
_BOT_FAILED_AT = {}     # wiki -> when its last bot check failed (display only; a sync always asks)


def _cached_bot_flag(wiki_domain: str, username: str):
    """True/False when known and recent, else None."""
    hit = BOT_CACHE.get(f"{wiki_domain}:{username.lower()}")
    return hit[0] if hit and time.monotonic() - hit[1] < BOT_CACHE_TTL else None


def bot_flags_missing(wiki_domain: str, usernames) -> bool:
    return any(u and _cached_bot_flag(wiki_domain, u) is None for u in usernames)


def identify_bot_users(wiki_domain: str, usernames: list, strict: bool = False) -> set:
    """Lower-case names of the given users that are in the wiki's bot group. With strict=True a
    failed request raises BotCheckFailed instead of silently reporting "no bots"."""
    bots = set()
    to_check = []
    for u in set(usernames):
        if not u:
            continue
        flag = _cached_bot_flag(wiki_domain, u)
        if flag is None:
            to_check.append(u)
        elif flag:
            bots.add(u.lower())

    if to_check and not strict and time.monotonic() - _BOT_FAILED_AT.get(wiki_domain, -1e9) < BOT_RETRY_SECONDS:
        return bots     # the wiki just failed to answer: do not make every page view wait for it again

    api_url = get_api_url(wiki_domain)
    for i in range(0, len(to_check), 40):
        batch = to_check[i:i+40]
        try:
            res = requests.get(api_url, params={
                "action": "query",
                "list": "users",
                "ususers": "|".join(batch),
                "usprop": "groups",
                "format": "json"
            }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
            if "query" not in res:      # an error answer (rate limit, maintenance) says nothing about anybody
                raise RuntimeError(str((res.get("error") or {}).get("code") or "no answer"))
            now = time.monotonic()
            answered = set()
            for u_obj in res["query"].get("users", []):
                name = u_obj.get("name", "")
                groups = set(u_obj.get("groups", []))
                is_bot = "bot" in groups
                BOT_CACHE[f"{wiki_domain}:{name.lower()}"] = (is_bot, now)
                answered.add(name.lower())
                if is_bot:
                    bots.add(name.lower())
            for u in batch:             # names the wiki spells differently are not asked again on every view
                if u.lower() not in answered:
                    BOT_CACHE[f"{wiki_domain}:{u.lower()}"] = (False, now)
            _BOT_FAILED_AT.pop(wiki_domain, None)
        except Exception:
            if strict:
                raise BotCheckFailed(wiki_domain)
            _BOT_FAILED_AT[wiki_domain] = time.monotonic()
            break
    return bots


def _rename_names(entry: dict):
    """(old, new) from one renameuser log entry, whatever the log format version."""
    prm = entry.get("params") or {}
    old = prm.get("olduser") or prm.get("4::olduser")
    new = prm.get("newuser") or prm.get("5::newuser")
    if not old:
        title = entry.get("title") or ""
        old = title.split(":", 1)[1] if ":" in title else ""
    return canonical_username(old), canonical_username(new)


def fetch_user_renames(wiki_domain: str, since: datetime, max_requests: int = 20):
    """Account renames on this wiki since `since` (oldest first), from its renameuser log. Global
    renames are logged on every wiki where the account exists, so this covers them too.
    Returns (renames, complete, last_timestamp); renames = [{"old", "new", "time", "log_id"}]."""
    api_url = get_api_url(wiki_domain)
    params = {"action": "query", "list": "logevents", "letype": "renameuser", "ledir": "newer",
              "lestart": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "lelimit": 500,
              "leprop": "ids|title|timestamp|details", "format": "json", "formatversion": 2}
    out, last = [], since
    for _ in range(max_requests):
        try:
            res = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=15).json()
        except Exception:
            return out, False, last
        if "error" in res:
            return out, False, last
        for e in res.get("query", {}).get("logevents", []):
            if e.get("actionhidden") or e.get("suppressed"):
                continue
            old, new = _rename_names(e)
            ts = parse_wiki_timestamp(e.get("timestamp"))
            last = max(last, ts)
            if old and new and old != new:
                out.append({"old": old, "new": new, "time": ts, "log_id": e.get("logid")})
        cont = res.get("continue")
        if not cont:
            return out, True, last
        params.update(cont)
    return out, False, last


def user_exists(wiki_domain: str, usernames: list) -> dict:
    """{name: True/False} for the given users on this wiki; names the wiki could not answer for
    are left out (a failed request answers nothing)."""
    out = {}
    names = [canonical_username(u) for u in set(usernames) if u]
    api_url = get_api_url(wiki_domain)
    for i in range(0, len(names), 40):
        try:
            res = requests.get(api_url, params={"action": "query", "list": "users", "ususers": "|".join(names[i:i + 40]),
                                                "format": "json", "formatversion": 2},
                               headers={"User-Agent": USER_AGENT}, timeout=10).json()
        except Exception:
            continue
        for u in res.get("query", {}).get("users", []):
            out[canonical_username(u.get("name"))] = not u.get("missing") and not u.get("invalid")
    return out

def get_namespace_prefixes(wiki_domain: str) -> dict:
    if wiki_domain in NS_CACHE:
        return NS_CACHE[wiki_domain]
    api_url = get_api_url(wiki_domain)
    is_bn = wiki_domain.startswith("bn.")
    prefixes = {
        "page": "পাতা" if is_bn else "Page",
        "index": "নির্ঘণ্ট" if is_bn else "Index",
        "file": "চিত্র" if is_bn else "File",
        "page_ns_id": 104,
        "index_ns_id": 106,
        "all_index": ["Index", "নির্ঘণ্ট", "सूची", "Индекс", "Indice", "Livre"],
        "all_page": ["Page", "পাতা", "पृष्ठ", "Страница", "Pagina"],
        "resolved": False,   # True once the wiki's own siteinfo was read (the ids above are only guesses)
    }
    try:
        res = requests.get(api_url, params={
            "action": "query",
            "meta": "siteinfo",
            "siprop": "namespaces|namespacealiases",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        ns = res.get("query", {}).get("namespaces", {})
        for _, ns_obj in ns.items():
            canonical = ns_obj.get("canonical", "")
            content_model = ns_obj.get("defaultcontentmodel", "")
            local_name = ns_obj.get("*", "")
            ns_id = ns_obj.get("id")
            if canonical == "Page" or content_model == "proofread-page" or local_name in ("পাতা", "Page"):
                prefixes["page"] = local_name or "Page"
                prefixes["page_ns_id"] = int(ns_id)
                if local_name and local_name not in prefixes["all_page"]:
                    prefixes["all_page"].append(local_name)
            elif canonical == "Index" or content_model == "proofread-index" or local_name in ("নির্ঘণ্ট", "Index"):
                prefixes["index"] = local_name or "Index"
                prefixes["index_ns_id"] = int(ns_id)
                if local_name and local_name not in prefixes["all_index"]:
                    prefixes["all_index"].append(local_name)
            elif ns_id == 6 and local_name:
                prefixes["file"] = local_name
        if ns:
            prefixes["resolved"] = True
            NS_CACHE[wiki_domain] = prefixes
    except Exception:
        pass
    return prefixes

def extract_base_book_name(wiki_domain: str, raw_title: str) -> str:
    title = raw_title.strip()
    prefixes = get_namespace_prefixes(wiki_domain)
    known = prefixes["all_index"] + prefixes["all_page"] + ["File", "চিত্র", "Image", "প্রবেশদ্বার", "Portal"]
    for p in known:
        if title.lower().startswith(p.lower() + ":"):
            title = title.split(":", 1)[1].strip()
            break
    if ":" in title and title.split(":", 1)[0] in known:
        title = title.split(":", 1)[1].strip()
    return _title_key(title)        # one spelling per book, as the wiki has it (Foo_bar.pdf = foo bar.pdf = Foo bar.pdf)

def normalize_index_title(wiki_domain: str, raw_title: str) -> str:
    prefixes = get_namespace_prefixes(wiki_domain)
    base = extract_base_book_name(wiki_domain, raw_title)
    return f"{prefixes['index']}:{base}"

def _split_proofread_page(text: str):
    """Linear-time equivalent of the old regex
    ^<noinclude><pagequality level="(\\d)" user="(.*?)"\\s*/>(.*?)</noinclude>(.*?)<noinclude>(.*?)</noinclude>$
    (DOTALL). The regex backtracked cubically on pages with many <noinclude> tags, so one crafted
    page on a wiki could freeze a worker during sync (ReDoS)."""
    m = _PQ_PREFIX_RE.match(text)
    if not m:
        return None
    end_tag = _PQ_TAG_END_RE.search(text, m.end())
    if not end_tag:
        return None
    user = text[m.end():end_tag.start()]
    h_start = end_tag.end()
    h_end = text.find("</noinclude>", h_start)
    if h_end < 0:
        return None
    b_start = h_end + len("</noinclude>")
    b_end = text.find("<noinclude>", b_start)
    if b_end < 0:
        return None
    f_start = b_end + len("<noinclude>")
    if not text.endswith("</noinclude>") or len(text) - len("</noinclude>") < f_start:
        return None
    return {
        "level": int(m.group(1)),
        "user": user,
        "header": text[h_start:h_end],
        "body": text[b_start:b_end],
        "footer": text[f_start:len(text) - len("</noinclude>")],
    }


def parse_proofread_page(wikitext: str) -> dict:
    text = (wikitext or "").strip()
    parsed = _split_proofread_page(text)
    if parsed:
        return parsed
    tag_match = PAGEQUALITY_TAG_REGEX.search(text)
    if tag_match:
        return {
            "level": int(tag_match.group(1)),
            "user": tag_match.group(2),
            "header": "",
            "body": PAGEQUALITY_TAG_REGEX.sub("", text).replace("<noinclude>", "").replace("</noinclude>", "").strip(),
            "footer": ""
        }
    return {"level": 1, "user": "", "header": "", "body": text, "footer": ""}

def build_proofread_wikitext(level: int, username: str, header: str, body: str, footer: str) -> str:
    level = int(level)
    if level not in (0, 1, 2, 3, 4):
        raise ValueError("invalid_level")
    user = str(username or "").replace('"', "&quot;")   # keep the attribute well-formed
    return f'<noinclude><pagequality level="{level}" user="{user}" />{header}</noinclude>{body}<noinclude>{footer}</noinclude>'

def fetch_index_page_count(wiki_domain: str, base_name: str) -> int:
    api_url = get_api_url(wiki_domain)
    try:
        res = requests.get(api_url, params={
            "action": "query",
            "titles": f"File:{base_name}",
            "prop": "imageinfo",
            "iiprop": "dimensions|size",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        pages = res.get("query", {}).get("pages", {})
        for _, pdata in pages.items():
            ii = pdata.get("imageinfo", [{}])[0]
            if "pagecount" in ii:
                return int(ii["pagecount"])
    except Exception:
        pass
    return count_index_pages(wiki_domain, base_name)


def count_index_pages(wiki_domain: str, base_name: str) -> int:
    """Books that are not one PDF/DjVu file (an index built from separate images) have no page
    count on the file: ask ProofreadPage for the pages of the index instead. 0 when unknown."""
    try:
        prefixes = get_namespace_prefixes(wiki_domain)
        res = requests.get(get_api_url(wiki_domain), params={
            "action": "query", "list": "proofreadpagesinindex",
            "prppiititle": f"{prefixes['index']}:{base_name}", "prppiiprop": "ids", "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=15).json()
        pages = res.get("query", {}).get("proofreadpagesinindex")
        return len(pages) if isinstance(pages, list) else 0
    except Exception:
        return 0


def search_index_titles(wiki_domain: str, query: str, limit: int = 10) -> list:
    """Index pages whose name starts with `query` (suggestions while typing a book name)."""
    prefixes = get_namespace_prefixes(wiki_domain)
    base = extract_base_book_name(wiki_domain, query)
    if not base:
        return []
    res = requests.get(get_api_url(wiki_domain), params={
        "action": "query", "list": "prefixsearch", "pssearch": f"{prefixes['index']}:{base}",
        "psnamespace": prefixes["index_ns_id"], "pslimit": max(1, min(int(limit), 20)), "format": "json"
    }, headers={"User-Agent": USER_AGENT}, timeout=8).json()
    return [str(p.get("title")) for p in res.get("query", {}).get("prefixsearch", []) if p.get("title")]


def index_info(wiki_domain: str, raw_title: str) -> dict:
    """Does this index exist on the wiki, and how many pages does the book have?"""
    prefixes = get_namespace_prefixes(wiki_domain)
    base = extract_base_book_name(wiki_domain, raw_title)
    title = f"{prefixes['index']}:{base}"
    exists, total = None, 0
    try:
        res = requests.get(get_api_url(wiki_domain), params={
            "action": "query", "titles": f"{title}|File:{base}", "prop": "imageinfo|info",
            "iiprop": "size", "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        for pdata in res.get("query", {}).get("pages", {}).values():
            if pdata.get("ns") == prefixes["index_ns_id"]:
                exists = "missing" not in pdata and "invalid" not in pdata
            ii = (pdata.get("imageinfo") or [{}])[0]
            if "pagecount" in ii:
                total = int(ii["pagecount"])
    except Exception:
        return {"title": title, "base_name": base, "exists": None, "total_pages": 0}
    if exists and not total:
        total = count_index_pages(wiki_domain, base)
    return {"title": title, "base_name": base, "exists": exists, "total_pages": total}

def _content_key(parsed: dict) -> str:
    """Page text without the quality tag; used to detect 'status-only' edits."""
    return "\x00".join([(parsed.get("header") or "").strip(),
                         (parsed.get("body") or "").strip(),
                         (parsed.get("footer") or "").strip()])


def _same(a, b) -> bool:
    return canonical_username(a).lower() == canonical_username(b).lower()


def last_moment(end_time):
    """End times are entered to the minute: "23:59" means up to 23:59:59, not 23:59:00."""
    if end_time is not None and end_time.second == 0 and end_time.microsecond == 0:
        return end_time + timedelta(seconds=59)
    return end_time


ACCEPT_SUMMARY = "Validated via ProofSource ("       # how the edit summary of every accepted page begins


def analyze_page_history(revisions: list, start_time: datetime, end_time: datetime, trusted=None) -> dict:
    """
    Contest eligibility rules (revisions must be oldest -> newest):
      1. The page must be below Proofread (level < 3) when the contest starts. Pages that are
         proofread/validated at that moment never earn proofread credit. A page that was proofread
         earlier but set back below Proofread BEFORE the contest counts as open again: if someone
         changes its text during the contest and proofreads it, they earn it (a status-only flip
         earns nothing, and text changes made before the contest do not count for such a page).
         A page that is first proofread inside the window needs no such history, as before.
      2. Each time the page goes up to Proofread from below is a "proofread claim". A claim counts
         only if its proofreader changed the page text themselves since the page was last opened
         (since it was created, or since it was last set below Proofread) — in the upgrading edit or
         an earlier one. Someone who only flips the status on text written by others gets nothing.
      3. Credit goes to the LAST claim made inside the window. When a proofread page is set back
         below Proofread (reopened) and someone proofreads it again inside the window, the credit
         moves to them. Validated -> Proofread changes are not reopenings and never move credit.
      4. Who reopened it is recorded (see resolve_claims): the proofreader themself or a contest
         reviewer/admin (`trusted`) = "reopened"; anyone else = "takeover", flagged for reviewers.
         If, after an outside reopening, the new claim is only a status flip on the old text, the
         credit returns to the earlier proofreader ("restored"): it is still their text.
      5. The page must still be Proofread/Validated now.
      6. Validation credit is separate from proofread credit: the FIRST time the page ever goes
         from Proofread (3) to Validated (4) must happen inside the window, by someone other than
         the proofreader of the moment, and the page must still be Validated now (checked by the
         caller). It counts even when the page was proofread before the contest.
      7. A claim whose proofreader is the person who set the page below Proofread (reopening a page
         and proofreading it again yourself) is not a new claim. If the page was earned in the contest
         by someone else and that claim was also made inside the window, the page is held for the
         contest admins/reviewers to decide (`needs_decision`): the earlier proofreader, the one who
         reopened it, or nobody. Otherwise the page stays with the earlier proofreader
         ("self_reclaimed"), or nobody earns it (e.g. reopening a page proofread before the contest).
      8. A revision without a <pagequality> tag (broken page markup) does not change the level.
      9. A page raised by the tool itself when a reviewer accepted it (older versions did, after a
         rejection had set it back) is no claim of the reviewer: the last claim stands.
    The result also carries `claims` so the caller can re-decide rule 4 with its own reviewer list.
    """
    end_time = last_moment(end_time)
    seen_any = False
    prev_level = 1
    prev_key = None
    claims = []                   # proofread claims, oldest first
    first_validation = None       # first 3 -> 4 change ever (or a page created straight as 4)
    text_editors = set()          # users who changed the text since the page was last opened
    level_at_start = 1            # the page's level at the moment the contest starts
    last_reopener = None          # who last set the page below Proofread (until the next claim)
    for rev in revisions:          # any iterable: long histories are read page by page, never held in memory
        seen_any = True
        slot = rev.get("slots", {}).get("main", {})
        if "texthidden" in slot or "texthidden" in rev:
            # revision-deleted text: its level and text are unknown, so it changes neither (an
            # empty text here would count as a text change and wrongly satisfy rule 2)
            if parse_wiki_timestamp(rev.get("timestamp")) < start_time:
                level_at_start = prev_level
            continue
        text = slot.get("*", "") or ""
        parsed = parse_proofread_page(text)
        has_tag = "<pagequality" in text
        lvl = parsed["level"] if (has_tag or prev_key is None) else prev_level
        key = _content_key(parsed)
        rev_dt = parse_wiki_timestamp(rev.get("timestamp"))
        # a hidden user name is never taken from the page text: that attribute is free for anyone to write
        actor = rev.get("user") or "Unknown"
        hidden = not rev.get("user")
        # Comparing the stored text itself (not its length): a same-size substitution is a change.
        text_changed = prev_key is None or key != prev_key
        if rev_dt < start_time:
            level_at_start = lvl
        if prev_level >= 3 and lvl < 3:
            # reopened: the next claim must bring its own text changes
            if claims and claims[-1]["reopened_by"] is None:
                claims[-1]["reopened_by"] = actor
            last_reopener = actor
            text_editors = set()
        # On a page that was proofread before the contest and then reopened, only text changes made
        # inside the contest count: the new proofreader has to do the work during the contest.
        proofread_before_start = any(c["proofread_time"] < start_time for c in claims)
        if text_changed and (rev_dt >= start_time or not proofread_before_start):
            text_editors.add(actor.strip().lower())
        comment = str(rev.get("comment") or "")
        if prev_level < 3 and lvl >= 3 and claims and comment.startswith(ACCEPT_SUMMARY):
            # The tool once raised a page that had been set back when a reviewer accepted it: that was the review
            # of the last claim, not a proofread of the reviewer's own (nobody reviews their own pages).
            claims[-1]["reopened_by"] = last_reopener = None
            if lvl == 4 and first_validation is None:
                first_validation = {"user": actor, "time": rev_dt, "proofreader": claims[-1]["proofreader"], "hidden": hidden, "summary": comment}
        elif prev_level < 3 and lvl >= 3:
            claims.append({
                "proofreader": actor,
                "proofread_time": rev_dt,
                "rev_id": rev.get("revid"),
                "in_window": start_time <= rev_dt <= end_time,
                "content_changed": actor.strip().lower() in text_editors,
                "reopened_by": None,
                "opened_by": last_reopener,      # who set it below Proofread before this claim
                "hidden": hidden,                # the user name was hidden on the wiki: nobody can be credited
            })
            last_reopener = None
            if lvl == 4 and first_validation is None:
                first_validation = {"user": actor, "time": rev_dt, "proofreader": actor, "hidden": hidden, "summary": comment}
        elif claims and first_validation is None and prev_level == 3 and lvl == 4:
            first_validation = {"user": actor, "time": rev_dt, "proofreader": claims[-1]["proofreader"], "hidden": hidden, "summary": comment}
        prev_level = lvl
        prev_key = key

    if not seen_any:
        return {"eligible": False}
    current_level = prev_level
    validator = None
    validation_time = None
    # (callers also check that the page is still level 4; nobody validates their own proofread)
    if (first_validation and not first_validation["hidden"] and start_time <= first_validation["time"] <= end_time
            and not _same(first_validation["user"], first_validation["proofreader"])):
        validator = first_validation["user"]
        validation_time = first_validation["time"]

    if level_at_start >= 3:
        # proofread or validated when the contest began: nothing to earn (validation excepted)
        out = {"eligible": False, "reason": "first_proofread_outside_window"}
    else:
        # The page was open (below Proofread) at the start: earlier proofreadings that were reopened
        # before the contest are history and do not count against it.
        claims = [c for c in claims if c["proofread_time"] >= start_time]
        out = resolve_claims(claims, current_level, trusted)
    out.update({"current_level": current_level, "validator": validator, "validation_time": validation_time,
                "validation_summary": first_validation["summary"] if validator else "",      # tells work in the tool
                "claims": [{**c, "proofread_time": c["proofread_time"].isoformat() if c["proofread_time"] else None}
                           for c in claims]})
    return out


def _claim_time(c):
    t = c.get("proofread_time")
    return t if isinstance(t, datetime) or t is None else datetime.fromisoformat(t)


def _claim_credit(c) -> dict:
    return {"proofreader": c["proofreader"], "proofread_time": _claim_time(c), "rev_id": c["rev_id"]}


def _claim_ref(c) -> dict:
    """A claim as stored with a held page (JSON-safe)."""
    t = _claim_time(c)
    return {"user": c["proofreader"], "rev": c["rev_id"], "time": t.isoformat() if t else None}


def resolve_claims(claims: list, current_level: int, trusted=None) -> dict:
    """Decides who gets proofread credit from the page's claims (see analyze_page_history).
    `trusted`: lower-case names of the contest's reviewers/admins, whose reopenings are expected.
    Returns eligible/reason, plus proofreader, proofread_time, rev_id, credit_note
    ('' | 'reopened' | 'takeover' | 'restored' | 'self_reclaimed'), prev_proofreader and reopened_by."""
    trusted = {t.strip().lower() for t in (trusted or ())}
    holder = None       # the claim whose text the page carries: its proofreader earns the page
    flipper = None      # no such claim: the last one that only changed the status
    second = None       # somebody else reopened the page inside the contest and proofread it again themself
    late = None         # the same after the end
    note, prev, by = "", None, None

    for n, c in enumerate(claims):              # oldest first
        opener = (claims[n - 1]["reopened_by"] if n else None) or c.get("opened_by")
        standing = holder or flipper
        if c.get("opened_by") and _same(c["opened_by"], c["proofreader"]):
            # Rule 7: reopening a page and proofreading it again yourself is not a new claim. The reopening is undone:
            # the earlier claim stands. When it is somebody else's, the admins decide who earns the page (inside the
            # contest only). Whoever does it again later, that question stays as it was asked first.
            if not standing or _same(c["proofreader"], standing["proofreader"]) or c.get("hidden"):
                continue
            if not c["in_window"]:
                late = c
            elif holder or c["content_changed"]:
                holder = standing
                if not second or not _same(second["proofreader"], c["proofreader"]):
                    second = c
        elif not c["in_window"]:
            if standing and (not c["content_changed"] or _same(c["proofreader"], standing["proofreader"])):
                # after the end the page was set back and only its status put right again (by anybody), or its own
                # proofreader did it again: the work done inside the contest stands, as it would inside the dates
                continue
            # proofread again by somebody else only after the end: nobody earns it
            return {"eligible": False, "reason": "reverted" if standing else "first_proofread_outside_window"}
        else:
            # reopened by someone other than the standing proofreader or a contest reviewer/admin
            outside = bool(standing and opener) and not _same(opener, standing["proofreader"]) \
                and opener.strip().lower() not in trusted
            if c["content_changed"]:
                moved = standing and not _same(standing["proofreader"], c["proofreader"])
                note, prev, by = ("takeover" if outside else "reopened", standing, opener) if moved else ("", None, None)
                holder, flipper, second = c, None, None
            elif holder and outside:
                # a status-only claim after an outside reopening: the page stays with the person whose text it is
                note, prev, by = "restored", c, opener
            else:
                holder, flipper, second, note, prev, by = None, c, None, "", None, None

    if not holder and not flipper:
        # e.g. a page proofread before the contest, reopened and proofread again by the same person:
        # nothing done in the contest to earn
        return {"eligible": False, "reason": "self_reopened" if claims else "never_proofread"}
    if not holder:
        return {"eligible": False, "reason": "status_only_edit"}
    if current_level < 3:
        return {"eligible": False, "reason": "reverted"}
    if holder.get("hidden"):
        return {"eligible": False, "reason": "hidden_user"}
    out = {**_claim_credit(holder), "eligible": True, "credit_note": note,
           "prev_proofreader": prev["proofreader"] if prev else None, "reopened_by": by}
    again = second or (late if note != "restored" else None)
    if again:
        out.update(credit_note="self_reclaimed", prev_proofreader=again["proofreader"], reopened_by=again["proofreader"])
    if second:
        out.update(needs_decision=True, dispute={"first": _claim_ref(holder), "second": _claim_ref(second)})
    return out


MAX_HISTORY_REVISIONS = 5000


def iter_revision_history(api_url: str, page_title: str, max_revs: int = MAX_HISTORY_REVISIONS):
    """Yields the revisions with content, oldest -> newest, 50 at a time, to the very end of the
    history. Raises on a network/API error, and when a page has more than `max_revs` revisions:
    judging a page on a cut-off history could credit the wrong person, so such a page is left
    untouched (and reported as an incomplete sync) instead."""
    count, cont = 0, None
    while True:
        params = {
            "action": "query", "titles": page_title, "prop": "revisions",
            "rvprop": "ids|timestamp|user|comment|content", "rvslots": "main",
            "rvlimit": 50, "rvdir": "newer", "format": "json"
        }
        if cont:
            params["rvcontinue"] = cont
        res = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=15).json()
        if "error" in res:
            raise RuntimeError(res["error"].get("info", "api error"))
        pages = res.get("query", {}).get("pages", {})
        p_obj = next(iter(pages.values()), {})
        for rev in p_obj.get("revisions", []):
            count += 1
            if count > max_revs:
                raise RuntimeError("history_too_long")
            yield rev
        cont = res.get("continue", {}).get("rvcontinue")
        if not cont:
            return


def fetch_revision_history(api_url: str, page_title: str, max_revs: int = 500) -> list:
    """Oldest -> newest revisions with content (paged), at most `max_revs`. Raises on network/API error."""
    revs, cont = [], None
    while len(revs) < max_revs:
        params = {
            "action": "query", "titles": page_title, "prop": "revisions",
            "rvprop": "ids|timestamp|user|comment|content", "rvslots": "main",
            "rvlimit": 50, "rvdir": "newer", "format": "json"
        }
        if cont:
            params["rvcontinue"] = cont
        res = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=15).json()
        if "error" in res:
            raise RuntimeError(res["error"].get("info", "api error"))
        pages = res.get("query", {}).get("pages", {})
        p_obj = next(iter(pages.values()), {})
        revs.extend(p_obj.get("revisions", []))
        cont = res.get("continue", {}).get("rvcontinue")
        if not cont:
            break
    return revs


def verify_page_in_contest_window(api_url: str, page_title: str, start_time: datetime, end_time: datetime) -> dict:
    try:
        res = analyze_page_history(iter_revision_history(api_url, page_title), start_time, end_time)
        # no revision at all for a page that is listed: the wiki did not really answer
        return res if "current_level" in res else {"eligible": False, "error": True}
    except Exception as e:
        if str(e) == "history_too_long":
            logging.getLogger("proofsource").warning("history of %s is longer than %s revisions; page skipped",
                                                     page_title, MAX_HISTORY_REVISIONS)
        return {"eligible": False, "error": True}


class WikiUnavailable(Exception):
    """The wiki could not be read completely (raised where a partial answer would mislead)."""


def list_book_pages(wiki_domain: str, base_name: str, deadline: float = None):
    """Every page of a book with its latest revision and level, up to 500 per request and without the texts:
    ({number: {"title", "rev", "time", "level"}}, complete). level is None when the wiki did not tell it."""
    prefixes = get_namespace_prefixes(wiki_domain)
    if not prefixes.get("resolved"):
        # The Page namespace id differs between wikis (104, 102, 108, ...). Listing a guessed
        # namespace would find nothing and look like every page had gone, so read nothing now.
        return {}, False
    api_url = get_api_url(wiki_domain)
    base_params = {
        "action": "query",
        "generator": "allpages",
        "gapfilterredir": "nonredirects",   # a moved index leaves #REDIRECT pages behind: not pages of the book
        "gapnamespace": prefixes["page_ns_id"],
        "gapprefix": f"{base_name}/",
        "gaplimit": "max",
        "prop": "revisions|proofread",
        "rvprop": "ids|timestamp",
        "format": "json"
    }
    found, cont = {}, {}
    while True:
        if deadline is not None and time.monotonic() > deadline:
            return found, False
        try:
            res = requests.get(api_url, params={**base_params, **cont}, headers={"User-Agent": USER_AGENT}, timeout=20).json()
        except Exception:
            return found, False
        if "error" in res:
            return found, False
        for pdata in (res.get("query", {}).get("pages") or {}).values():
            title = pdata.get("title", "")
            number = page_number_of(title, base_name)
            if number is None:
                continue
            old = found.get(number)
            if old and old["title"] != title and not old["title"].rpartition("/")[2].isascii():
                continue        # both Book.pdf/12 and Book.pdf/১২ exist: the wiki itself uses the one in its own digits
            d = found[number] = old if old and old["title"] == title else {"title": title, "rev": None, "time": None, "level": None}
            rev = (pdata.get("revisions") or [None])[0]
            if rev:             # an answer cut off by a size limit brings the rest of a page with the next request
                d["rev"], d["time"] = rev.get("revid"), parse_wiki_timestamp(rev.get("timestamp"))
            if "quality" in (pdata.get("proofread") or {}):
                d["level"] = int(pdata["proofread"]["quality"])
        nxt = res.get("continue") or {}
        if not nxt or nxt == cont:
            return found, not nxt and all(d["rev"] for d in found.values())
        cont = nxt


class PageLevels(dict):
    """{page number: level}; `titles` = the real title of each existing page."""
    titles = {}


def fetch_all_existing_page_levels(wiki_domain: str, base_name: str) -> dict:
    """Levels of the pages that exist on the wiki. Raises WikiUnavailable when they could not all be read: with
    a partial list, proofread pages would look free."""
    found, complete = list_book_pages(wiki_domain, base_name, time.monotonic() + 20)
    if not complete:
        raise WikiUnavailable(wiki_domain)
    levels = PageLevels({n: 3 if d["level"] is None else d["level"] for n, d in found.items()})
    levels.titles = {n: d["title"] for n, d in found.items()}
    return levels


_ZERO_DIGIT = {}        # wiki -> its own digit zero ("০"), or "0"


def page_title_for(wiki_domain: str, base_name: str, number: int, known_titles=None) -> str:
    """Title of a page that may not exist yet, with the number in the digits this wiki uses for its pages."""
    zero = None
    for t in (known_titles or {}).values():
        last = t[-1:]
        if last.isdecimal():
            zero = chr(ord(last) - unicodedata.decimal(last))
            if zero != "0":
                break
    if zero is None:
        zero = _ZERO_DIGIT.get(wiki_domain)
    if zero is None:
        zero = "0"
        try:
            res = requests.get(get_api_url(wiki_domain), params={
                "action": "expandtemplates", "text": "{{formatnum:10|NOSEP}}", "prop": "wikitext", "format": "json"
            }, headers={"User-Agent": USER_AGENT}, timeout=8).json()
            text = str(res["expandtemplates"]["wikitext"])
            if len(text) == 2 and text.isdecimal():
                zero = _ZERO_DIGIT[wiki_domain] = text[1]
        except Exception:
            pass
    digits = "".join(chr(ord(zero) + int(ch)) for ch in str(number))
    return f"{get_namespace_prefixes(wiki_domain)['page']}:{base_name}/{digits}"


def fetch_live_book_pages_from_wiki(wiki_domain: str, base_name: str, start_time: datetime, end_time: datetime,
                                    known_revs: dict = None, deadline: float = None):
    """
    Returns (results, complete).
    - results[page_num] = {...}; pages whose latest revision equals known_revs[page_num]
      are returned as {"unchanged": True, "rev_latest": ...} without extra API calls (incremental sync).
    - complete is False if any API request failed; callers must then NOT treat missing
      pages as removed (prevents wiping points on a network glitch).
    - deadline (time.monotonic() value): stop when it has passed and return what was read so
      far with complete=False. The pages already read keep their revision id, so the next sync
      skips them and carries on from there.
    """
    known_revs = known_revs or {}
    listing, complete = list_book_pages(wiki_domain, base_name, deadline)
    api_url = get_api_url(wiki_domain)
    results = {}
    for page_num in sorted(listing):
        d = listing[page_num]
        title, rev_latest, lvl = d["title"], d["rev"], d["level"]
        if not rev_latest:
            continue
        row = {"page_number": page_num, "page_title": title, "rev_latest": rev_latest}
        if known_revs.get(page_num) == rev_latest:
            results[page_num] = {**row, "unchanged": True}
            continue
        if lvl is not None and lvl < 3:
            results[page_num] = {**row, "level": lvl, "eligible": False}
            continue
        if lvl is not None and d["time"] < start_time:
            # untouched since before the contest: it cannot count, and a page that was listed under
            # other dates is put aside as "outside the dates" (so it returns as it was if they move back)
            results[page_num] = {**row, "level": lvl, "eligible": False, "reason": "first_proofread_outside_window"}
            continue
        if deadline is not None and time.monotonic() > deadline:    # the history walk is the slow part
            complete = False
            continue
        check = verify_page_in_contest_window(api_url, title, start_time, end_time)
        if check.get("error"):
            complete = False
            continue
        if check.get("eligible"):
            results[page_num] = {
                **row,
                "level": check["current_level"],
                "eligible": True,
                "proofreader": check["proofreader"],
                "validator": check.get("validator"),
                "validation_summary": check.get("validation_summary"),
                "rev_id": check["rev_id"],
                "proofread_time": check["proofread_time"],
                "credit_note": check.get("credit_note", ""),
                "prev_proofreader": check.get("prev_proofreader"),
                "reopened_by": check.get("reopened_by"),
                "claims": check.get("claims"),
                "latest_time": d["time"]      # when the page was last edited (a correction keeps the proofread revision)
            }
        else:
            # no proofread credit; may still carry validation-only credit
            results[page_num] = {
                **row,
                "level": check.get("current_level", 1),
                "eligible": False,
                "reason": check.get("reason"),
                "validator": check.get("validator"),
                "validation_summary": check.get("validation_summary"),
                "validation_time": check.get("validation_time"),
                "claims": check.get("claims")
            }
    return results, complete

MAX_DIFF_CHARS = 60000


def compute_word_diff(first_text: str, latest_text: str) -> list:
    if len(first_text or "") > MAX_DIFF_CHARS or len(latest_text or "") > MAX_DIFF_CHARS:
        return []   # difflib is quadratic; very large pages are shown without a word diff
    a = re.split(r'(\s+)', first_text or "")
    b = re.split(r'(\s+)', latest_text or "")
    matcher = difflib.SequenceMatcher(None, a, b)
    tokens = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            tokens.append({"type": "equal", "text": "".join(a[i1:i2])})
        elif tag == 'delete':
            tokens.append({"type": "delete", "text": "".join(a[i1:i2])})
        elif tag == 'insert':
            tokens.append({"type": "insert", "text": "".join(b[j1:j2])})
        elif tag == 'replace':
            tokens.append({"type": "delete", "text": "".join(a[i1:i2])})
            tokens.append({"type": "insert", "text": "".join(b[j1:j2])})
    return tokens

def render_wikitext_preview(wiki_domain: str, page_title: str, level: int, username: str, header: str, body: str, footer: str) -> str:
    api_url = get_api_url(wiki_domain)
    full_text = build_proofread_wikitext(level, username or "User", header, body, footer)
    try:
        res = requests.post(api_url, data={
            "action": "parse",
            "title": page_title,
            "text": full_text,
            "contentmodel": "proofread-page",
            "prop": "text",
            "pst": 1,
            "disableeditsection": 1,
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=12).json()
        return res.get("parse", {}).get("text", {}).get("*", "")
    except Exception:
        return ""

def fetch_page_content_and_image(wiki_domain: str, base_name: str, page_number: int, page_title: str) -> dict:
    api_url = get_api_url(wiki_domain)
    header, body, footer, first_body, rev_id, first_rev_id = "", "", "", "", None, None
    first_user, latest_user = "", ""
    curr_level = 3

    try:
        res_latest = requests.get(api_url, params={
            "action": "query",
            "titles": page_title,
            "prop": "revisions",
            "rvprop": "ids|timestamp|user|content",
            "rvlimit": 1,
            "rvdir": "older",
            "rvslots": "main",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        pages = res_latest.get("query", {}).get("pages", {})
        page_data = next(iter(pages.values()), {})
        revs = page_data.get("revisions", [])
        if revs:
            rev_id = revs[0].get("revid")
            latest_user = revs[0].get("user", "")
            curr_raw = revs[0].get("slots", {}).get("main", {}).get("*", "")
            parsed_curr = parse_proofread_page(curr_raw)
            curr_level = parsed_curr["level"]
            header = parsed_curr["header"]
            body = parsed_curr["body"]
            footer = parsed_curr["footer"]

        res_first = requests.get(api_url, params={
            "action": "query",
            "titles": page_title,
            "prop": "revisions",
            "rvprop": "ids|timestamp|user|content",
            "rvlimit": 1,
            "rvdir": "newer",
            "rvslots": "main",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        f_pages = res_first.get("query", {}).get("pages", {})
        f_data = next(iter(f_pages.values()), {})
        f_revs = f_data.get("revisions", [])
        if f_revs:
            first_rev_id = f_revs[0].get("revid")
            first_user = f_revs[0].get("user", "")
            first_raw = f_revs[0].get("slots", {}).get("main", {}).get("*", "")
            parsed_first = parse_proofread_page(first_raw)
            first_body = parsed_first["body"]
    except Exception:
        pass

    image_url = ""
    try:
        img_res = requests.get(api_url, params={
            "action": "query",
            "titles": f"File:{base_name}",
            "prop": "imageinfo",
            "iiprop": "url",
            "iiurlwidth": 1000,
            "iiurlparam": f"page{page_number}-1000px",
            "format": "json"
        }, headers={"User-Agent": USER_AGENT}, timeout=10).json()
        img_pages = img_res.get("query", {}).get("pages", {})
        img_info = next(iter(img_pages.values()), {}).get("imageinfo", [{}])[0]
        image_url = img_info.get("thumburl") or img_info.get("url") or ""
    except Exception:
        pass

    rendered_html = render_wikitext_preview(wiki_domain, page_title, curr_level, latest_user, header, body, footer)
    diff_tokens = compute_word_diff(first_body, body)

    return {
        "header": header,
        "body": body,
        "footer": footer,
        "first_body": first_body,
        "first_rev_id": first_rev_id,
        "first_user": first_user,
        "diff_tokens": diff_tokens,
        "rendered_html": rendered_html,
        "image_url": image_url,
        "rev_id": rev_id,
        "unread": rev_id is None        # the text above is not the page's: nothing may be edited or saved from it
    }

def edit_wikisource_live(
    wiki_domain: str,
    page_title: str,
    level: int,
    username: str,
    header: str,
    body: str,
    footer: str,
    summary: str,
    oauth_creds: dict = None,
    fetch_existing_if_empty: bool = False,
    base_revid: int = None,
    expect_level: int = None,
    unchanged_since: datetime = None,
) -> dict:
    """Saves a page on the wiki as the logged-in user.
    base_revid: the revision the reviewer was looking at. If the page has changed since, the text on the
      wiki is kept as it is (only the level changes): the reviewer's older copy never overwrites a newer edit.
    expect_level: skip the page (saved_on_wiki False, skipped True) when its current level is another one.
    unchanged_since: (naive UTC) skip the page when it has been edited after that moment."""
    if not oauth_creds or not oauth_creds.get("access_token"):
        return {"saved_on_wiki": False, "error": "Please log in with MediaWiki Login first."}

    api_url = get_api_url(wiki_domain)
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Authorization": "Bearer " + oauth_creds["access_token"]
    })

    try:
        ui_res = s.get(api_url, params={
            "action": "query",
            "meta": "userinfo",
            "uiprop": "rights|groups",
            "format": "json"
        }, timeout=10).json()
        userinfo = ui_res.get("query", {}).get("userinfo", {})
        if "anon" in userinfo or not userinfo.get("name"):
            return {"saved_on_wiki": False, "error": "MediaWiki OAuth session expired. Please log in again."}

        actual_username = userinfo["name"]
        user_rights = set(userinfo.get("rights", []))

        rev_res = s.get(api_url, params={
            "action": "query",
            "titles": page_title,
            "prop": "revisions",
            "rvprop": "ids|timestamp|user|content",      # read as the reviewer, so what is saved is based on what is there now
            "rvlimit": 1,
            "rvslots": "main",
            "format": "json"
        }, timeout=10).json()
        pages = rev_res.get("query", {}).get("pages", {})
        p_obj = next(iter(pages.values()), {})
        revs = p_obj.get("revisions", [])
        slot = revs[0].get("slots", {}).get("main", {}) if revs else {}
        if "*" not in slot or not revs[0].get("revid"):
            # an error answer, a deleted/moved page or hidden text: saving now would blank the page or bring
            # back an old copy of it
            return {"saved_on_wiki": False, "error": (rev_res.get("error") or {}).get("info")
                    or ("The page does not exist on the wiki." if "missing" in p_obj
                        else "Could not read the page from the wiki. Please try again in a moment.")}
        curr_parsed = parse_proofread_page(slot["*"])
        current_revid, text_changed = revs[0]["revid"], False
        if expect_level is not None and curr_parsed["level"] != expect_level:
            return {"saved_on_wiki": False, "skipped": True, "current_level": curr_parsed["level"],
                    "error": "The page is no longer at the expected level on the wiki."}
        edited = (revs[0].get("timestamp") or "").rstrip("Z")
        if unchanged_since and edited and datetime.fromisoformat(edited) > unchanged_since:
            return {"saved_on_wiki": False, "skipped": True, "current_level": curr_parsed["level"],
                    "error": "The page was edited after the review."}
        if level == 4 and curr_parsed["level"] < 3:
            # set back since the tool read it: nothing proofread to validate, and marking it Proofread in the
            # reviewer's name would take the page from its proofreader
            return {"saved_on_wiki": False, "skipped": True, "not_proofread": True, "current_level": curr_parsed["level"],
                    "error": "The page is no longer proofread on the wiki."}
        if level == 1 and curr_parsed["level"] < 3:
            # not proofread any more: there is nothing to undo, and "Without text" or "Problematic" is somebody's work
            return {"saved_on_wiki": False, "current_level": curr_parsed["level"]}
        moved_on = bool(base_revid and int(base_revid) != int(current_revid))
        if level == 1 and moved_on:
            # what the reviewer rejected is not what is there now (the proofreader may have just corrected it)
            return {"saved_on_wiki": False, "skipped": True, "current_level": curr_parsed["level"],
                    "error": "The page was edited after you opened it."}
        if (fetch_existing_if_empty and not body) or moved_on:
            # someone edited the page after the reviewer opened it: keep what is on the wiki now
            text_changed = moved_on and bool(body)
            header = curr_parsed["header"]
            body = curr_parsed["body"]
            footer = curr_parsed["footer"]

        if level == 4 and curr_parsed["level"] == 3:
            if _same(curr_parsed["user"], actual_username) and "pagequality-admin" not in user_rights:
                return {
                    "saved_on_wiki": False,
                    "error": "You cannot validate a page that you proofread yourself."
                }

        # Already validated on the wiki: that validation stays with whoever did it. Nothing is saved
        # unless the reviewer changed the text, and then the page keeps its validator's name.
        quality_user = actual_username
        if level == 4 and curr_parsed["level"] == 4:
            if (header, body, footer) == (curr_parsed["header"], curr_parsed["body"], curr_parsed["footer"]):
                return {"saved_on_wiki": False, "already_validated": True, "current_level": 4}
            quality_user = curr_parsed["user"] or actual_username

        r3 = s.get(api_url, params={"action": "query", "meta": "tokens", "format": "json"}, timeout=10).json()
        csrf_token = r3.get("query", {}).get("tokens", {}).get("csrftoken")
        if not csrf_token or csrf_token == "+\\":
            return {"saved_on_wiki": False, "error": "Could not obtain MediaWiki edit token. Please log in again."}

        full_wikitext = build_proofread_wikitext(level, quality_user, header, body, footer)

        post = {
            "action": "edit",
            "title": page_title,
            "text": full_wikitext,
            "contentmodel": "proofread-page",
            "summary": summary,
            "token": csrf_token,
            "nocreate": 1,                  # a page deleted meanwhile is not created again
            "baserevid": current_revid,     # an edit made while we were saving is an edit conflict, not overwritten
            "format": "json"
        }
        r4 = s.post(api_url, data=post, timeout=15).json()

        if r4.get("edit", {}).get("result") == "Success":
            return {"saved_on_wiki": True, "revid": r4["edit"].get("newrevid"), "user": quality_user, "replaced": current_revid,
                    "level": level, "wiki_text_changed": text_changed,
                    "raised": curr_parsed["level"] != level}      # False: only the text was changed
        err_info = r4.get("error", {}).get("info") or str(r4.get("error") or r4)
        return {"saved_on_wiki": False, "error": err_info}
    except Exception:
        logging.getLogger("proofsource").exception("wiki edit failed on %s", wiki_domain)
        return {"saved_on_wiki": False, "error": "Could not reach the wiki. Please try again in a moment."}


def _comment_key(text: str) -> str:
    """An edit summary as the wiki stores it: Unicode NFC, single spaces."""
    return " ".join(unicodedata.normalize("NFC", text or "").split())


def post_talk_message(wiki_domain: str, target_user: str, subject: str, text: str, oauth_creds: dict = None) -> dict:
    """Adds a new section to 'User talk:<target_user>' on the contest's wiki, as the logged-in reviewer."""
    if not oauth_creds or not oauth_creds.get("access_token"):
        return {"saved_on_wiki": False, "error": "Please log in with MediaWiki Login first."}
    api_url = get_api_url(wiki_domain)
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Authorization": "Bearer " + oauth_creds["access_token"]})
    try:
        r = s.get(api_url, params={"action": "query", "meta": "tokens", "format": "json"}, timeout=10).json()
        token = r.get("query", {}).get("tokens", {}).get("csrftoken")
        if not token or token == "+\\":
            return {"saved_on_wiki": False, "error": "Could not obtain MediaWiki edit token. Please log in again."}
        title, summary = "User talk:" + target_user.strip().replace("_", " "), "/* " + subject + " */ via ProofSource"
        began = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            res = s.post(api_url, data={
                "action": "edit", "title": title, "section": "new", "sectiontitle": subject, "text": text,
                "summary": summary, "token": token, "format": "json"}, timeout=15).json()
        except (requests.RequestException, ValueError):
            # the answer was lost, but the message may be there: a second try would post it twice
            time.sleep(2)
            r = s.get(api_url, params={"action": "query", "prop": "revisions", "titles": title, "rvlimit": 10,
                                       "rvprop": "ids|timestamp|comment", "format": "json"}, timeout=10).json()
            for rev in next(iter(r["query"]["pages"].values())).get("revisions", []):
                if _comment_key(rev.get("comment")) == _comment_key(summary) and parse_wiki_timestamp(rev.get("timestamp")) >= began - timedelta(seconds=30):
                    return {"saved_on_wiki": True, "revid": rev.get("revid")}
            raise
        if res.get("edit", {}).get("result") == "Success":
            return {"saved_on_wiki": True, "revid": res["edit"].get("newrevid")}
        return {"saved_on_wiki": False, "error": res.get("error", {}).get("info") or str(res.get("error") or res)}
    except Exception:
        logging.getLogger("proofsource").exception("talk message failed on %s", wiki_domain)
        return {"saved_on_wiki": False, "error": "Could not reach the wiki. Please try again in a moment."}
