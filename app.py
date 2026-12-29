import os
import re
import csv
import gzip
import io
import json
import base64
import hashlib
import html
import logging
import bisect
import random
import secrets
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import urlencode, quote, urlsplit
import requests
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix
from flask import Flask, abort, g, render_template, request, jsonify, session, redirect, url_for, Response, stream_with_context
from flask.sessions import SecureCookieSessionInterface
from sqlalchemy import func, case, and_, or_
from sqlalchemy.exc import IntegrityError
from models import (db, utcnow, Contest, IndexBook, ContestPage, OAuthLogin, AuditLog, SlugAlias, Hub, Enrollment,
                    ToolAdmin, ToolSetting, UserRename, RenameScan, migrate_schema)
import db_config
import security
from security import limiter
import wiki_engine
from wiki_engine import (
    last_moment,
    SUPER_ADMINS as ROOT_ADMINS,
    is_super_admin_name,
    canonical_username,
    global_account_exists,
    normalize_wiki_domain,
    is_user_wiki_admin,
    identify_bot_users,
    BotCheckFailed,
    fetch_user_renames,
    user_exists,
    parse_excluded_pages_spec,
    parse_excluded_pages_strict,
    extract_base_book_name,
    normalize_index_title,
    get_namespace_prefixes,
    fetch_index_page_count,
    fetch_all_existing_page_levels,
    page_title_for,
    fetch_live_book_pages_from_wiki,
    fetch_page_content_and_image,
    render_wikitext_preview,
    edit_wikisource_live,
    post_talk_message,
    ACCEPT_SUMMARY,
    USER_AGENT
)
import backup_engine
import i18n_tools

def _read_key_file(path: str) -> str:
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return ""


log = logging.getLogger("proofsource")


def _load_secret_key() -> str:
    """Same key for every uWSGI worker: env var first, else a file kept in the tool's home.

    Workers start at the same moment, so the file is published atomically: the key is written to a
    private temp file and hard-linked to its final name (fails if another worker got there first).
    A worker that loses the race reads the winner's key instead of keeping its own."""
    env_key = os.environ.get("SECRET_KEY")
    if env_key:
        return env_key
    key_file = os.path.join(os.path.expanduser("~"), ".proofsource_secret_key")
    k = _read_key_file(key_file)
    if k:
        return k
    k = secrets.token_hex(32)
    tmp = f"{key_file}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        # created 0600 from the start: tool homes on Toolforge are readable by other tools
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(k)
        try:
            os.link(tmp, key_file)      # atomic: the file appears complete, or not at all
        except FileExistsError:
            pass
        except OSError:                 # filesystem without hard links
            if not os.path.exists(key_file):
                os.rename(tmp, key_file)
    except OSError:
        pass
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    for _ in range(20):                 # whoever won, everyone adopts the file's key
        stored = _read_key_file(key_file)
        if stored:
            return stored
        time.sleep(0.05)
    log.warning("could not share a secret key between workers; set SECRET_KEY")
    return k

app = Flask(__name__)
app.json.ensure_ascii = False   # Bangla stays Bangla in JSON (3 bytes per letter instead of a 6-byte escape)
# Toolforge puts a proxy in front of the tool: trust exactly that many hops so request.remote_addr is
# the visitor, not the ingress (rate limits, logs). 0 turns it off (e.g. when running without a proxy).
_PROXY_HOPS = int(os.environ.get("PROOFSOURCE_PROXY_HOPS", "1"))
if _PROXY_HOPS > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_PROXY_HOPS, x_proto=_PROXY_HOPS)
app.secret_key = _load_secret_key()
app.config["SQLALCHEMY_DATABASE_URI"] = db_config.resolve_database_url()
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = db_config.engine_options(app.config["SQLALCHEMY_DATABASE_URI"])
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("PROOFSOURCE_MAX_UPLOAD_MB", "32")) * 1024 * 1024  # backups (parsed in RAM: keep small)
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("PROOFSOURCE_INSECURE_COOKIES") != "1"   # 1 only for local http dev
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)


class _PageSessions(SecureCookieSessionInterface):
    """Files that are the same for everybody never renew the login cookie: a slow one arriving after a login or
    logout would put the old session back, and a shared cache could keep the cookie with the file."""
    SHARED = {"static", "i18n_file", "i18n_script", "ui_script", "ui_part"}

    def should_set_cookie(self, app, session):
        return request.endpoint not in self.SHARED and super().should_set_cookie(app, session)


app.session_interface = _PageSessions()
app.config["FORCED_SYNC_MIN_SECONDS"] = int(os.environ.get("PROOFSOURCE_FORCED_SYNC_SECONDS", "30"))
# A sync inside a web request stops after this many seconds and is continued by the next request,
# so a big book can never run into the web server's time limit. 0 = no limit.
app.config["SYNC_BUDGET_SECONDS"] = float(os.environ.get("PROOFSOURCE_SYNC_SECONDS", "25"))
LOGIN_LIFETIME = app.config["PERMANENT_SESSION_LIFETIME"]

# ---------- MediaWiki OAuth 2.0 ----------
OAUTH2_BASE = os.environ.get("OAUTH2_BASE", "https://meta.wikimedia.org/w/rest.php/oauth2").rstrip("/")
OAUTH2_CLIENT_ID = os.environ.get("OAUTH2_CLIENT_ID", "").strip()
OAUTH2_CLIENT_SECRET = os.environ.get("OAUTH2_CLIENT_SECRET", "").strip()
OAUTH2_REDIRECT_URI = os.environ.get("OAUTH2_REDIRECT_URI", "https://proofsource.toolforge.org/auth/callback").strip()
# PKCE is on by default; set OAUTH2_USE_PKCE=0 only if the Wikimedia consumer ever rejects it.
OAUTH2_USE_PKCE = os.environ.get("OAUTH2_USE_PKCE", "1").strip() != "0"

PUBLIC_HOSTS = frozenset(h for h in [urlsplit(OAUTH2_REDIRECT_URI).netloc.lower()] if h)

db.init_app(app)

def oauth2_configured() -> bool:
    return bool(OAUTH2_CLIENT_ID and OAUTH2_CLIENT_SECRET)

def _token_request(data: dict) -> dict:
    data = dict(data)
    data["client_id"] = OAUTH2_CLIENT_ID
    data["client_secret"] = OAUTH2_CLIENT_SECRET
    r = requests.post(
        OAUTH2_BASE + "/access_token",
        data=data,
        headers={"User-Agent": USER_AGENT},
        timeout=20
    )
    try:
        js = r.json()
    except ValueError:
        raise RuntimeError(f"Token endpoint returned HTTP {r.status_code}: {r.text[:300]}")
    if r.status_code != 200 or "access_token" not in js:
        raise RuntimeError(js.get("error_description") or js.get("message") or js.get("error") or str(js))
    return js

def _fetch_username(access_token: str) -> str:
    headers = {"User-Agent": USER_AGENT, "Authorization": "Bearer " + access_token}
    try:
        r = requests.get(OAUTH2_BASE + "/resource/profile", headers=headers, timeout=15)
        if r.status_code == 200:
            name = r.json().get("username")
            if name:
                return name
    except Exception:
        pass
    # Fallback: ask the API who we are
    r = requests.get(
        "https://meta.wikimedia.org/w/api.php",
        params={"action": "query", "meta": "userinfo", "format": "json"},
        headers=headers,
        timeout=15
    ).json()
    ui = r.get("query", {}).get("userinfo", {})
    if ui.get("name") and "anon" not in ui:
        return ui["name"]
    raise RuntimeError("Could not identify the Wikimedia user from the OAuth 2.0 token.")

def _expiry_from(js: dict):
    try:
        return utcnow() + timedelta(seconds=int(js.get("expires_in", 14400)) - 120)
    except (TypeError, ValueError):
        return None

def _enc(token):
    return security.encrypt_secret(token, app.secret_key)

def _dec(token):
    return security.decrypt_secret(token, app.secret_key)

def get_login_record():
    req = request._get_current_object()
    cached = g.get("login_cache")
    if cached and cached[0] is req:
        return cached[1]
    rec = None
    lid = session.get("login_id")
    if lid and isinstance(lid, str):
        rec = db.session.get(OAuthLogin, lid)
        if rec and rec.created_at and rec.created_at < utcnow() - LOGIN_LIFETIME:
            # server-side expiry: a stolen or forgotten cookie stops working after the session lifetime
            db.session.delete(rec)
            db.session.commit()
            rec = None
    g.login_cache = (req, rec)
    return rec

def get_current_user():
    rec = get_login_record()
    return rec.username if rec else None

def get_valid_access_token():
    rec = get_login_record()
    if not rec:
        return None
    if rec.expires_at and rec.expires_at <= utcnow():
        refresh = _dec(rec.refresh_token)
        if not refresh:
            return None
        try:
            js = _token_request({"grant_type": "refresh_token", "refresh_token": refresh})
        except Exception:
            # another request may have refreshed this login a moment ago (a refresh token works once)
            db.session.commit()         # a new transaction: the old one would go on showing the old token (MariaDB)
            db.session.refresh(rec)
            return _dec(rec.access_token) if rec.expires_at and rec.expires_at > utcnow() else None
        rec.access_token = _enc(js["access_token"])
        rec.refresh_token = _enc(js.get("refresh_token") or refresh)
        rec.expires_at = _expiry_from(js)
        db.session.commit()
    return _dec(rec.access_token)

def purge_expired_logins():
    OAuthLogin.query.filter(OAuthLogin.created_at < utcnow() - LOGIN_LIFETIME).delete(synchronize_session=False)


# ---------- tool admins (root admins from PROOFSOURCE_SUPER_ADMINS + admins added in the UI) ----------
_TOOL_ADMIN_CACHE = {"at": -1e9, "names": frozenset()}
TOOL_ADMIN_CACHE_SECONDS = 30   # other uWSGI workers pick up changes within this time


def _later_names(name: str) -> set:
    """The names an account took after `name`, step by step in time order. A name can have had an earlier owner:
    what was renamed away before this account took the name is somebody else's story, and when the log leaves
    open which of two accounts is meant, the rights go to neither."""
    log_rows = UserRename.query.filter(UserRename.source == "log")
    taken = log_rows.filter(UserRename.new_name == name).order_by(UserRename.renamed_at.desc()).first()
    since, found = taken.renamed_at if taken else None, set()
    for _ in range(5):
        q = log_rows.filter(UserRename.old_name == name)
        if since is not None:
            q = q.filter(UserRename.renamed_at > since)
        rows = q.order_by(UserRename.renamed_at, UserRename.id).all()
        if not rows or (not found and len({r.new_name for r in rows}) > 1):
            break
        name, since = canonical_username(rows[0].new_name), rows[0].renamed_at
        if name in found:
            break
        found.add(name)
    return found


def tool_admin_names() -> frozenset:
    now = time.monotonic()
    if now - _TOOL_ADMIN_CACHE["at"] > TOOL_ADMIN_CACHE_SECONDS:
        names = {canonical_username(u) for (u,) in db.session.query(ToolAdmin.username).all()}
        # A root tool admin (PROOFSOURCE_SUPER_ADMINS) who renamed their account keeps the rights under
        # the new name. Only renames read from a wiki's rename log count (made by stewards), never
        # inferred ones, and names are matched exactly as everywhere else.
        for root in ROOT_ADMINS:
            names |= _later_names(root) - set(ROOT_ADMINS)
        names = frozenset(names)
        _TOOL_ADMIN_CACHE.update(at=now, names=names)
    return _TOOL_ADMIN_CACHE["names"]


def invalidate_tool_admin_cache():
    _TOOL_ADMIN_CACHE.update(at=-1e9, names=frozenset())


wiki_engine.set_admin_provider(tool_admin_names)

def get_oauth_creds() -> dict:
    tok = get_valid_access_token()
    return {"access_token": tok} if tok else {}


# =====================================================================
#  Generic helpers
# =====================================================================

VALID_DECISIONS = {"accepted", "needs_fix", "rejected", "pending_review"}
DT_FMT_IN = "%Y-%m-%dT%H:%M"


def err(code: str, status: int = 400, **extra):
    """Errors carry a stable code; the frontend translates it (i18n), English text is a fallback."""
    body = {"success": False, "error_code": code, "error": extra.pop("message", code.replace("_", " "))}
    body.update(extra)
    return jsonify(body), status


# Column limits (MariaDB rejects over-long values in strict mode; SQLite silently accepted them).
LEN_TITLE, LEN_USERS, LEN_TEXT, LEN_NOTE = 255, 10000, 20000, 500
JURY_MODES = ("accept_reject", "in_app_validate")
REJECT_ACTIONS = ("hold_batch", "instant_revert")


def clip(val, n: int) -> str:
    if isinstance(val, (list, dict)):
        raise ValueError("invalid_value")      # would be stored as the text "['a', 'b']"
    return str(val if val is not None else "").strip()[:n]


MAX_INT = 2**63 - 1
MAX_ID = 2**31 - 1


def to_int(val, default=0, lo=None, hi=None) -> int:
    """Parses user input as an int; raises ValueError('invalid_value') on garbage."""
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ValueError("invalid_value")
    try:
        n = int(val)
    except (TypeError, ValueError, OverflowError):      # OverflowError: Infinity
        raise ValueError("invalid_value")
    n = max(-MAX_INT, min(MAX_INT, n))         # what an integer column holds
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def arg_id(name: str):
    """A number in the address, or None. One beyond any row (the database refuses it) finds nothing."""
    n = request.args.get(name, type=int)
    return n if n is None else min(max(n, 0), MAX_ID)


def json_body() -> dict:
    try:
        data = request.get_json(silent=True)
    except RecursionError:                     # thousands of nested brackets
        data = None
    return data if isinstance(data, dict) else {}


def rate_limit(bucket: str, limit: int, per_seconds: float, user: str = None):
    """Returns an error response when the caller exceeded the limit, else None."""
    who = user or get_current_user()
    key = f"{bucket}:{who.lower()}" if who else f"{bucket}:ip:{request.remote_addr or 'unknown'}"
    if not limiter.hit(key, limit, per_seconds):
        return err("rate_limited", 429)
    return None


def _minute(dt):
    return dt.replace(second=0, microsecond=0)


def parse_dt_in(val):
    if not val:
        return None
    val = str(val).strip().replace("Z", "")
    for fmt in (DT_FMT_IN, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(val, fmt)
        except ValueError:
            continue
        if not 2000 <= dt.year <= 2100:        # a slip of the keyboard; the very last years also overflow in sums
            break
        return dt
    raise ValueError(f"bad datetime: {val}")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def split_users(raw: str) -> list:
    if not raw:
        return []
    names = (re.sub(r"^\s*user\s*:", "", u, flags=re.I).strip() for u in raw.replace("\n", ",").split(","))
    return [u for u in names if u]          # ("User:Ann" pasted from the wiki is Ann)


def with_user(username: str, raw: str = "") -> str:
    """The list with this user in front. A name that contains a comma is legal on the wiki but would read as two
    people in a comma-separated list (and give the second one rights): such a creator is not listed; whoever
    created a contest is its admin anyway."""
    raw = (raw or "").strip().strip(",").strip()
    if not username or "," in username or user_in_list(username, raw):
        return raw
    return f"{username}, {raw}" if raw else username


def user_in_list(username: str, raw: str) -> bool:
    if not username:
        return False
    u_low = canonical_username(username).lower()
    return any(u_low == canonical_username(item).lower() for item in split_users(raw))


def is_contest_admin(contest: Contest, username: str) -> bool:
    if not username:
        return False
    u_low = canonical_username(username).lower()
    if is_super_admin_name(username):
        return True
    if contest.created_by and canonical_username(contest.created_by).lower() == u_low:
        return True
    return user_in_list(username, contest.admins)


def is_reviewer(contest: Contest, username: str) -> bool:
    return bool(username) and (user_in_list(username, contest.juries) or is_contest_admin(contest, username))


def is_super_admin(username: str) -> bool:
    return is_super_admin_name(username)


def is_listed_admin(obj, username: str) -> bool:
    """Admin by name (creator or in the admin list) — super-admin powers are NOT counted here."""
    return bool(username) and (same_user(obj.created_by, username) or user_in_list(username, obj.admins))


def can_delete(obj, username: str) -> bool:
    """Only the tool admin deletes, and only when a listed admin asked for it — or when the
    tool admin is a listed admin of this contest themself."""
    if not is_super_admin(username):
        return False
    return bool(obj.delete_requested_by) or is_listed_admin(obj, username)


def _text_value(value) -> str:
    """A text field of a request: absent is empty, anything but a string is refused (400) instead of crashing."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid_value")
    return value


def as_bool(value, default=False) -> bool:
    """A real boolean (or 0/1, 'true'/'false'); bool("false") would be True, so anything else is refused."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "on"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "0", "no", "off", ""):
        return False
    raise ValueError("invalid_value")


def delete_request_info(obj):
    if not obj.delete_requested_by:
        return None
    return {"by": obj.delete_requested_by, "iso": iso(obj.delete_requested_at), "reason": obj.delete_reason or ""}


def can_approve_contest(contest: Contest, username: str) -> bool:
    if not username:
        return False
    return is_user_wiki_admin(contest.wiki_domain, username)


def excluded_user_keys(contest) -> set:
    """Excluded usernames as lower-case canonical names ('Foo_Bar' in the form matches 'Foo Bar' from the wiki)."""
    return {canonical_username(u).lower() for u in split_users(contest.excluded_users)}


def parse_conflicts(raw) -> list:
    """Conflicts of interest as [(reviewer, [user, ...])], from one "Reviewer > User, User" per line (">" can
    never be part of a username). ValueError when a line names nobody on one of its sides. Lines of the same
    reviewer are joined; a reviewer named against themself is dropped (nobody reviews their own pages anyway)."""
    def name(u):
        return canonical_username(re.sub(r"^\s*user\s*:", "", u, flags=re.I))
    out = {}
    for line in str(raw or "").splitlines():
        if not line.strip():
            continue
        left, _, right = line.partition(">")
        who, users = name(left), [n for n in map(name, split_users(right)) if n]
        if not who or not users or ">" in right or "," in who:
            raise ValueError("invalid_conflicts")
        row = out.setdefault(who.lower(), (who, []))[1]
        for u in users:
            if not same_user(u, who) and not any(same_user(u, x) for x in row):
                row.append(u)
    return [r for r in out.values() if r[1]]


def format_conflicts(rows) -> str:
    return "\n".join(f"{who} > {', '.join(users)}" for who, users in rows)


def clean_conflicts(raw) -> str:
    """The stored form of what an admin typed. ValueError when it cannot be used: a rule is never cut or
    dropped silently."""
    text = format_conflicts(parse_conflicts(raw))
    if len(text) > LEN_USERS:
        raise ValueError("invalid_conflicts")
    return text


def _conflict_rows(c) -> list:
    try:
        return parse_conflicts(c.review_conflicts)
    except ValueError:              # (a backup edited by hand)
        return []


def conflict_keys(c, reviewer: str) -> set:
    """Whose pages this person may not review here besides their own, as lower-case canonical names. A conflict
    holds both ways: when the two are both reviewers, neither reviews the other."""
    out = set()
    for who, users in _conflict_rows(c):
        if same_user(who, reviewer):
            out |= {u.lower() for u in users}
        elif any(same_user(u, reviewer) for u in users):
            out.add(who.lower())
    return out


def has_conflict(c, reviewer: str, user: str) -> bool:
    return bool(user) and canonical_username(user).lower() in conflict_keys(c, reviewer)


def same_user(a, b) -> bool:
    return bool(a) and bool(b) and canonical_username(a).lower() == canonical_username(b).lower()


def generate_unique_slug(custom_slug: str = "") -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9_-]', '', str(custom_slug or "").strip()).lower()[:60]

    def taken(s):
        return (Contest.query.filter_by(slug=s).first() is not None
                or SlugAlias.query.filter_by(old_slug=s).first() is not None)

    if cleaned:
        candidate = cleaned
        counter = 1
        while taken(candidate):
            counter += 1
            candidate = f"{cleaned}-{counter}"
        return candidate
    while True:
        rand_slug = str(random.randint(100000, 999999))
        if not taken(rand_slug):
            return rand_slug


def allows_custom_points(c: Contest) -> bool:
    h = c.hub
    if not h:
        return True
    pol = h.custom_points_policy or 'project'
    return pol == 'yes' or (pol == 'project' and c.allow_custom_points is not False)


def allows_bonus(c: Contest) -> bool:
    return not (c.hub and (c.hub.bonus_policy or 'project') == 'no')


def get_book_points(contest: Contest, book: IndexBook) -> int:
    if book.custom_points is not None and allows_custom_points(contest):
        return book.custom_points
    return contest.proofread_points


def validation_visible(c: Contest, user: str = None) -> bool:
    """Validation stats are shown whenever validation earns points. (A reviewer's in-tool validations
    are left out separately when reviewers get no validation points; see _in_tool_validation.)"""
    return bool(c.validate_points and c.validate_points > 0)


def _in_tool_validation():
    """SQL condition: the page was validated by the same person who reviewed it in ProofSource,
    i.e. a reviewer's in-tool work rather than their own contribution on the wiki."""
    return or_(ContestPage.validated_in_tool.is_(True),
               and_(ContestPage.validated_in_tool.is_(None), ContestPage.reviewed_by.isnot(None),
                    func.lower(ContestPage.validator) == func.lower(ContestPage.reviewed_by)))


def _settle_validation(p_obj):
    """Rows (and backups) from before `validated_in_tool` existed tell it by the reviewer's name alone:
    written down before that name changes, or somebody else's review would turn it into its opposite."""
    if p_obj.validator and p_obj.validated_in_tool is None:
        p_obj.validated_in_tool = same_user(p_obj.validator, p_obj.reviewed_by)


def _validated_by_tool(c: Contest, lp: dict) -> bool:
    """The page was validated by accepting it in this contest: its edit summary says so. (Rows of earlier versions
    remember only the last reviewer, not who made the first validation.)"""
    def as_saved(x):            # the wiki stores some letters (য় of Bangla, क़ of Hindi) and spaces its own way
        return " ".join(unicodedata.normalize("NFC", x or "").split())
    summary = as_saved(lp.get("validation_summary"))
    if not summary.startswith(ACCEPT_SUMMARY.strip()):
        return False
    if summary.startswith(as_saved(f"{ACCEPT_SUMMARY}{c.title})")):
        return True
    if "_earlier_titles" not in c.__dict__:     # asked once per sync, not once per page
        c._earlier_titles = [as_saved(f"{ACCEPT_SUMMARY}{t})") for row in db.session.query(AuditLog.old_value, AuditLog.new_value).filter_by(
            contest_id=c.id, action="config_change", target="title") for t in row if t]     # (new: a backup may have brought the old one back)
    return summary.startswith(tuple(c._earlier_titles))


def _set_validator(p_obj, name, in_tool: bool = False):
    """Who validated the page (None = nobody). A validator that stays the same keeps how it was recorded, and so
    does one who comes back (the dates moved away and back, a page excluded for a while): a reviewer's work in
    the tool must not turn into a validation of their own. (Only the first validation a page ever had counts, so
    this stays true when the page is set back and validated again.)"""
    name = name or None
    if name != p_obj.validator:
        old = p_obj.validator
        if old and (p_obj.validated_in_tool or (p_obj.validated_in_tool is None and same_user(old, p_obj.reviewed_by))):
            p_obj.tool_validator = old
        in_tool = bool(in_tool or (name and same_user(name, p_obj.tool_validator)))
        p_obj.validated_in_tool = in_tool if name else None
        p_obj.validator = name
    elif in_tool and name:
        p_obj.validated_in_tool = True
    if in_tool and name:
        p_obj.tool_validator = name


CLOSED_LOCKED_FIELDS = [
    # everything that changes who scores what; a closed contest keeps its results as they are
    "start_time", "end_time", "proofread_points", "validate_points", "max_bonus_points", "wiki_domain",
    "jury_mode", "jury_gets_points", "reject_action", "juries", "excluded_users", "review_conflicts", "review_enabled",
    "bulk_review_enabled", "allow_custom_points", "review_assignment", "submission_mode", "hub_slug", "books",
]


def locked_fields(c: Contest) -> list:
    """Fields the admin cannot change: those that come from the central contest (child contests),
    and every result-changing field while the contest is closed."""
    if c.closed_at:
        return list(CLOSED_LOCKED_FIELDS)
    if not c.hub:
        return []
    out = ["start_time", "end_time", "proofread_points", "validate_points", "wiki_domain", "hub_slug"]
    if (c.hub.review_policy or 'project') != 'project':
        out.append("review_enabled")
    if (c.hub.custom_points_policy or 'project') != 'project':
        out.append("allow_custom_points")
    if (c.hub.bonus_policy or 'project') == 'no':
        out.append("max_bonus_points")
    if (c.hub.submission_policy or 'project') in SUBMISSION_MODES:
        out.append("submission_mode")
    return out


def apply_central_rules(c: Contest):
    """Force the central contest's rules onto a child contest."""
    h = c.hub
    if not h:
        return
    if h.start_time:
        c.start_time = h.start_time
    if h.end_time:
        c.end_time = h.end_time
    c.proofread_points = h.proofread_points if h.proofread_points is not None else c.proofread_points
    c.validate_points = h.validate_points or 0
    if (h.review_policy or 'project') == 'yes':
        c.review_enabled = True
    elif h.review_policy == 'no':
        c.review_enabled = False
    if (h.custom_points_policy or 'project') == 'yes':
        c.allow_custom_points = True
    elif h.custom_points_policy == 'no':
        c.allow_custom_points = False
    if (h.bonus_policy or 'project') == 'no':
        c.max_bonus_points = 0
    if (h.submission_policy or 'project') in SUBMISSION_MODES:
        c.submission_mode = h.submission_policy
    c.approval_status = h.approval_status or c.approval_status


def log_action(contest_id, action, target="", old=None, new=None, details=None, username=None):
    """Append an audit entry (added to the current transaction; caller commits)."""
    def s(v):
        if v is None:
            return ""
        v = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        b = v.encode("utf-8", "replace")       # the column holds 64 KB on MariaDB; a long notice must not fail the save
        return v if len(b) <= 60000 else b[:60000].decode("utf-8", "ignore") + "…"
    db.session.add(AuditLog(
        contest_id=contest_id,
        username=username if username is not None else (get_current_user() or ""),
        action=action, target=str(target or "")[:255],
        old_value=s(old), new_value=s(new), details=s(details)))


def contest_status(c: Contest, now=None) -> str:
    now = now or utcnow()
    if c.approval_status == 'pending':
        return "pending_approval"
    if c.approval_status == 'rejected':
        return "rejected"
    if c.closed_at:
        return "ended"
    if now < c.start_time:
        return "upcoming"
    if now > last_moment(c.end_time):
        return "ended"
    return "running"


def sync_admin_only(c: Contest) -> bool:
    """A contest without review is semi-closed once its time is over: from then on only its admins sync it.
    With manual submission that begins a day later: "Check the wiki again" has to find the last pages while they
    can still be submitted."""
    if c.is_review_enabled or contest_status(c) != "ended":
        return False
    return (c.submission_mode or "auto") != "manual" or utcnow() > last_moment(c.end_time) + SUBMIT_GRACE


def find_contest_by_slug(slug: str):
    slug = (slug or "").lower()
    c = Contest.query.filter_by(slug=slug).first()
    if c:
        return (None, False) if c.deleted_at else (c, False)
    alias = SlugAlias.query.filter_by(old_slug=slug).first()
    if alias:
        c = db.session.get(Contest, alias.contest_id)
        return (None, False) if c is None or c.deleted_at else (c, True)
    return None, False


def live_contest(cid: int) -> Contest:
    """The contest a request is about: not in the trash (a trashed one is gone for everybody but the tool
    admin), and not a rejected one that this person cannot see. Every route of a contest goes through here,
    so a hidden contest answers "not found" everywhere, not only on its own page."""
    c = db.session.get(Contest, cid) if cid <= MAX_ID else None
    if c is None or c.deleted_at:
        abort(404)
    if c.approval_status == "rejected" and not can_see_contest(c, get_current_user()):
        abort(404)
    return c


def can_see_contest(c: Contest, user: str) -> bool:
    """A rejected contest exists only for its admins and for those who can approve it; a project of a central
    contest for everybody who can see that central contest (its page lists the projects and links to them)."""
    return c.approval_status != "rejected" or is_contest_admin(c, user) or can_approve_contest(c, user) \
        or bool(c.hub_id and c.hub and can_see_central(c.hub, user))


visible_contest = live_contest


def live_hub(slug: str) -> Hub:
    h = Hub.query.filter_by(slug=(slug or "").lower()).first()
    if h is None or h.deleted_at:
        abort(404)
    return h


# =====================================================================
#  Sync (incremental, never destructive on partial failure)
# =====================================================================

# Page lifecycle
#   unproofread     placeholder (e.g. a reservation); not part of the contest
#   eligible        meets the counting rules but is not submitted yet (enrol / manual submission)
#   pending_review, accepted, needs_fix, rejected      listed in the contest
#   reverted        was listed, then stopped qualifying (e.g. set back to "Not proofread" on the
#                   wiki): kept and logged forever, 0 points, never reviewed
#   held            someone reopened the page and proofread it again themself: waits for the contest
#                   admins/reviewers to decide who earns it (or nobody); 0 points, never reviewed
LISTED_STATUSES = ('pending_review', 'accepted', 'needs_fix', 'rejected')
# What the reviewer's "Reject" leaves ('rejected', which also follows reject_action on the wiki) and the older
# 'needs_fix' are one thing to everybody else: the page needs a fix, and goes back to review once it is edited.
NEEDS_FIX_STATUSES = ('needs_fix', 'rejected')
HELD = 'held'
NO_CREDIT = "no_credit"             # revert reason: the admins decided that nobody earns the page
# Version of the counting rules. Raise it whenever a change to wiki_engine's rules can decide a page
# differently: on its next sync every open contest then checks all its pages again (pages that did
# not change on the wiki are otherwise never looked at again and would keep the old decision).
#   1: re-proofread pages go to the last proofreader; self-reopened pages are held for a decision
#   3: a page set back after the end and marked Proofread again without new text stays with its proofreader
RULES_VERSION = 3
SUBMISSION_MODES = ('auto', 'enroll', 'manual')
SYNC_ACTOR = "ProofSource (sync)"
SYNC_LOCK_SECONDS = 600              # a sync that died keeps its lock no longer than this
SUBMIT_GRACE = timedelta(hours=24)   # manual submissions stay open one day after the contest ends


def submission_mode(c) -> str:
    m = (getattr(c, "submission_mode", None) or "auto")
    return m if m in SUBMISSION_MODES else "auto"


def enrolled_names(c: Contest) -> set:
    return {u.strip().lower() for (u,) in db.session.query(Enrollment.username).filter(Enrollment.contest_id == c.id)}


def is_enrolled(c: Contest, user: str) -> bool:
    return bool(user) and db.session.query(Enrollment.id).filter(
        Enrollment.contest_id == c.id, func.lower(Enrollment.username) == user.strip().lower()).first() is not None


def _reset_page(p_obj, level=1):
    p_obj.wiki_level = level
    p_obj.proofreader = None
    _set_validator(p_obj, None)
    p_obj.review_status = 'unproofread'
    p_obj.reviewed_by = None
    p_obj.reviewed_at = None
    p_obj.base_points = 0
    p_obj.bonus_points = 0
    p_obj.jury_note = None
    p_obj.locked_by_jury = None
    p_obj.jury_lock_expires = None


def _apply_claims(lp: dict, trusted: set):
    """Re-decides proofread credit for one synced page (see wiki_engine.resolve_claims)."""
    res = wiki_engine.resolve_claims(lp["claims"], lp.get("level", 1), trusted)
    lp["eligible"] = res["eligible"]
    lp["reason"] = res.get("reason")
    for k in ("proofreader", "rev_id", "proofread_time", "credit_note", "prev_proofreader", "reopened_by",
              "needs_decision", "dispute"):
        lp[k] = res.get(k)


def _clear_revert(p_obj):
    p_obj.reverted_from = None
    p_obj.revert_reason = None
    p_obj.reverted_at = None


def _list_page(p_obj, points: int):
    """Puts a page into the contest (review queue). Used by sync, enrolment and manual submit."""
    _settle_validation(p_obj)
    p_obj.review_status = 'pending_review'
    p_obj.base_points = points
    p_obj.bonus_points = 0
    p_obj.reviewed_by = None
    p_obj.reviewed_at = None
    p_obj.jury_note = None
    p_obj.assigned_to = None        # handed out again: the earlier reviewer may be the proofreader now
    _clear_revert(p_obj)


OUTSIDE_WINDOW = "outside_window"   # revert reason: proofread only after the (moved) end of the contest
# A page put aside for these reasons returns with the review decision (and bonus) it had, when the same
# proofread revision counts again: the dates moved back, the page was missing from the wiki for a while,
# or an exclusion (of the user, or of the page in its book) was taken back.
KEEPS_DECISION = (OUTSIDE_WINDOW, "ineligible", "excluded")


def _drop_page(contest: Contest, p_obj, reason: str, level=None):
    """A page stopped qualifying. Listed pages are never removed: they become 'reverted' (0 points,
    out of review) and the change is logged. Unsubmitted ('eligible') pages simply go away."""
    if p_obj.review_status == 'rejected' and reason == "not_proofread":
        p_obj.wiki_level = level if level is not None else p_obj.wiki_level     # set back after the rejection: still rejected
    elif p_obj.review_status in LISTED_STATUSES + (HELD,):
        old = p_obj.review_status
        p_obj.reverted_from = old
        p_obj.revert_reason = reason
        p_obj.reverted_at = utcnow()
        p_obj.review_status = 'reverted'
        p_obj.base_points = 0
        if reason not in KEEPS_DECISION:
            p_obj.bonus_points = 0      # (reverted pages count nothing either way)
        p_obj.locked_by_jury = None
        p_obj.jury_lock_expires = None
        p_obj.assigned_to = None
        if level is not None:
            p_obj.wiki_level = level
        log_action(contest.id, "page_reverted", p_obj.page_title, old=old, new="reverted",
                   details={"reason": reason, "proofreader": p_obj.proofreader, "wiki_level": p_obj.wiki_level},
                   username=SYNC_ACTOR)
    elif p_obj.review_status == 'reverted':
        if level is not None:
            p_obj.wiki_level = level
        # ("nobody earns it" can be decided anew only while the page itself could earn: not outside the dates)
        # A page set back on the wiki says why it does not count now, once it is Proofread again.
        if reason in ('excluded', NO_CREDIT) or p_obj.revert_reason in (NO_CREDIT, "not_proofread"):
            if p_obj.revert_reason == "not_proofread" and reason != "not_proofread" and p_obj.reverted_from in LISTED_STATUSES:
                p_obj.reverted_from = 'pending_review'      # set back since its review: that decision is not coming back
            p_obj.revert_reason = reason
    elif p_obj.review_status == 'eligible':
        _reset_page(p_obj, level if level is not None else (p_obj.wiki_level or 1))
    elif level is not None:
        p_obj.wiki_level = level


# =====================================================================
#  Renamed accounts: one person, one name — the new one — everywhere
# =====================================================================
# A wiki shows every revision of a renamed account under the new name. Without this, pages read
# before the rename keep the old name (two leaderboard rows for one person), a page read again
# looks as if another person had taken it over (and goes back to review), and the old name in
# the reviewer/admin lists, enrolments, submissions, locks and assignments no longer matches the
# person, who now logs in with the new name.
RENAME_SCAN_SECONDS = 600                 # a wiki's rename log is read at most this often
RENAME_LOOKBACK = timedelta(days=1)       # the first read starts this long before the wiki's first contest
RENAME_PAGE_COLUMNS = ("validator", "assigned_to", "locked_by_jury", "reserved_by_user", "prev_proofreader",
                       "reopened_by", "tool_validator")
RENAME_CONTEST_FIELDS = ("created_by", "approved_by", "delete_requested_by", "deleted_by", "closed_by")


def _rename_in_list(raw: str, old: str, new: str):
    """('A, B' with old -> new, changed?) for a comma/newline separated list of names."""
    out, changed = [], False
    for u in split_users(raw):
        if canonical_username(u) == old:
            u, changed = new, True
        if not any(same_user(u, x) for x in out):
            out.append(u)
    return (", ".join(out), True) if changed else (raw, False)


def _rename_obj_fields(obj, fields, old, new) -> int:
    n = 0
    for f in fields:
        if canonical_username(getattr(obj, f, None)) == old:
            setattr(obj, f, new)
            n += 1
    return n


def apply_user_rename(wiki_domain: str, old: str, new: str, when=None, only: Contest = None) -> int:
    """Moves every stored `old` name to `new` in this wiki's contests (closed and ended ones too:
    only the name changes, never a result), the people lists of their central contests, the tool
    admins and open logins. Rows written after the rename are left alone: they belong to whoever
    holds the old name now. Names are compared exactly: "Ann" and "ANN" are two accounts.
    only = one contest (after restoring an old backup of it); everything else is left alone then.
    The caller commits. Returns the number of contests changed."""
    old, new = canonical_username(old), canonical_username(new)
    if not old or not new or old == new:
        return 0
    when = when or utcnow()

    def named(col):
        return col == old

    changed, hub_ids = 0, set()
    for c in ([only] if only is not None else Contest.query.filter(Contest.wiki_domain == wiki_domain).all()):
        if c.hub_id and only is None:
            hub_ids.add(c.hub_id)
        n = _rename_obj_fields(c, RENAME_CONTEST_FIELDS, old, new)
        for f in ("admins", "juries", "excluded_users"):
            val, ch = _rename_in_list(getattr(c, f), old, new)
            if ch:
                setattr(c, f, val)
                n += 1
        rows, hit = [], False
        for who, users in _conflict_rows(c):
            hit = hit or old in [who] + users
            rows.append((new if who == old else who, [new if u == old else u for u in users]))
        if hit:
            c.review_conflicts = format_conflicts(rows)
            n += 1
        pages = ContestPage.query.filter(ContestPage.contest_id == c.id)
        n += pages.filter(named(ContestPage.proofreader),
                          or_(ContestPage.proofread_time.is_(None), ContestPage.proofread_time <= when)
                          ).update({"proofreader": new}, synchronize_session=False)
        n += pages.filter(named(ContestPage.reviewed_by),
                          or_(ContestPage.reviewed_at.is_(None), ContestPage.reviewed_at <= when)
                          ).update({"reviewed_by": new}, synchronize_session=False)
        for col in RENAME_PAGE_COLUMNS:
            n += pages.filter(named(getattr(ContestPage, col))).update({col: new}, synchronize_session=False)
        for p in pages.filter(ContestPage.credit_dispute.isnot(None)).all():
            d, hit = _dispute_of(p), False
            for claim in (d.get("first"), d.get("second")) if d else ():
                if claim and canonical_username(claim.get("user")) == old \
                        and (not claim.get("time") or datetime.fromisoformat(claim["time"]) <= when):
                    claim["user"], hit = new, True
            if hit:
                p.credit_dispute = json.dumps(d, ensure_ascii=False)
                n += 1
        olds = Enrollment.query.filter(Enrollment.contest_id == c.id, named(Enrollment.username),
                                       or_(Enrollment.created_at.is_(None), Enrollment.created_at <= when)).all()
        if olds:
            has_new = Enrollment.query.filter(Enrollment.contest_id == c.id,
                                              Enrollment.username == new).first() is not None
            for e in olds:
                if has_new:
                    db.session.delete(e)           # enrolled under both names: one enrolment is enough
                else:
                    e.username, has_new = new, True
                n += 1
        if n:
            changed += 1
            log_action(c.id, "user_renamed", old, old=old, new=new, username=SYNC_ACTOR)
    if only is not None:
        db.session.flush()
        return changed
    for h in (Hub.query.filter(Hub.id.in_(hub_ids)).all() if hub_ids else []):
        _rename_obj_fields(h, ("created_by", "approved_by", "delete_requested_by", "deleted_by"), old, new)
        val, ch = _rename_in_list(h.admins, old, new)
        if ch:
            h.admins = val
    for ta in ToolAdmin.query.filter(named(ToolAdmin.username),
                                     or_(ToolAdmin.created_at.is_(None), ToolAdmin.created_at <= when)).all():
        if ToolAdmin.query.filter(ToolAdmin.username == new).first():
            db.session.delete(ta)
        else:
            ta.username = new
        invalidate_tool_admin_cache()
    OAuthLogin.query.filter(named(OAuthLogin.username), or_(OAuthLogin.created_at.is_(None), OAuthLogin.created_at <= when)
                            ).update({"username": new}, synchronize_session=False)
    db.session.flush()
    return changed


def record_user_rename(wiki_domain: str, old: str, new: str, when=None, log_id=None, source="log") -> bool:
    """Stores one rename (once) and applies it. False if it was known already. The caller commits."""
    when = when or utcnow()
    q = UserRename.query.filter(UserRename.wiki_domain == wiki_domain)
    if log_id is not None:
        if q.filter(UserRename.log_id == log_id).first():
            return False
    elif q.filter(UserRename.old_name == canonical_username(old), UserRename.new_name == canonical_username(new)).first():
        return False
    db.session.add(UserRename(wiki_domain=wiki_domain, old_name=canonical_username(old), new_name=canonical_username(new),
                              renamed_at=when, log_id=log_id, source=source))
    apply_user_rename(wiki_domain, old, new, when)
    return True


def sync_user_renames(wiki_domain: str, force: bool = False) -> int:
    """Reads the wiki's rename log since the last read (at most every RENAME_SCAN_SECONDS unless
    forced) and applies every new rename. Returns the number of renames applied."""
    now = utcnow()
    scan = db.session.get(RenameScan, wiki_domain)
    if scan and scan.checked_at and not force and now - scan.checked_at < timedelta(seconds=RENAME_SCAN_SECONDS):
        return 0
    if not scan:
        first = db.session.query(func.min(Contest.created_at)).filter(Contest.wiki_domain == wiki_domain).scalar()
        scan = RenameScan(wiki_domain=wiki_domain, scanned_until=(first or now) - RENAME_LOOKBACK)
        db.session.add(scan)
    since = scan.scanned_until or (now - RENAME_LOOKBACK)
    scan.checked_at = now              # taken first, so other workers do not read the same log at once
    db.session.commit()
    renames, complete, last = fetch_user_renames(wiki_domain, since)
    applied = 0
    for r in renames:                  # oldest first, so A -> B -> C ends at C
        applied += record_user_rename(wiki_domain, r["old"], r["new"], r["time"], r.get("log_id"), "log")
    if renames or complete:
        scan.scanned_until = last      # the boundary entry is read again next time; log_id keeps it once
    db.session.commit()
    return applied


def renamed_name(wiki_domain: str, name: str) -> str:
    """The current name of a possibly renamed account (old links such as /user/<old name> keep working)."""
    cur, at = canonical_username(name), None
    for _ in range(10):                # follows A -> B -> C
        q = UserRename.query.filter(UserRename.wiki_domain == wiki_domain, UserRename.old_name == cur)
        if at is None:
            r = q.order_by(UserRename.renamed_at.desc(), UserRename.id.desc()).first()
            if r and db.session.query(ContestPage.id).join(Contest, Contest.id == ContestPage.contest_id).filter(
                    Contest.wiki_domain == wiki_domain, or_(        # (the rename moved every older validation)
                        ContestPage.validator == cur,
                        and_(ContestPage.proofreader == cur, ContestPage.proofread_time > r.renamed_at))).first():
                break                  # somebody else uses the old name now: the link means them
        else:                          # only what happened to this person afterwards, not an earlier owner of the name
            r = q.filter(UserRename.renamed_at >= at).order_by(UserRename.renamed_at, UserRename.id).first()
        if not r or r.new_name == cur:
            break
        cur, at = r.new_name, r.renamed_at
    return cur


def _detect_renames_in_listing(contest: Contest, book: IndexBook, live_map: dict) -> int:
    """The same proofread revision now carries another name: the account was renamed (a takeover
    would be a new revision). Confirmed with the wiki (the old account must be gone) and applied
    before the pages are compared, so nothing looks like a change of proofreader."""
    stored = {n: (pr, rid) for n, pr, rid in db.session.query(ContestPage.page_number, ContestPage.proofreader,
                                                              ContestPage.proofread_rev_id)
              .filter(ContestPage.book_id == book.id, ContestPage.proofreader.isnot(None))}
    pairs = {}
    for n, lp in live_map.items():
        if lp.get("unchanged") or not lp.get("eligible") or n not in stored:
            continue
        old, rid = stored[n]
        new = (lp.get("proofreader") or "").strip()
        if new and old and canonical_username(old) != canonical_username(new) and rid and rid == lp.get("rev_id"):
            pairs.setdefault(old.strip(), (old, new))
    if not pairs:
        return 0
    exists = user_exists(contest.wiki_domain, [o for o, _ in pairs.values()])
    done = 0
    for old, new in pairs.values():
        if exists.get(canonical_username(old)) is not False:
            continue                   # still exists, or the wiki gave no answer: not (yet) a rename
        done += record_user_rename(contest.wiki_domain, old, new, utcnow(), None, "revision")
    db.session.commit()
    return done


def forget_page_revs(contest_id: int = None, book_id: int = None):
    """Makes the next sync read every page of a contest (or one book) again: the rules changed."""
    pq, bq = ContestPage.query, IndexBook.query
    if book_id is not None:
        pq, bq = pq.filter(ContestPage.book_id == book_id), bq.filter(IndexBook.id == book_id)
    else:
        pq, bq = pq.filter(ContestPage.contest_id == contest_id), bq.filter(IndexBook.contest_id == contest_id)
    pq.update({"last_rev_id": None}, synchronize_session=False)
    bq.update({"skipped_revs": None}, synchronize_session=False)


def forget_reopened_revs(contest_id: int):
    """The same for the pages whose credit depends on who the reviewers and admins are: those that were reopened
    (they carry a note) or that earn nothing. Every other page is decided the same whoever they are."""
    ContestPage.query.filter(ContestPage.contest_id == contest_id, or_(
        ContestPage.credit_note.isnot(None), ContestPage.credit_dispute.isnot(None),
        ContestPage.review_status.in_(('reverted', 'unproofread', HELD)))).update({"last_rev_id": None}, synchronize_session=False)
    IndexBook.query.filter(IndexBook.contest_id == contest_id).update({"skipped_revs": None}, synchronize_session=False)


def _load_skipped_revs(book: IndexBook) -> dict:
    try:
        return {int(k): int(v) for k, v in json.loads(book.skipped_revs or "{}").items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def sync_deadline():
    """time.monotonic() value at which a sync started now must stop (None = no limit)."""
    budget = app.config["SYNC_BUDGET_SECONDS"]
    return time.monotonic() + budget if budget > 0 else None


def _dispute_of(p_obj) -> dict:
    try:
        d = json.loads(p_obj.credit_dispute or "null")
        return d if isinstance(d, dict) and isinstance(d.get("second"), dict) else None
    except (ValueError, TypeError):
        return None


def _dispute_pick(d: dict, choice: str):
    """The claim the admins chose: {user, rev, time}, or None (nobody)."""
    return d.get("first") if choice == "first" else d.get("second") if choice == "second" else None


def _apply_dispute(contest: Contest, book: IndexBook, p_obj, lp: dict, book_pts: int):
    """A page someone reopened and proofread again themself (wiki_engine rule 7). Without a decision
    for this very dispute it is held; with one, `lp` is changed to the chosen claim (or to no credit)
    and the caller carries on as usual. Returns (p_obj, held)."""
    d = lp["dispute"]
    key = f"{(d.get('first') or {}).get('rev') or ''}|{d['second'].get('rev') or ''}"
    stored = _dispute_of(p_obj) if p_obj else None
    # (decided by an earlier version, which looked at the last of several reopenings by the same person: still the same case)
    same = stored and (stored.get("key") == key or (
        (stored.get("first") or {}).get("rev") == (d.get("first") or {}).get("rev")
        and same_user(stored["second"].get("user"), d["second"].get("user"))
        and (stored["second"].get("rev") or 0) > (d["second"].get("rev") or 0)))
    if p_obj and p_obj.credit_decision and same:
        pick = _dispute_pick(d, p_obj.credit_decision)
        if not pick:
            lp["eligible"], lp["reason"] = False, NO_CREDIT
        else:
            lp.update(proofreader=pick["user"], rev_id=pick["rev"],
                      proofread_time=datetime.fromisoformat(pick["time"]) if pick.get("time") else None)
        lp["decided"] = True
        lp["credit_note"] = "decided"
        return p_obj, False
    when = lp.get("proofread_time") or utcnow()
    if not p_obj:
        p_obj = ContestPage(contest_id=contest.id, book_id=book.id, page_number=lp["page_number"],
                            page_title=lp["page_title"], review_status=HELD, bonus_points=0)
        db.session.add(p_obj)
        log_action(contest.id, "credit_held", lp["page_title"], new=HELD,
                   details={"first": (d.get("first") or {}).get("user"), "second": d["second"].get("user")},
                   username=SYNC_ACTOR)
    elif p_obj.review_status != HELD or not stored or stored.get("key") != key:
        log_action(contest.id, "credit_held", p_obj.page_title, old=p_obj.review_status, new=HELD,
                   details={"first": (d.get("first") or {}).get("user"), "second": d["second"].get("user")},
                   username=SYNC_ACTOR)
        _settle_validation(p_obj)
        p_obj.review_status = HELD
        p_obj.reviewed_by = p_obj.reviewed_at = p_obj.jury_note = None
        p_obj.bonus_points = 0
        p_obj.locked_by_jury = p_obj.jury_lock_expires = None
        p_obj.assigned_to = None
        _clear_revert(p_obj)
    p_obj.page_title, p_obj.wiki_level = lp["page_title"], lp["level"]
    p_obj.proofreader = (lp.get("proofreader") or "").strip()
    p_obj.proofread_rev_id, p_obj.proofread_time = lp.get("rev_id"), when
    p_obj.base_points = book_pts
    _set_validator(p_obj, lp.get("validator"), in_tool=_validated_by_tool(contest, lp))
    p_obj.credit_note = lp.get("credit_note") or None
    p_obj.prev_proofreader = lp.get("prev_proofreader")
    p_obj.reopened_by = lp.get("reopened_by")
    p_obj.credit_dispute = json.dumps({"key": key, **d}, ensure_ascii=False)
    p_obj.credit_decision = None
    p_obj.last_rev_id = lp.get("rev_latest")
    return p_obj, True


class RulesChanged(Exception):
    """The contest or book was changed while its pages were being read from the wiki."""


def _rules_of(contest: Contest, book: IndexBook) -> tuple:
    """Everything a page decision depends on. If it changed while the wiki was being read, what was read is
    thrown away: storing it would keep decisions made by the old rules (their pages would look up to date)."""
    return (book.window(contest), book.excluded_pages or "", book.base_name, book.is_active, contest.wiki_domain,
            contest.juries or "", contest.admins or "", contest.created_by or "", contest.excluded_users or "",
            contest.closed_at, contest.deleted_at, submission_mode(contest))


def sync_book_with_wikisource(contest: Contest, book: IndexBook, full: bool = False, deadline: float = None) -> bool:
    """Returns True if the wiki data was complete. All changes are committed at once. Raises RulesChanged when
    the settings changed meanwhile (nothing is stored then)."""
    if not book.is_active or contest.closed_at:
        return True
    book.title = normalize_index_title(contest.wiki_domain, book.base_name)
    rules = _rules_of(contest, book)
    renames = UserRename.query.filter_by(wiki_domain=contest.wiki_domain).count()
    start_t, end_t = rules[0]
    skipped = {} if full else _load_skipped_revs(book)
    known_revs = {} if full else {n: r for n, r in db.session.query(ContestPage.page_number, ContestPage.last_rev_id)
                                  .filter(ContestPage.book_id == book.id, ContestPage.last_rev_id.isnot(None))}
    known_revs = {**skipped, **known_revs}
    # The wiki takes seconds to answer. No transaction stays open meanwhile: MariaDB would go on showing this
    # sync the rows as they were when it began, and a review made during the reading would be overwritten.
    db.session.commit()

    live_map, complete = fetch_live_book_pages_from_wiki(
        contest.wiki_domain, book.base_name, start_t, end_t, known_revs=known_revs, deadline=deadline)
    timed_out = deadline is not None and not complete and time.monotonic() > deadline
    if complete and not live_map and db.session.query(ContestPage.id).filter(
            ContestPage.book_id == book.id,
            or_(ContestPage.review_status.in_(LISTED_STATUSES + (HELD, 'eligible')),
                ContestPage.validator.isnot(None))).first():
        # An empty listing for a book with pages in the contest is far more likely a wiki/API problem (or a
        # renamed index) than every page being deleted: never revert a whole book on it.
        complete = False

    if full or not book.total_pages or max(live_map, default=0) > book.total_pages:     # (a new file may have more pages)
        cnt = fetch_index_page_count(contest.wiki_domain, book.base_name)
        if cnt > 0:
            book.total_pages = cnt

    # renamed accounts first, so a page whose proofreader was only renamed is not taken for a new proofreader
    renames += _detect_renames_in_listing(contest, book, live_map)

    excluded_page_nums = parse_excluded_pages_spec(book.excluded_pages)
    excluded_usernames = excluded_user_keys(contest)
    # Re-decide who gets a re-proofread page with this contest's reviewers/admins: their reopening
    # of a page is expected ("reopened"); anyone else's is flagged ("takeover").
    trusted = {canonical_username(u).lower()
               for u in split_users(contest.juries) + split_users(contest.admins) + [contest.created_by or ""] if u}
    for lp in live_map.values():
        if lp.get("claims") is not None and not lp.get("unchanged"):
            _apply_claims(lp, trusted)
    candidate_users = [lp["proofreader"] for lp in live_map.values() if lp.get("eligible") and lp.get("proofreader")]
    candidate_users += [lp["dispute"]["second"]["user"] for lp in live_map.values() if lp.get("needs_decision")]
    try:
        bot_usernames, bots_unknown = identify_bot_users(contest.wiki_domain, candidate_users, strict=True), False
    except BotCheckFailed:
        # Not known who is a bot: leave the changed pages for the next sync instead of listing a
        # bot's pages (they would keep their revision id and never be looked at again).
        bot_usernames, bots_unknown, complete = set(), True, False
    db.session.commit()          # what follows sees everything saved while the wiki was answering
    # (a rename another request applied meanwhile: what was read still carries the old name)
    if _rules_of(contest, book) != rules or \
            UserRename.query.filter_by(wiki_domain=contest.wiki_domain).count() != renames:
        raise RulesChanged()
    blocked_users = excluded_usernames.union(bot_usernames)
    book_pts = get_book_points(contest, book)
    mode = submission_mode(contest)
    enrolled = enrolled_names(contest) if mode == "enroll" else set()

    def auto_listed(user: str) -> bool:
        return mode == "auto" or (mode == "enroll" and user.strip().lower() in enrolled)

    # Read after the slow wiki requests above, so a review decision made meanwhile is not
    # overwritten with the state the page had when the sync started.
    existing_pages = {p.page_number: p for p in ContestPage.query.filter_by(book_id=book.id).all()}
    deferred = set()
    for page_num, lp in live_map.items():
        p_obj = existing_pages.get(page_num)
        if bots_unknown and lp.get("eligible") and not lp.get("unchanged"):
            deferred.add(page_num)
            continue
        if lp.get("unchanged"):
            # nothing changed on the wiki; only re-apply exclusions that admins may have edited
            people = {(p_obj.proofreader or "").lower()} if p_obj else set()
            if p_obj and p_obj.review_status == HELD and _dispute_of(p_obj):      # held as long as one of the two may earn it
                people.add(str(_dispute_of(p_obj)["second"].get("user")).lower())
            if p_obj and p_obj.review_status not in ('unproofread', 'reverted') and (
                    page_num in excluded_page_nums or people <= excluded_usernames):
                _drop_page(contest, p_obj, "excluded")
            if p_obj and p_obj.validator and page_num in excluded_page_nums:
                _set_validator(p_obj, None)     # excluded pages earn no validation points either
            continue

        is_excluded = page_num in excluded_page_nums or (lp.get("proofreader") or "").strip().lower() in blocked_users
        if lp.get("needs_decision") and lp["dispute"]["second"]["user"].lower() not in blocked_users:
            is_excluded = page_num in excluded_page_nums        # the first may not earn it, the second still may
        if lp.get("needs_decision") and lp.get("eligible") and not is_excluded and lp["level"] in (3, 4):
            p_obj, held = _apply_dispute(contest, book, p_obj, lp, book_pts)
            if held:
                continue
        proofreader_name = (lp.get("proofreader") or "").strip()
        is_excluded = page_num in excluded_page_nums or proofreader_name.lower() in blocked_users

        if not is_excluded and lp.get("eligible") and lp["level"] in (3, 4):
            when = lp.get("proofread_time") or utcnow()
            if not p_obj:
                p_obj = ContestPage(
                    contest_id=contest.id, book_id=book.id, page_number=page_num,
                    page_title=lp["page_title"], wiki_level=lp["level"], proofreader=proofreader_name,
                    proofread_rev_id=lp.get("rev_id"), proofread_time=when,
                    review_status='pending_review' if auto_listed(proofreader_name) else 'eligible',
                    base_points=book_pts if auto_listed(proofreader_name) else 0)
                _set_validator(p_obj, lp.get("validator"), in_tool=_validated_by_tool(contest, lp))
                db.session.add(p_obj)
            else:
                old_rev_id = p_obj.proofread_rev_id
                p_obj.page_title = lp["page_title"]
                p_obj.wiki_level = lp["level"]
                p_obj.proofread_rev_id = lp.get("rev_id")
                moved = p_obj.proofreader and not same_user(p_obj.proofreader, proofreader_name) \
                    and p_obj.review_status in LISTED_STATUSES + ('eligible', 'reverted', HELD)
                # set back and proofread anew since the review (not: the reviewer saw the new text before this sync did)
                anew = bool(old_rev_id and old_rev_id != lp.get("rev_id")
                            and not (p_obj.reviewed_at and when <= p_obj.reviewed_at))
                if moved:
                    log_action(contest.id, "credit_moved", p_obj.page_title, old=p_obj.proofreader, new=proofreader_name,
                               details={"note": lp.get("credit_note") or "", "reopened_by": lp.get("reopened_by")},
                               username=SYNC_ACTOR)
                if moved or old_rev_id != lp.get("rev_id"):
                    p_obj.proofread_time = when
                if moved and p_obj.review_status in LISTED_STATUSES:
                    # a different person now owns the proofread revision -> review again; where people enrol or
                    # submit their pages themselves, the new proofreader has to do that too
                    _list_page(p_obj, book_pts)
                    if not auto_listed(proofreader_name):
                        p_obj.review_status, p_obj.base_points = 'eligible', 0
                p_obj.proofreader = proofreader_name
                # the page history decides: a validation that no longer counts (e.g. after a window
                # change) must not keep its points
                _set_validator(p_obj, lp.get("validator"), in_tool=_validated_by_tool(contest, lp))
                if p_obj.review_status in ('unproofread', 'eligible'):
                    p_obj.proofread_time = when
                    if auto_listed(proofreader_name):
                        _list_page(p_obj, book_pts)
                    else:
                        p_obj.review_status, p_obj.base_points = 'eligible', 0
                elif p_obj.review_status == 'reverted' and p_obj.revert_reason in KEEPS_DECISION and not moved \
                        and p_obj.reverted_from in LISTED_STATUSES and old_rev_id and old_rev_id == lp.get("rev_id"):
                    # the contest dates moved back over this page (or the page is back on the wiki) and it is
                    # the same proofread revision: it returns with the review decision it had, nothing to review again
                    back = p_obj.reverted_from
                    log_action(contest.id, "page_restored", p_obj.page_title, old="reverted", new=back,
                               details={"proofreader": proofreader_name,
                                        "reason": {OUTSIDE_WINDOW: "dates_changed", "excluded": "exclusion_removed"}.get(p_obj.revert_reason, "back_on_wiki")},
                               username=SYNC_ACTOR)
                    if back in NEEDS_FIX_STATUSES and lp.get("latest_time") and p_obj.reviewed_at and lp["latest_time"] > p_obj.reviewed_at:
                        back = 'pending_review'         # corrected in the meantime: back to the reviewers
                    p_obj.review_status, p_obj.base_points = back, book_pts
                    if p_obj.reverted_from == 'pending_review':     # (also a page set back since its review: reviewed afresh)
                        p_obj.reviewed_by = p_obj.reviewed_at = p_obj.jury_note = None
                        p_obj.bonus_points = 0
                    _clear_revert(p_obj)
                elif p_obj.review_status == HELD:
                    # nothing to decide any more (e.g. someone else proofread it since): listed as usual
                    p_obj.proofread_time = when
                    if auto_listed(proofreader_name):
                        _list_page(p_obj, book_pts)
                    else:
                        p_obj.review_status, p_obj.base_points = 'eligible', 0
                elif p_obj.review_status == 'reverted':
                    # proofread again after a revert: back into the contest, reviewed afresh
                    _list_page(p_obj, book_pts)
                    p_obj.proofread_time = when
                    if moved and not auto_listed(proofreader_name):
                        p_obj.review_status, p_obj.base_points = 'eligible', 0
                    log_action(contest.id, "page_restored", p_obj.page_title, old="reverted", new=p_obj.review_status,
                               details={"proofreader": proofreader_name}, username=SYNC_ACTOR)
                elif p_obj.review_status in NEEDS_FIX_STATUSES:
                    # The proofreader fixed the page: back to the reviewers. A correction is an ordinary edit
                    # that leaves the page at Proofread, so the proofread revision stays the same; what tells
                    # is an edit made after the review. A re-read of an untouched page (rules changed) keeps
                    # the reviewer's decision.
                    edited = bool(lp.get("latest_time") and p_obj.reviewed_at and lp["latest_time"] > p_obj.reviewed_at)
                    if edited or anew:
                        p_obj.review_status = 'pending_review'
                        p_obj.proofread_time = when
                    p_obj.base_points = book_pts
                elif p_obj.review_status == 'accepted' and anew:       # as after a rejection: the new work is reviewed
                    _list_page(p_obj, book_pts)
                    p_obj.proofread_time = when
                elif p_obj.review_status in ('accepted', 'pending_review'):
                    p_obj.base_points = book_pts
            p_obj.credit_note = lp.get("credit_note") or None
            p_obj.prev_proofreader = lp.get("prev_proofreader")
            p_obj.reopened_by = lp.get("reopened_by")
            p_obj.last_rev_id = lp.get("rev_latest")
            if not lp.get("decided"):
                p_obj.credit_dispute = p_obj.credit_decision = None
        else:
            level = lp.get("level", 1)
            if p_obj and not lp.get("decided") and level >= 3 and lp.get("reason") != "first_proofread_outside_window":
                # nothing left to decide on this page (a decision is kept while only the dates moved away, and
                # while the page is below Proofread: it may come back to the same question)
                p_obj.credit_dispute = p_obj.credit_decision = None
            if p_obj:
                gone = is_excluded or (p_obj.proofreader or "").lower() in excluded_usernames     # (no proofreader is read below level 3)
                # ("nobody earns it" can be decided again for the other person, also when the first one is excluded)
                reason = (NO_CREDIT if lp.get("reason") == NO_CREDIT
                          else "excluded" if gone else "not_proofread" if level < 3
                          else OUTSIDE_WINDOW if lp.get("reason") == "first_proofread_outside_window" else "ineligible")
                _drop_page(contest, p_obj, reason, level)
            # Validation-only credit: no proofread credit in this contest (e.g. the page was proofread
            # before the contest, or by an excluded user), but someone validated it inside the window.
            # Validation earns points automatically and is never reviewed, so a page that is not
            # listed stays out of the review queue ('unproofread' row with a validator).
            validator = (lp.get("validator") or "").strip()
            if validator and level == 4 and page_num not in excluded_page_nums:
                if not p_obj:
                    p_obj = ContestPage(contest_id=contest.id, book_id=book.id, page_number=page_num,
                                        page_title=lp["page_title"], review_status='unproofread',
                                        base_points=0, bonus_points=0)
                    db.session.add(p_obj)
                p_obj.page_title = lp["page_title"]
                p_obj.wiki_level = 4
                _set_validator(p_obj, validator, in_tool=_validated_by_tool(contest, lp))
            elif p_obj:
                _set_validator(p_obj, None)
            if p_obj:
                p_obj.last_rev_id = lp.get("rev_latest")

    # pages that disappeared from the wiki listing: only trust that if the listing was complete
    if complete:
        for page_num, p_obj in existing_pages.items():
            gone = page_num not in live_map or page_num in excluded_page_nums
            if gone and p_obj.review_status not in ('unproofread', 'reverted'):
                _drop_page(contest, p_obj, "excluded" if page_num in excluded_page_nums else "ineligible")
                p_obj.last_rev_id = None
            if gone and p_obj.validator:
                _set_validator(p_obj, None)     # no validation credit for removed / excluded pages
                p_obj.last_rev_id = None

    # Proofread pages that earn nothing here (and so have no row) are remembered with their revision:
    # without this their whole history is read again by every sync, and in a large contest the same
    # early pages could use up each sync's time so that the later ones are never reached.
    with_row = {n for (n,) in db.session.query(ContestPage.page_number).filter(ContestPage.book_id == book.id)}
    keep = {} if complete else {n: r for n, r in skipped.items() if n not in live_map}
    for n, lp in live_map.items():
        if n in with_row or n in deferred:
            continue
        if lp.get("unchanged"):
            if n in skipped:
                keep[n] = skipped[n]
        elif lp.get("rev_latest") and lp.get("level", 1) >= 3:     # below Proofread is cheap to read
            keep[n] = lp["rev_latest"]
    # (the column holds 64 KB on MariaDB; pages left out are simply read again)
    book.skipped_revs = json.dumps(dict(sorted(keep.items())[:3000]), separators=(",", ":")) if keep else None

    if timed_out:
        contest.last_synced_at = None       # unfinished: the next requests carry on from here
    # also after running out of time: the next request starts with the other books, so that one large book
    # cannot keep them waiting for ever
    book.last_synced_at = utcnow()
    db.session.commit()
    return complete


def _take_sync_lock(contest_id: int) -> bool:
    """The same one-statement lock the full sync uses, for the single-book syncs that follow adding or changing a book."""
    now = utcnow()
    got = (Contest.query.filter(Contest.id == contest_id,
                                or_(Contest.sync_started_at.is_(None),
                                    Contest.sync_started_at < now - timedelta(seconds=SYNC_LOCK_SECONDS)))
           .update({"sync_started_at": now}, synchronize_session=False))
    db.session.commit()
    return bool(got)


def _release_sync_lock(contest_id: int) -> None:
    Contest.query.filter(Contest.id == contest_id).update({"sync_started_at": None}, synchronize_session=False)
    db.session.commit()


def settle_kept_books(contest: Contest) -> int:
    """A book removed with its points kept is no longer read from the wiki, but the rules of the contest go on
    holding for the pages it left behind: an excluded user (or an excluded page) has nothing in the contest,
    and neither has a page proofread outside the dates. Without this the leaderboard (which never shows an
    excluded user) and every other number would disagree, and such a page would stay in the review queue.
    What is put aside here returns, with the decision it had, when the rule is taken back; never a page that
    was below Proofread when the wiki was last read (it had stopped counting for that reason as well).
    Nothing here needs the wiki. Returns the number of pages that changed."""
    changed = 0
    gone = excluded_user_keys(contest)
    for b in contest.books:
        if b.is_active:
            continue
        start_t, end_t = b.window(contest)
        end_t = last_moment(end_t)
        off = parse_excluded_pages_spec(b.excluded_pages)
        pts = get_book_points(contest, b)
        rows = ContestPage.query.filter(ContestPage.book_id == b.id, ContestPage.proofreader.isnot(None),
                                        ContestPage.review_status.in_(LISTED_STATUSES + ('reverted',))).all()
        for p in rows:
            reason = ("excluded" if p.page_number in off or canonical_username(p.proofreader).lower() in gone
                      else OUTSIDE_WINDOW if p.proofread_time and not start_t <= p.proofread_time <= end_t else None)
            if p.review_status != 'reverted':
                if reason:
                    _drop_page(contest, p, reason)
                    changed += 1
            elif p.revert_reason in ("excluded", OUTSIDE_WINDOW) and p.reverted_from in LISTED_STATUSES:
                if reason:
                    p.revert_reason = reason        # (the other of the two rules holds now)
                    continue
                if (p.wiki_level or 0) < 3:
                    continue
                back = p.reverted_from
                log_action(contest.id, "page_restored", p.page_title, old="reverted", new=back,
                           details={"proofreader": p.proofreader,
                                    "reason": "exclusion_removed" if p.revert_reason == "excluded" else "dates_changed"},
                           username=SYNC_ACTOR)
                p.review_status, p.base_points = back, pts
                if back == 'pending_review':
                    p.reviewed_by = p.reviewed_at = p.jury_note = None
                    p.bonus_points = 0
                _clear_revert(p)
                changed += 1
    return changed


def sync_book_if_free(contest: Contest, book: IndexBook, full: bool, deadline: float = None) -> None:
    """Sync one book right away unless a sync of this contest is already running; then that sync (or the next
    one) picks the book up, so two workers never insert the same pages."""
    if not _take_sync_lock(contest.id):
        Contest.query.filter(Contest.id == contest.id).update({"last_synced_at": None}, synchronize_session=False)
        db.session.commit()
        return
    book_id = book.id
    try:
        if book.is_active:
            sync_book_with_wikisource(contest, book, full=full, deadline=deadline or sync_deadline())
        elif not contest.closed_at and settle_kept_books(contest):      # (its own dates or excluded pages changed)
            db.session.commit()
    except Exception:
        db.session.rollback()
        contest.last_synced_at = None       # not read (completely): the next visit tries again
        log.exception("sync of book %s failed", book_id)
    finally:
        _release_sync_lock(contest.id)
    try:
        assign_pending(contest)         # its pages get their reviewers now, not at the next full sync
    except Exception:
        db.session.rollback()
        log.exception("assigning the pages of book %s failed", book_id)


def sync_contest_books(contest: Contest, full: bool = False, deadline: float = None) -> dict:
    """Guarded so two workers never sync the same contest at the same time.
    With a deadline the sync stops when time is up and reports partial=True; books are taken
    oldest-synced first and pages already read are skipped next time, so repeated calls finish
    the job however large the contest is."""
    try:
        # names only (never results), so closed contests take renames too
        sync_user_renames(contest.wiki_domain)
    except Exception:
        db.session.rollback()
        log.exception("reading the rename log of %s failed", contest.wiki_domain)
    if contest.closed_at:
        return {"skipped": True, "reason": "closed"}   # results are final: never touched again
    now = utcnow()
    # Taken with one conditional UPDATE: two workers that start at the same moment cannot both
    # get the lock (a check followed by a write could, and both would then insert the same pages).
    got = (Contest.query.filter(Contest.id == contest.id,
                                or_(Contest.sync_started_at.is_(None),
                                    Contest.sync_started_at < now - timedelta(seconds=SYNC_LOCK_SECONDS)))
           .update({"sync_started_at": now}, synchronize_session=False))
    db.session.commit()
    db.session.refresh(contest)
    if not got:
        return {"skipped": True, "reason": "sync_in_progress"}
    complete, partial = True, False
    try:
        if (contest.rules_version or 0) < RULES_VERSION:
            # the counting rules changed since these pages were decided: read every page again once
            # (a large contest finishes this over several time-sliced syncs, as usual)
            forget_page_revs(contest_id=contest.id)
            contest.rules_version = RULES_VERSION
            db.session.commit()
        if settle_kept_books(contest):
            db.session.commit()
        books = sorted((b for b in contest.books if b.is_active), key=lambda b: (b.last_synced_at or datetime.min, b.id))
        ids = [b.id for b in books]
        for book_id, book in zip(ids, books):       # (a book removed meanwhile cannot tell its id any more)
            if deadline is not None and time.monotonic() > deadline:
                partial = True
                break
            if db.session.query(Contest.closed_at).filter(Contest.id == contest.id).scalar():
                partial = True          # closed while this sync was running: results are final, stop here
                break
            try:
                complete = sync_book_with_wikisource(contest, book, full=full, deadline=deadline) and complete
            except RulesChanged:
                db.session.rollback()
                complete, partial = False, True         # settings changed meanwhile: read again with the new ones
            except Exception:
                db.session.rollback()
                log.exception("sync of book %s failed", book_id)
                complete = False
        if not contest.closed_at:       # an enrolment or a rename while the wiki was being read
            db.session.commit()
            apply_submission_mode(contest)
            db.session.commit()
        partial = partial or (deadline is not None and not complete and time.monotonic() > deadline)
        # a book added while this sync ran is not read yet: the next visit does that
        added = db.session.query(IndexBook.id).filter(
            IndexBook.contest_id == contest.id, IndexBook.is_active.is_(True), IndexBook.last_synced_at.is_(None),
            IndexBook.id.notin_(ids)).first()
        contest.last_synced_at = None if partial or added else utcnow()
    finally:
        contest.sync_started_at = None
        db.session.commit()
    try:
        assign_pending(contest)
    except Exception:
        db.session.rollback()
    return {"skipped": False, "complete": complete and not partial, "partial": partial}


# =====================================================================
#  Fast statistics (SQL aggregates; never load 50k rows into Python)
# =====================================================================

def _accepted_expr(contest):
    if contest.is_review_enabled:
        return ContestPage.review_status == 'accepted'
    return ContestPage.review_status.in_(['accepted', 'pending_review'])


def _side_by_side(jobs: list):
    """Runs lookups that only fill a cache (wiki API calls) at the same time instead of one after another.
    Failures are ignored here: the normal code asks again and handles them."""
    if len(jobs) < 2:
        return

    def quiet(job):
        try:
            job()
        except Exception:
            pass
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        list(pool.map(quiet, jobs))


def _warm_bot_flags(contests: list):
    """A central leaderboard needs "is this validator a bot?" from every project's wiki."""
    by_id = {c.id: c.wiki_domain for c in contests if c.validate_points and c.validate_points > 0}
    names = {}
    if by_id:
        for cid, v in (db.session.query(ContestPage.contest_id, ContestPage.validator)
                       .filter(ContestPage.contest_id.in_(list(by_id)), ContestPage.wiki_level == 4,
                               ContestPage.validator.isnot(None)).distinct().all()):
            names.setdefault(by_id[cid], set()).add(v)
    _side_by_side([lambda d=d, n=n: identify_bot_users(d, sorted(n)) for d, n in names.items()
                   if wiki_engine.bot_flags_missing(d, n)])


def book_stats_map(contest_id: int) -> dict:
    rows = (db.session.query(ContestPage.book_id, ContestPage.review_status, func.count(ContestPage.id))
            .filter(ContestPage.contest_id == contest_id)
            .group_by(ContestPage.book_id, ContestPage.review_status).all())
    out = {}
    for book_id, st, n in rows:
        d = out.setdefault(book_id, {"listed": 0, "accepted": 0, "pending": 0, "needs_fix": 0, "reverted": 0})
        if st in LISTED_STATUSES:
            d["listed"] += n
        if st == 'reverted':
            d["reverted"] += n
        if st == 'accepted':
            d["accepted"] += n
        elif st == 'pending_review':
            d["pending"] += n
        elif st in NEEDS_FIX_STATUSES:
            d["needs_fix"] += n
    return out


def compute_contest_leaderboard(contest: Contest) -> list:
    acc = _accepted_expr(contest)
    rows = (db.session.query(
                ContestPage.proofreader,
                func.count(ContestPage.id),
                func.sum(case((acc, 1), else_=0)),
                func.sum(case((ContestPage.review_status == 'pending_review', 1), else_=0)),
                func.sum(case((ContestPage.review_status.in_(NEEDS_FIX_STATUSES), 1), else_=0)),
                func.sum(case((acc, ContestPage.bonus_points), else_=0)),
                func.sum(case((acc, ContestPage.base_points + ContestPage.bonus_points), else_=0)),
                func.sum(case((ContestPage.review_status == 'reverted', 1), else_=0)))
            .filter(ContestPage.contest_id == contest.id,
                    ContestPage.review_status.in_(LISTED_STATUSES + ('reverted',)),
                    ContestPage.proofreader.isnot(None))
            .group_by(ContestPage.proofreader).all())

    vrows = []
    if contest.validate_points and contest.validate_points > 0:
        # Validation earns points automatically and is never reviewed, whatever the page's review
        # status. Sync keeps `validator` only while the validation qualifies (first Proofread ->
        # Validated inside the window, page not excluded); pages proofread before the contest are
        # 'unproofread' rows that carry only a validator.
        vrows = (db.session.query(ContestPage.validator, func.count(ContestPage.id),
                                  func.sum(case((_in_tool_validation(), 1), else_=0)))
                 .filter(ContestPage.contest_id == contest.id,
                         ContestPage.wiki_level == 4,
                         ContestPage.validator.isnot(None),
                         func.lower(ContestPage.validator) != func.lower(func.coalesce(ContestPage.proofreader, "")))
                 .group_by(ContestPage.validator).all())

    excluded_low = excluded_user_keys(contest)
    blocked_low = excluded_low.union(identify_bot_users(contest.wiki_domain, [v[0] for v in vrows]) if vrows else set())

    stats = {}

    def ensure(u):
        key = u.strip().lower()
        if key not in stats:
            stats[key] = {"username": u, "submitted": 0, "accepted": 0, "validated": 0, "pending": 0,
                          "needs_fix": 0, "bonus": 0, "points": 0, "reverted": 0}
        return stats[key]

    for u, sub, acc_n, pen, nf, bonus, pts, rev in rows:
        if not u or u.lower() in blocked_low:
            continue
        s = ensure(u)
        s["reverted"] += int(rev or 0)
        s["submitted"] += int(sub or 0) - int(rev or 0)   # reverted pages no longer count as proofread
        s["accepted"] += int(acc_n or 0)
        s["pending"] += 0 if not contest.is_review_enabled else int(pen or 0)
        s["needs_fix"] += int(nf or 0)
        s["bonus"] += int(bonus or 0)
        s["points"] += int(pts or 0)

    enrolled_low = enrolled_names(contest) if vrows and submission_mode(contest) == "enroll" else None
    for v, n, in_tool in vrows:
        if not v or v.lower() in blocked_low:
            continue
        # (whoever the reviewers are now: a result must not change when somebody leaves the list later)
        if not contest.jury_gets_points:
            # "Award validation points to reviewers when validating in tool" is off: drop only the
            # pages this reviewer validated while reviewing them here. Their own validations on the
            # wiki (e.g. in a contest without review) still count like anyone else's.
            n = int(n or 0) - int(in_tool or 0)
            if n <= 0:
                continue
        if enrolled_low is not None and v.strip().lower() not in enrolled_low:
            continue                                  # enrolment contests: only enrolled people score
        s = ensure(v)
        s["validated"] += int(n or 0)
        s["points"] += int(n or 0) * contest.validate_points

    return rank_rows(list(stats.values()))


def rank_rows(board: list) -> list:
    """Sorted best first, with "rank": people equal in points, accepted and proofread pages share a place
    (1, 2, 2, 4) and stand in the order of their names."""
    def score(x):
        return x["points"], x["accepted"], x["submitted"]

    board.sort(key=lambda x: x["username"])
    board.sort(key=score, reverse=True)
    for i, r in enumerate(board):
        r["rank"] = board[i - 1]["rank"] if i and score(board[i - 1]) == score(r) else i + 1
    return board


def compute_jury_statistics(contest: Contest) -> list:
    rows = (db.session.query(ContestPage.reviewed_by, ContestPage.review_status, func.count(ContestPage.id))
            .filter(ContestPage.contest_id == contest.id, ContestPage.reviewed_by.isnot(None),
                    ContestPage.review_status.in_(['accepted', 'needs_fix', 'rejected']))
            .group_by(ContestPage.reviewed_by, ContestPage.review_status).all())
    j_map = {}
    for j_name in split_users(contest.juries):
        j_map[canonical_username(j_name).lower()] = {"username": canonical_username(j_name), "reviewed": 0, "accepted": 0, "needs_fix": 0}
    for j, st, n in rows:
        d = j_map.setdefault(canonical_username(j).lower(), {"username": j, "reviewed": 0, "accepted": 0, "needs_fix": 0})
        d["reviewed"] += n
        d["needs_fix" if st in NEEDS_FIX_STATUSES else st] += n
    if (contest.review_assignment or 'open') == 'equal':
        # equal share: how many pages wait with each reviewer, so an admin sees where the queue is stuck
        for d in j_map.values():
            d["waiting"] = 0
        for name, n in (db.session.query(func.lower(ContestPage.assigned_to), func.count(ContestPage.id))
                        .filter(ContestPage.contest_id == contest.id, ContestPage.review_status == 'pending_review',
                                ContestPage.assigned_to.isnot(None)).group_by(func.lower(ContestPage.assigned_to)).all()):
            d = j_map.get(canonical_username(name).lower())
            if d:
                d["waiting"] = n
    res = list(j_map.values())
    res.sort(key=lambda x: x["reviewed"], reverse=True)
    return res


def compute_daily_activity(contest: Contest) -> list:
    day = func.date(ContestPage.proofread_time)
    acc = _accepted_expr(contest)
    rows = (db.session.query(day, func.count(ContestPage.id), func.sum(case((acc, 1), else_=0)))
            .filter(ContestPage.contest_id == contest.id, ContestPage.review_status.in_(LISTED_STATUSES),
                    ContestPage.proofread_time.isnot(None))
            .group_by(day).order_by(day).all())
    return [{"date": str(d)[:10], "proofread": int(n), "accepted": int(a or 0)} for d, n, a in rows if d]


def backup_reminder(contest: Contest, now=None):
    now = now or utcnow()
    if contest.closed_at or contest_status(contest) in ("ended", "rejected"):
        return None  # nothing more will change: no reminder once the contest is over
    if contest.last_backup_at:
        days = (now - contest.last_backup_at).days
        return {"level": "week", "days": days} if days >= 7 else None
    age = (now - (contest.created_at or now)).days
    if age >= 30:
        return {"level": "month", "days": age}
    if age >= 7:
        return {"level": "week", "days": age}
    return None


# =====================================================================
#  App lifecycle
# =====================================================================

_schema_ready = [False]


@app.before_request
def init_db():
    if not _schema_ready[0]:
        migrate_schema()
        _schema_ready[0] = True
        db_config_warnings()
    if request.endpoint != "static":
        backup_engine.maybe_auto_snapshot(db.engine)
        try:
            purge_expired_trash()
        except Exception:
            db.session.rollback()
            log.exception("trash sweep failed")


@app.before_request
def csrf_protect():
    """Every state-changing request must carry the session's CSRF token in X-CSRF-Token."""
    reason = security.csrf_failure_reason(PUBLIC_HOSTS)
    if reason:
        log.warning("CSRF check failed (%s) for %s %s", reason, request.method, request.path)
        return err("csrf_failed", 403)
    return None


@app.after_request
def add_security_headers(resp):
    return security.apply_security_headers(resp, https=app.config["SESSION_COOKIE_SECURE"])


@app.errorhandler(404)
def handle_not_found(e):
    if request.path.startswith("/api/"):
        return err("not_found", 404)
    # (never to "//host": a control character between two slashes would be dropped from the header, and is no page)
    if len(request.path) > 1 and request.path.endswith("/") and not re.search(r"//|[\x00-\x20\\\x7f]", request.path):
        return redirect(request.path.rstrip("/") or "/")         # ".../contest/bn/x/" is the page ".../contest/bn/x"
    return _notice("This page does not exist. The address may be mistyped, or the page was removed.", 404)


@app.errorhandler(500)
def handle_server_error(e):
    """Unexpected errors: the traceback is in the server log; the API answers with JSON the UI can show."""
    if request.path.startswith("/api/"):
        return err("server_error", 500)
    return _notice("Something went wrong on the ProofSource server. Please try again; if it keeps "
                  "happening, tell the tool maintainers (details are in the server log).", 500)


def _too_large():
    return err("upload_too_large", 413, max_mb=app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024))


@app.errorhandler(413)
def handle_too_large(e):
    return _too_large() if request.path.startswith("/api/") else _notice("The upload is too large.", 413)


@app.errorhandler(ValueError)
def handle_value_error(e):
    """Bad user input (non-numeric numbers, invalid domain...) is a 400, never a 500 with a trace."""
    known = re.fullmatch(r"[a-z_]{3,40}", str(e) or "")
    if not known:                   # perhaps not the visitor's doing: leave a trace of it
        log.warning("ValueError answered with 400 on %s", request.path, exc_info=e)
    code = str(e) if known else "invalid_value"
    return err(code, 400)


def db_config_warnings():
    if not security.crypto_available():
        log.error(security.CRYPTO_MISSING_MSG)
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if db_config.is_sqlite(url):
        if os.environ.get("TOOL_TOOLSDB_USER") or os.path.exists(os.path.expanduser("~/replica.my.cnf")):
            log.warning("ProofSource is running on SQLite on Toolforge. Use ToolsDB (MariaDB): "
                        "set TOOLSDB_DATABASE and migrate with `python3 manage.py copy-db`.")
        path = backup_engine.sqlite_path_from_engine(db.engine)
        if path and os.path.exists(path):
            try:
                os.chmod(path, 0o600)   # tool homes are shared; keep the database private
            except OSError:
                pass


_ASSET_VERSIONS = {}


def asset_version(path: str) -> str:
    v = _ASSET_VERSIONS.get(path)
    if v is None:
        try:
            with open(os.path.join(app.static_folder, path), "rb") as f:
                v = hashlib.sha256(f.read()).hexdigest()[:10]
        except OSError:
            return "0"      # not remembered: only existing files get an entry
        _ASSET_VERSIONS[path] = v
    return v


def asset_url(path: str) -> str:
    """/static URL with a content hash, so browsers never keep a stale CSS/JS after a deploy."""
    return f"/static/{path}?v={asset_version(path)}"


CACHE_FOREVER = "public, max-age=31536000, immutable"
GZIP_TYPES = ("text/html", "text/css", "text/javascript", "application/javascript", "application/json", "image/svg+xml")
_GZIPPED = {}     # (static path, version) -> compressed bytes; a handful of files, compressed once per worker


@app.after_request
def speed_headers(resp):
    """Browser caching for versioned files, and compression. Toolforge's proxy compresses CSS, JS and JSON
    but not HTML; the files are compressed here once, at the best level."""
    name = (request.view_args or {}).get("filename", "") if request.endpoint == "static" else ""
    if name and resp.status_code in (200, 304):
        # a file whose URL carries its own hash never changes; the fonts are named by family and weight
        # and are never edited in place (a new font gets a new file name)
        if name.startswith("fonts/") or (request.args.get("v") and request.args.get("v") == asset_version(name)):
            resp.headers["Cache-Control"] = CACHE_FOREVER
    if (resp.status_code != 200 or request.method == "HEAD" or resp.mimetype not in GZIP_TYPES
            or resp.headers.get("Content-Encoding") or resp.headers.get("Content-Disposition", "").startswith("attachment")
            or request.headers.get("Range")):
        return resp
    resp.vary.add("Accept-Encoding")
    if not request.accept_encodings["gzip"]:
        return resp
    if name:
        key = (name, asset_version(name))
        body = _GZIPPED.get(key)
        if body is None:
            resp.direct_passthrough = False
            body = _GZIPPED[key] = gzip.compress(resp.get_data(), 9, mtime=0)
        resp.direct_passthrough = False
        resp.headers.pop("Accept-Ranges", None)
    elif resp.is_streamed or resp.direct_passthrough:
        return resp
    else:
        raw = resp.get_data()
        if len(raw) < 1000:
            return resp
        body = gzip.compress(raw, 5, mtime=0)
    resp.set_data(body)
    resp.headers["Content-Encoding"] = "gzip"
    etag, _weak = resp.get_etag()
    if etag:
        resp.set_etag(etag, weak=True)
    return resp


@app.context_processor
def template_helpers():
    return {"csp_nonce": security.csp_nonce, "asset_url": asset_url}


# UI strings (translations/<code>.json), read once and handed to the page; the browser needs no extra request
TRANSLATIONS = i18n_tools.load_translations()


TRANSLATIONS_VERSION = hashlib.sha1(json.dumps(TRANSLATIONS, sort_keys=True).encode("utf-8")).hexdigest()[:10]


@app.route("/i18n/<code>.json")
def i18n_file(code):
    """One language's UI strings, loaded when a visitor picks that language (cached for a long time: the URL carries a version)."""
    table = TRANSLATIONS.get(code)
    if table is None:
        abort(404)
    resp = jsonify(table)
    resp.headers["Cache-Control"] = CACHE_FOREVER if request.args.get("v") == TRANSLATIONS_VERSION else "public, max-age=300"
    return resp


@app.route("/i18n/<code>.js")
def i18n_script(code):
    """The same strings as a script: the page loads English and the visitor's language this way, so they are
    downloaded once and then come from the browser's cache instead of travelling inside every page."""
    table = TRANSLATIONS.get(code)
    if table is None:
        abort(404)
    return _versioned_js(f"(window.PS_I18N = window.PS_I18N || {{}})[{json.dumps(code)}] = "
                         f"{json.dumps(table, ensure_ascii=False)};\n", TRANSLATIONS_VERSION)


def _versioned_js(source: str, version: str):
    resp = Response(source, mimetype="text/javascript")
    resp.headers["Cache-Control"] = CACHE_FOREVER if request.args.get("v") == version else "no-cache"
    return resp


_PART = re.compile(r'<!-- part:([a-z]+)((?:\.[a-z]+)?) if (.+?) -->\n(.*?)<!-- /part:\1\2 -->', re.S)


def _split_page(source: str):
    """templates/index.html is the one source of the UI. It is served as a small page (head and an empty #app),
    /ui.js (the frame around every screen and the code) and one /ui/<name>.js for each screen, loaded when the
    screen is opened: everything between <!-- part:NAME if CONDITION --> and <!-- /part:NAME -->. "core" parts
    stay in /ui.js; part:NAME.MORE is a second piece of the same file (a dialog of that screen)."""
    before, rest = source.split('<div id="app"', 1)
    attrs, rest = rest.split(">", 1)
    markup, rest = rest.split('{% endraw %}<script nonce="{{ csp_nonce() }}">{% raw %}', 1)
    code, after = rest.split("</script>", 1)
    markup, tail = markup.rsplit("</div>", 1)
    if tail.strip():
        raise RuntimeError("templates/index.html: #app must be the last element before the script")
    parts = {}

    def take(m):
        name = m.group(1) + m.group(2)
        if '"' in m.group(3) or name in parts.get(m.group(1), {}):
            raise RuntimeError(f"templates/index.html: bad or repeated part {name}")
        # a part inside this one (only "core" ones) is cut out first
        parts.setdefault(m.group(1), {})[name] = _PART.sub(take, m.group(4))
        return f'<ps-part name="{name}" v-if="{m.group(3)}"></ps-part>\n'

    markup = _PART.sub(take, markup)
    if "part:" in markup or any("part:" in t for p in parts.values() for t in p.values()):
        raise RuntimeError("templates/index.html: a part is not closed")
    page = before + '<div id="app"' + attrs + "></div>\n" + after
    version = hashlib.sha256((markup + code + json.dumps(parts, sort_keys=True)).encode("utf-8")).hexdigest()[:10]

    def bundle(name):
        return (f"(window.PS_PARTS = window.PS_PARTS || {{}}).{name} = "
                f"{json.dumps({'v': version, 't': parts.get(name, {})}, ensure_ascii=False)};\n")
    script = "window.PS_TEMPLATE = " + json.dumps(markup, ensure_ascii=False) + ";\n" + bundle("core") + code
    return page, script, {n: bundle(n) for n in parts if n != "core"}, version


with open(os.path.join(app.root_path, "templates", "index.html"), encoding="utf-8") as _f:
    _PAGE_SOURCE, UI_SCRIPT, UI_PARTS, UI_VERSION = _split_page(_f.read())
_PAGE = []      # the compiled page, once per worker


@app.route("/ui.js")
def ui_script():
    return _versioned_js(UI_SCRIPT, UI_VERSION)


@app.route("/ui/<name>.js")
def ui_part(name):
    if name not in UI_PARTS:
        abort(404)
    return _versioned_js(UI_PARTS[name], UI_VERSION)


def session_info() -> dict:
    user = get_current_user()
    return {"logged_in": bool(user), "current_user": user, "is_super_admin": is_super_admin(user),
            "csrf_token": security.csrf_token()}


def render_spa(init: dict):
    init = dict(init)
    init["languages"] = i18n_tools.available_languages(TRANSLATIONS)
    init["i18n_version"] = TRANSLATIONS_VERSION
    # the page loads English plus the visitor's own language (remembered in a cookie); the rest is fetched on demand
    pick = request.cookies.get("ws_lang", "")
    if pick not in TRANSLATIONS:
        # a first visit: the browser's own language if the tool speaks it ("bn-BD" -> bn), else English
        pick = next((p for p in (v.split("-")[0].lower() for v, _q in request.accept_languages) if p in TRANSLATIONS), "en")
    init["lang_hint"] = pick
    langs = ["en"] + ([pick] if pick in TRANSLATIONS and pick != "en" else [])
    init["session"] = session_info()        # saves the page a request to /api/session
    init["csrf_token"] = init["session"]["csrf_token"]
    # what the first screen needs; the page asks for it at once, while the scripts are still loading
    init["first_data"] = (f"/api/contests/{init['contest_id']}" if init.get("contest_id")
                          else "/api/central/" + quote(init["hub_slug"], safe="") if init.get("hub_slug") else "/api/contests")
    # phone leaderboard as cards (default) or the old scrolling table: PROOFSOURCE_PHONE_LEADERBOARD=table
    init["phone_leaderboard"] = os.environ.get("PROOFSOURCE_PHONE_LEADERBOARD", "cards").strip().lower() != "table"
    init["look"] = tool_look()
    init["ui_version"] = UI_VERSION
    init["purify"] = asset_url("vendor/dompurify-3.2.6.min.js")
    first_part = "contest" if init.get("contest_id") else "central" if init.get("hub_slug") else "home"
    if not _PAGE:
        _PAGE.append(app.jinja_env.from_string(_PAGE_SOURCE))
    resp = Response(render_template(_PAGE[0], initial=init, i18n_langs=langs, i18n_version=TRANSLATIONS_VERSION,
                                    ui_version=UI_VERSION, first_part=first_part), mimetype="text/html")
    resp.headers["Cache-Control"] = "private, no-cache"     # it names the signed-in user and the current file versions
    return resp


def initial_route_data(lang=None, slug=None, hub_slug=None):
    data = {"contest_id": None, "slug": None, "hub_slug": hub_slug, "redirect_to": None}
    if slug:
        c, via_alias = find_contest_by_slug(slug)
        if c:
            data["contest_id"] = c.id
            data["slug"] = c.slug
            if via_alias or (lang and lang != c.lang_code):
                data["redirect_to"] = f"/contest/{c.lang_code}/{c.slug}"
    return data


@app.route("/favicon.ico")
def favicon_ico():
    return redirect("/static/favicon.svg", code=301)


@app.route("/")
def index():
    return render_spa(initial_route_data())


def _moved(url: str):
    """301 for search engines, but asked again every time: an address can be changed back (a -> b -> a), and a
    browser that remembered both directions would go round in circles."""
    resp = redirect(url, code=301)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/contest/<lang>/<slug>")
def contest_page(lang, slug):
    init = initial_route_data(lang, slug)
    if init["redirect_to"]:
        return _moved(init["redirect_to"])
    return render_spa(init)


@app.route("/hub/<slug>")
def hub_page_legacy(slug):
    return redirect("/central/" + quote(slug, safe=""), code=301)


@app.route("/central/<slug>")
def central_page(slug):
    return render_spa(initial_route_data(hub_slug=slug.lower()))


@app.route("/contest/<lang>/<slug>/me")
def contest_me_page(lang, slug):
    init = initial_route_data(lang, slug)
    if init["redirect_to"]:
        return _moved(init["redirect_to"] + "/me")
    init["subview"] = "me"
    return render_spa(init)


@app.route("/contest/<lang>/<slug>/user/<path:username>")
def contest_user_page(lang, slug, username):
    init = initial_route_data(lang, slug)
    if init["redirect_to"]:
        return _moved(init["redirect_to"] + "/user/" + quote(username, safe=""))
    init["subview"] = "user"
    init["username"] = username
    return render_spa(init)


def _notice(msg: str, status: int):
    """A small page for an error outside the app (a failed login, a wrong address): the fixed text given here
    and a way back to the tool. Nothing from the URL is ever rendered."""
    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light dark">'
            '<meta name="robots" content="noindex"><title>ProofSource</title></head>'
            '<body style="font-family:system-ui,sans-serif;max-width:34rem;margin:15vh auto;padding:0 1.25rem;line-height:1.55">'
            '<h1 style="font-size:1.25rem">ProofSource</h1><p>%s</p><p><a href="%s">Back to ProofSource</a></p></body></html>')
    return Response(page % (html.escape(msg), html.escape((request.script_root or "") + "/")), status=status, mimetype="text/html")


def _pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


@app.route("/login")
def oauth_login():
    if not oauth2_configured():
        return _notice("OAuth 2.0 client ID / secret not configured on server "
                      "(set OAUTH2_CLIENT_ID and OAUTH2_CLIENT_SECRET).", 500)
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    params = {
        "response_type": "code",
        "client_id": OAUTH2_CLIENT_ID,
        "redirect_uri": OAUTH2_REDIRECT_URI,
        "state": state,
    }
    if OAUTH2_USE_PKCE:
        verifier, challenge = _pkce_pair()
        session["oauth_pkce"] = verifier
        params.update(code_challenge=challenge, code_challenge_method="S256")
    else:
        session.pop("oauth_pkce", None)
    return redirect(OAUTH2_BASE + "/authorize?" + urlencode(params))

@app.route("/oauth-callback")
@app.route("/auth/callback")
def oauth_callback():
    if request.args.get("error"):
        # Never echo the query string back: it is attacker-controlled (reflected XSS).
        return _notice("Login was cancelled or refused by Wikimedia. Please go back and try again.", 400)
    code = request.args.get("code")
    state = request.args.get("state") or ""
    expected = session.pop("oauth_state", None)
    verifier = session.pop("oauth_pkce", None)
    if not code:
        return redirect(url_for("index"))
    if not expected or not secrets.compare_digest(state.encode("utf-8"), str(expected).encode("utf-8")):
        return _notice("OAuth state mismatch (session expired?). Please go back and click Login again.", 400)
    try:
        req = {"grant_type": "authorization_code", "code": code, "redirect_uri": OAUTH2_REDIRECT_URI}
        if verifier:
            req["code_verifier"] = verifier
        js = _token_request(req)
        username = _fetch_username(js["access_token"])
    except Exception:
        log.exception("OAuth callback failed")
        return _notice("Login failed while talking to Wikimedia. Please go back and try again.", 400)

    try:
        old = get_login_record()
        if old:
            db.session.delete(old)
        purge_expired_logins()
        rec = OAuthLogin(
            id=secrets.token_hex(32),
            username=username,
            access_token=_enc(js["access_token"]),
            refresh_token=_enc(js.get("refresh_token")),
            expires_at=_expiry_from(js)
        )
        db.session.add(rec)
        db.session.commit()
    except Exception:
        db.session.rollback()
        log.exception("Could not store the login of %s", username)
        return _notice("Wikimedia confirmed your account, but ProofSource could not save the login. "
                      "Please try again in a minute; if it keeps happening, tell the tool maintainers "
                      "(details are in the server log).", 500)
    session.clear()            # new session (prevents fixation); a fresh CSRF token is issued lazily
    session.permanent = True
    session["login_id"] = rec.id
    return redirect(url_for("index"))

@app.route("/logout", methods=["POST"])
def oauth_logout():
    rec = get_login_record()
    if rec:
        db.session.delete(rec)
        db.session.commit()
    session.clear()
    g.pop("login_cache", None)
    return jsonify({"success": True, "csrf_token": security.csrf_token()})


@app.route("/api/session", methods=["GET"])
def api_session():
    return jsonify(session_info())


@app.route("/api/wikis", methods=["GET"])
def api_wikis():
    """Every Wikisource a contest can run on (live from Meta-Wiki's site matrix, cached for a day).
    A new Wikisource appears here by itself; a domain missing from the list can still be typed in."""
    return jsonify(wiki_engine.list_wikisources())


def _wiki_lookup_guard():
    """Shared checks of the two book-lookup endpoints: (domain, error response)."""
    if not get_current_user():
        return None, err("auth_required", 401)
    domain = normalize_wiki_domain(request.args.get("wiki"))
    if not domain:
        return None, err("invalid_project")
    return domain, rate_limit("lookup", 240, 600)


@app.route("/api/wiki/index-search", methods=["GET"])
def api_index_search():
    """Suggestions while an admin types a book name: index pages starting with ?q= on ?wiki=."""
    domain, bad = _wiki_lookup_guard()
    if bad:
        return bad
    q = clip(request.args.get("q"), 200)
    if len(q) < 2:
        return jsonify({"success": True, "titles": []})
    try:
        titles = wiki_engine.search_index_titles(domain, q)
    except Exception:
        titles = []
    return jsonify({"success": True, "titles": titles})


@app.route("/api/wiki/index-info", methods=["GET"])
def api_index_info():
    """Checks a book before it is added: does the index exist, how many pages does it have?"""
    domain, bad = _wiki_lookup_guard()
    if bad:
        return bad
    title = clip(request.args.get("title"), 300)
    if not title:
        return err("book_title_required")
    return jsonify({"success": True, **wiki_engine.index_info(domain, title)})


# =====================================================================
#  Contests
# =====================================================================

@app.route("/api/contests/by-slug/<lang>/<slug>", methods=["GET"])
def api_contest_by_slug(lang, slug):
    c, via_alias = find_contest_by_slug(slug)
    if not c or not can_see_contest(c, get_current_user()):
        return jsonify({"found": False}), 404
    return jsonify({"found": True, "contest_id": c.id, "slug": c.slug, "lang_code": c.lang_code, "via_alias": via_alias})


@app.route("/api/contests", methods=["GET"])
def api_list_contests():
    now = utcnow()
    current_user = get_current_user()
    contests = Contest.query.filter(Contest.deleted_at.is_(None)).order_by(Contest.start_time.desc()).all()

    counts = {}
    for cid, st, n in (db.session.query(ContestPage.contest_id, ContestPage.review_status, func.count(ContestPage.id))
                       .group_by(ContestPage.contest_id, ContestPage.review_status).all()):
        d = counts.setdefault(cid, {"listed": 0, "accepted": 0, "pending": 0})
        if st in LISTED_STATUSES:
            d["listed"] += n
        if st == 'accepted':
            d["accepted"] += n
        if st == 'pending_review':
            d["pending"] += n
    book_counts, page_totals = {}, {}
    for b_cid, b_total, b_excl, b_active in db.session.query(IndexBook.contest_id, IndexBook.total_pages,
                                                             IndexBook.excluded_pages, IndexBook.is_active).all():
        book_counts[b_cid] = book_counts.get(b_cid, 0) + bool(b_active)      # as on the contest page
        if b_active and b_total:
            excl = len([p for p in parse_excluded_pages_spec(b_excl) if 1 <= p <= b_total])
            page_totals[b_cid] = page_totals.get(b_cid, 0) + max(0, b_total - excl)

    if current_user:       # may they approve? asks each wiki once an hour or so: all wikis at the same time
        _side_by_side([lambda d=d: is_user_wiki_admin(d, current_user) for d in
                       {c.wiki_domain for c in contests if c.approval_status in ('rejected', 'pending')}])
    result = []
    for c in contests:
        is_adm = is_contest_admin(c, current_user)
        if c.approval_status == 'rejected' and not can_see_contest(c, current_user):
            continue        # (the list and the contest's own address agree on who sees a rejected contest)
        can_approve = can_approve_contest(c, current_user) if c.approval_status == 'pending' and current_user and not c.hub_id else False
        cnt = counts.get(c.id, {"listed": 0, "accepted": 0, "pending": 0})
        result.append({
            "id": c.id, "slug": c.slug, "lang_code": c.lang_code, "title": c.title,
            "description": c.description, "wiki_domain": c.wiki_domain,
            "start_iso": iso(c.start_time), "end_iso": iso(c.end_time),
            "status": contest_status(c, now), "approval_status": c.approval_status,
            "created_by": c.created_by, "book_count": book_counts.get(c.id, 0),
            "listed_pages": cnt["listed"],
            "accepted_pages": cnt["accepted"] if c.is_review_enabled else cnt["accepted"] + cnt["pending"],   # as on the contest page
            "total_pages": page_totals.get(c.id, 0),
            "is_admin": is_adm, "is_jury": is_reviewer(c, current_user), "can_approve": can_approve,
            "review_enabled": c.is_review_enabled, "closed": bool(c.closed_at),
            "hub_slug": c.hub.slug if c.hub else None,
        })
    centrals = [central_brief(h, now) for h in Hub.query.filter(Hub.deleted_at.is_(None)).order_by(Hub.start_time.desc()).all()
                if can_see_central(h, current_user)]
    delete_requests = []
    if is_super_admin(current_user):
        delete_requests = ([{"type": "contest", "id": c.id, "slug": c.slug, "lang_code": c.lang_code, "title": c.title,
                             **delete_request_info(c)} for c in contests if c.delete_requested_by] +
                           [{"type": "central", "slug": h.slug, "title": h.title, **delete_request_info(h)}
                            for h in Hub.query.filter(Hub.delete_requested_by.isnot(None), Hub.deleted_at.is_(None)).all()])
    return jsonify({"contests": result, "centrals": centrals, "delete_requests": delete_requests})


MAX_BOOKS_PER_REQUEST = 100


def _find_book(cid: int, base_name: str):
    """The contest's row for this book, however its name was written when it was added (Foo_bar.pdf, foo bar.pdf)."""
    key = wiki_engine._title_key(base_name)
    rows = [b for b in IndexBook.query.filter_by(contest_id=cid).order_by(IndexBook.id).all()
            if wiki_engine._title_key(b.base_name) == key]
    return next((b for b in rows if b.is_active), rows[0] if rows else None)


class ContestClosed(Exception):
    """The contest was closed while a request was working on it: its results are final."""


def _book_row(contest: Contest, base_name: str, title: str, total_pages: int):
    """(the contest's row for this book, was it there already?); (None, True) when it is already active.
    The contest row is locked first, so two requests at the same moment cannot both add the book (its pages
    would count twice)."""
    cid = contest.id            # read before the commit: the lock has to be the new transaction's first statement,
    db.session.commit()         # or MariaDB shows this request the books as they were before it waited
    Contest.query.filter(Contest.id == cid).update({"id": cid}, synchronize_session=False)
    if contest.closed_at or contest.deleted_at:         # (the commit made this a fresh read)
        db.session.commit()
        raise ContestClosed()
    book = _find_book(cid, base_name)
    if book:
        if book.is_active:
            db.session.commit()
            return None, True
        book.is_active, book.title = True, title
        return book, True
    book = IndexBook(contest_id=contest.id, title=title, base_name=base_name, total_pages=total_pages,
                     custom_points=None, excluded_pages="", is_active=True)
    db.session.add(book)
    return book, False


def _name_unsure(wiki_domain: str, base_name: str) -> bool:
    """The wiki's own namespace names could not be read, so what stands before the colon may be its word for
    "Index": the book would be stored under a wrong name and never find a page."""
    return ":" in base_name and not get_namespace_prefixes(wiki_domain).get("resolved")


def add_books_from_multiline(contest: Contest, raw_books: str):
    """(titles added, lines that were not). A book that is already in the contest is neither."""
    lines = [b.strip() for b in str(raw_books or "").replace("\r", "\n").split("\n") if b.strip()]
    added, skipped = [], lines[MAX_BOOKS_PER_REQUEST:]     # every book costs wiki API calls
    deadline = sync_deadline()      # shared by all the books of this request
    for raw_b in lines[:MAX_BOOKS_PER_REQUEST]:
        base_name = extract_base_book_name(contest.wiki_domain, raw_b)
        norm_title = normalize_index_title(contest.wiki_domain, raw_b)
        if not base_name or len(norm_title) > LEN_TITLE or _name_unsure(contest.wiki_domain, base_name):
            skipped.append(raw_b)
            continue
        known = _find_book(contest.id, base_name)
        if known and known.is_active:
            continue
        total = known.total_pages if known else fetch_index_page_count(contest.wiki_domain, base_name)
        try:
            b_obj, was_there = _book_row(contest, base_name, norm_title, total)
        except ContestClosed:
            skipped.append(raw_b)
            continue
        if b_obj is None:
            continue
        db.session.flush()
        if was_there:
            forget_page_revs(book_id=b_obj.id)
            _recalc_points(contest, b_obj)
        log_action(contest.id, "book_add", norm_title)
        db.session.commit()         # stored before the wiki is read: a failed first sync never loses the book
        added.append(norm_title)
        if deadline is None or time.monotonic() < deadline:
            sync_book_if_free(contest, b_obj, full=False, deadline=deadline)
        else:
            contest.last_synced_at = None       # out of time: the next visit reads it
            db.session.commit()
    return added, [s[:200] for s in skipped]


@app.route("/api/contests", methods=["POST"])
def api_create_contest():
    current_user = get_current_user()
    if not current_user:
        return err("auth_required", 401)
    data = json_body()
    if not clip(data.get("title"), LEN_TITLE):
        return err("title_required")
    raw_books = _text_value(data.get("books"))      # refused before anything is stored
    try:
        start_t = parse_dt_in(data.get("start_time"))
        end_t = parse_dt_in(data.get("end_time"))
    except ValueError:
        return err("invalid_dates")
    if not start_t or not end_t:
        return err("invalid_dates")
    if end_t <= start_t:
        return err("end_before_start")

    wiki_domain = normalize_wiki_domain(data.get("wiki_domain") or "bn.wikisource.org")
    if not wiki_domain:
        return err("invalid_project")
    if data.get("jury_mode", JURY_MODES[0]) not in JURY_MODES or \
            data.get("reject_action", REJECT_ACTIONS[0]) not in REJECT_ACTIONS:
        return err("invalid_value")
    link = str(data.get("link") or "").strip()
    if link and not security.safe_http_url(link):
        return err("invalid_link")
    try:
        conflicts = clean_conflicts(data.get("review_conflicts"))
    except ValueError as e:
        return err(str(e))
    limited = rate_limit("create", 10, 3600, current_user)
    if limited:
        return limited
    auto_approved = is_user_wiki_admin(wiki_domain, current_user)
    admins_raw = with_user(current_user, clip(data.get("admins"), LEN_USERS))

    c = Contest(
        rules_version=RULES_VERSION,
        slug=generate_unique_slug(data.get("slug", "")),
        title=clip(data["title"], LEN_TITLE),
        description=clip(data.get("description"), LEN_TEXT),
        wiki_domain=wiki_domain, start_time=start_t, end_time=end_t,
        proofread_points=to_int(data.get("proofread_points"), 3, 0, 10000),
        validate_points=to_int(data.get("validate_points"), 0, 0, 10000),
        max_bonus_points=to_int(data.get("max_bonus_points"), 0, 0, 10000),
        jury_mode=data.get("jury_mode", "accept_reject"),
        jury_gets_points=as_bool(data.get("jury_gets_points"), False),
        reject_action=data.get("reject_action", "hold_batch"),
        created_by=current_user, admins=admins_raw,
        juries=clip(data.get("juries"), LEN_USERS) or with_user(current_user),
        excluded_users=clip(data.get("excluded_users"), LEN_USERS), review_conflicts=conflicts,
        approval_status='approved' if auto_approved else 'pending',
        approved_by=current_user if auto_approved else None,
        review_enabled=as_bool(data.get("review_enabled"), True),
        bulk_review_enabled=as_bool(data.get("bulk_review_enabled"), False),
        announcement_en=clip(data.get("announcement_en"), LEN_TEXT),
        announcement_bn=clip(data.get("announcement_bn"), LEN_TEXT),
        link=link,
        review_assignment="equal" if data.get("review_assignment") == "equal" else "open",
        submission_mode=data.get("submission_mode") if data.get("submission_mode") in SUBMISSION_MODES else "auto",
        allow_custom_points=as_bool(data.get("allow_custom_points"), True),
        last_synced_at=utcnow())
    for attempt in range(5):
        try:
            with db.session.begin_nested():
                db.session.add(c)
                db.session.flush()
            break
        except IntegrityError:              # somebody else took this address a moment ago: the next free one
            if attempt == 4:
                raise
            db.session.rollback()           # (MariaDB: only a new transaction sees the other contest)
            c.slug = generate_unique_slug(data.get("slug", ""))
    log_action(c.id, "contest_create", c.slug, new={"title": c.title, "start": iso(c.start_time), "end": iso(c.end_time)})
    db.session.commit()
    _, skipped = add_books_from_multiline(c, raw_books)
    return jsonify({"success": True, "contest_id": c.id, "slug": c.slug, "lang_code": c.lang_code,
                    "approval_status": c.approval_status, "books_skipped": skipped})


@app.route("/api/contests/<int:cid>/approve", methods=["POST"])
def api_approve_contest(cid):
    c = live_contest(cid)
    current_user = get_current_user()
    if not can_approve_contest(c, current_user) or c.hub_id:     # a central contest's project is approved with the central contest
        return err("approve_forbidden", 403)
    decision = json_body().get("decision")          # never a default: an unreadable request must not approve
    if decision not in ("approved", "rejected"):
        return err("invalid_value", 400)
    if c.closed_at:
        return err("contest_closed", 409)
    old = c.approval_status
    if decision == old:
        return jsonify({"success": True, "approval_status": old, "unchanged": True})
    c.approval_status = decision
    c.approved_by = current_user
    log_action(c.id, "contest_approval", c.slug, old=old, new=c.approval_status)
    db.session.commit()
    return jsonify({"success": True, "approval_status": c.approval_status})


# ---------- appearance: tool-wide defaults and a contest's own, set by tool admins; visitors change their own copy in the browser ----------
LB_DESIGNS = ("classic", "bar", "icons", "compact", "table", "podium", "race")
LOOK_DEVICES = ("phone", "desktop")        # every setting has a value for each
PHONE_DESIGN = "table"                     # phones start with the small table
# setting -> (value until a tool admin changes it, allowed values)
LOOK = {
    "theme": ("light", ("light", "dark", "auto")),
    "size": ("m", ("s", "m", "l", "xl")),
    "digits": ("lang", ("lang", "latn")),
    "spacing": ("normal", ("normal", "tight")),
    "design": ("classic", LB_DESIGNS),                 # phones: PHONE_DESIGN
    "podium": ("auto", ("auto", "all", "none")),       # auto: only in the podium design
    "race": ("0", ("1", "0")),                         # the row fills with its share of the first place's points, in any design
    "my_rank": ("1", ("1", "0")),
    "legend": ("1", ("1", "0")),
    "rows": ("50", ("25", "50", "100", "200")),
}
LOOK_CONTEST = ("design", "podium", "race", "my_rank", "legend", "rows")     # what one contest can have of its own
LOOK_OPEN = "look_open"     # designs visitors may pick for themselves, comma-separated ("" = none)


def look_row(key: str, device: str) -> str:
    """The row of tool_settings that holds this setting."""
    return f"lb_{device}" if key == "design" else f"look_{key}_{device}"


def tool_look() -> dict:
    """{"phone": {setting: value}, "desktop": {...}, "open": [designs]}. A setting saved before devices were
    separate (row look_<setting>) counts for both until one of its own is saved."""
    names = [look_row(k, d) for k in LOOK for d in LOOK_DEVICES] + [f"look_{k}" for k in LOOK] + [LOOK_OPEN]
    rows = {s.name: s.value or "" for s in ToolSetting.query.filter(ToolSetting.name.in_(names)).all()}
    out = {d: {k: next((rows[n] for n in (look_row(k, d), f"look_{k}") if rows.get(n) in ok),
                    PHONE_DESIGN if (d, k) == ("phone", "design") else default)
               for k, (default, ok) in LOOK.items()} for d in LOOK_DEVICES}
    opened = rows.get(LOOK_OPEN)
    out["open"] = list(LB_DESIGNS) if opened is None else [d for d in LB_DESIGNS if d in opened.split(",")]
    return out


def contest_look(c: Contest) -> dict:
    """The contest's own settings, {"phone": {setting: value}, "desktop": {...}}; a missing one follows the tool."""
    try:
        saved = json.loads(c.look or "{}")
    except ValueError:
        saved = {}
    out = {}
    for d in LOOK_DEVICES:
        mine = saved.get(d) if isinstance(saved, dict) else None
        mine = {**(mine if isinstance(mine, dict) else {}), "design": getattr(c, f"lb_{d}")}
        out[d] = {k: mine[k] for k in LOOK_CONTEST if isinstance(mine.get(k), str) and mine[k] in LOOK[k][1]}
    return out


def _look_input(data: dict, keys, allow_empty=False):
    """{device: {setting: value}} from a request, "" = follow the tool (only where allowed); None when anything is unknown."""
    out = {}
    for d, settings in data.items():
        if d not in LOOK_DEVICES or not isinstance(settings, dict):
            return None
        for k, v in settings.items():
            if k not in keys or not isinstance(v, str) or not (v in LOOK[k][1] or (allow_empty and v == "")):
                return None
            out.setdefault(d, {})[k] = v
    return out or None


@app.route("/api/admin/appearance", methods=["GET", "POST"])
def api_tool_appearance():
    user = get_current_user()
    if not is_super_admin(user):
        return err("super_admin_only", 403)
    if request.method == "POST":
        new, body = {}, dict(json_body())
        if "open" in body:
            opened = body.pop("open")
            if not isinstance(opened, list) or any(not isinstance(d, str) or d not in LB_DESIGNS for d in opened):
                return err("invalid_value")
            new[LOOK_OPEN] = ",".join(d for d in LB_DESIGNS if d in opened)
        picked = _look_input(body, LOOK)
        if picked is None and (body or not new):
            return err("invalid_value")
        now = tool_look()
        old = {look_row(k, d): now[d][k] for d in LOOK_DEVICES for k in LOOK}
        old[LOOK_OPEN] = ",".join(now["open"])
        new.update({look_row(k, d): v for d, settings in (picked or {}).items() for k, v in settings.items()})
        for name, value in new.items():
            if value == old[name]:
                continue
            row = db.session.get(ToolSetting, name)
            if not row:
                row = ToolSetting(name=name)
                db.session.add(row)
            row.value, row.updated_by = value, user
            log_action(None, "tool_setting_change", name, old=old[name], new=value, username=user)
        db.session.commit()
    return jsonify({"success": True, "look": tool_look()})


@app.route("/api/contests/<int:cid>/appearance", methods=["POST"])
def api_contest_appearance(cid):
    """One contest's own appearance. Only looks change, so a closed contest can be changed too."""
    c = live_contest(cid)
    user = get_current_user()
    if not is_super_admin(user):
        return err("super_admin_only", 403)
    picked = _look_input(json_body(), LOOK_CONTEST, allow_empty=True)
    if picked is None:
        return err("invalid_value")
    look = contest_look(c)
    for d, settings in picked.items():
        for k, v in settings.items():
            old = look[d].pop(k, "")
            if v:
                look[d][k] = v
            if v != old:
                log_action(c.id, "config_change", f"look_{k}_{d}", old=old, new=v, username=user)
        setattr(c, f"lb_{d}", look[d].get("design"))
    rest = {d: {k: v for k, v in look[d].items() if k != "design"} for d in LOOK_DEVICES}
    c.look = json.dumps(rest) if any(rest.values()) else None
    db.session.commit()
    return jsonify({"success": True, "look": contest_look(c)})


def effective_page_count(b) -> int:
    """The pages of a book that take part: all of them but the excluded ones."""
    excl = parse_excluded_pages_spec(b.excluded_pages)
    if b.total_pages > 0:
        excl = [p for p in excl if 1 <= p <= b.total_pages]
    return max(0, b.total_pages - len(excl))


def contest_payload(c: Contest, current_user):
    now = utcnow()
    is_adm = is_contest_admin(c, current_user)
    is_jry = is_reviewer(c, current_user)
    can_app = can_approve_contest(c, current_user) if c.approval_status in ('pending', 'rejected') and current_user and not c.hub_id \
        and not c.closed_at else False         # (a closed contest is reopened first)

    bstats = book_stats_map(c.id)
    books_data = []
    total_book_pages = 0
    for b in c.books:
        effective_pages = effective_page_count(b)
        if b.is_active:
            total_book_pages += effective_pages
        st = bstats.get(b.id, {"listed": 0, "accepted": 0, "pending": 0, "needs_fix": 0, "reverted": 0})
        accepted = st["accepted"] + (0 if c.is_review_enabled else st["pending"])
        bs, be = b.window(c)
        books_data.append({
            "id": b.id, "title": b.title, "base_name": b.base_name, "total_pages": b.total_pages,
            "effective_pages": effective_pages, "points": get_book_points(c, b),
            "custom_points": b.custom_points, "excluded_pages": b.excluded_pages or "",
            "is_active": b.is_active, "listed": st["listed"], "accepted": accepted,
            "pending": st["pending"] if c.is_review_enabled else 0, "needs_fix": st["needs_fix"],
            "reverted": st["reverted"], "start_iso": iso(b.start_time), "end_iso": iso(b.end_time),
            "effective_start_iso": iso(bs), "effective_end_iso": iso(be),
        })

    totals = {"listed": 0, "accepted": 0, "pending": 0, "reverted": 0}
    for st in bstats.values():
        totals["reverted"] += st["reverted"]
        totals["listed"] += st["listed"]
        totals["accepted"] += st["accepted"]
        totals["pending"] += st["pending"]
    if not c.is_review_enabled:
        totals["accepted"] += totals["pending"]
        totals["pending"] = 0
    rejected_hold_count = ContestPage.query.filter_by(contest_id=c.id, review_status='rejected', wiki_level=3).count()

    mode = submission_mode(c)
    my_needs_fix, my_pages_count, enrolled_me, my_eligible = [], 0, False, 0
    if current_user:
        enrolled_me = mode == "enroll" and is_enrolled(c, current_user)
        if mode == "manual":
            my_eligible = _eligible_query(c, current_user).count()
        my_needs_fix = [
            {"id": p.id, "page_title": p.page_title, "proofreader": p.proofreader, "jury_note": p.jury_note}
            for p in ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status.in_(NEEDS_FIX_STATUSES),
                                              ContestPage.proofreader == current_user).limit(200).all()]
        my_pages_count = _user_pages_query(c, current_user).count()

    leaderboard = compute_contest_leaderboard(c)
    stale = (not c.last_synced_at) or (now - c.last_synced_at).total_seconds() > 300
    titles = {b.id: b.title for b in c.books}
    reverted = [{
        "id": p.id, "page_title": p.page_title, "book_title": titles.get(p.book_id, ""), "page_number": p.page_number,
        "proofreader": p.proofreader, "reverted_from": p.reverted_from, "reason": p.revert_reason or "ineligible",
        "wiki_level": p.wiki_level, "reverted_iso": iso(p.reverted_at)}
        for p in ContestPage.query.filter_by(contest_id=c.id, review_status='reverted')
                                  .order_by(ContestPage.reverted_at.desc(), ContestPage.id.desc()).limit(500).all()]
    held = [_held_row(p, titles) for p in ContestPage.query.filter(
        ContestPage.contest_id == c.id, ContestPage.credit_dispute.isnot(None))
        .order_by(ContestPage.book_id, ContestPage.page_number).limit(500).all() if _dispute_of(p)]
    enrolled = []
    if mode == "enroll":
        enrolled = [{"username": e.username, "iso": iso(e.created_at)}
                    for e in Enrollment.query.filter_by(contest_id=c.id).order_by(Enrollment.created_at.asc()).limit(5000).all()]

    return {
        "contest": {
            "id": c.id, "slug": c.slug, "lang_code": c.lang_code, "title": c.title,
            "description": c.description, "wiki_domain": c.wiki_domain,
            "start_time": c.start_time.strftime(DT_FMT_IN), "end_time": c.end_time.strftime(DT_FMT_IN),
            "start_iso": iso(c.start_time), "end_iso": iso(c.end_time),
            "last_synced_iso": iso(c.last_synced_at),
            "status": contest_status(c, now), "approval_status": c.approval_status,
            "created_by": c.created_by, "approved_by": c.approved_by,
            "proofread_points": c.proofread_points, "validate_points": c.validate_points,
            "max_bonus_points": c.max_bonus_points or 0, "jury_mode": c.jury_mode,
            "jury_gets_points": c.jury_gets_points, "reject_action": c.reject_action,
            "admins": c.admins, "juries": c.juries,
            "juries_list": split_users(c.juries), "admins_list": split_users(c.admins),
            "excluded_users": (c.excluded_users or "") if is_adm else "",       # only the settings form shows it
            "review_conflicts": (c.review_conflicts or "") if is_adm else "",   # (private: who is related to whom)
            "unassigned_pages": _unassigned_count(c) if is_adm else 0,
            "review_enabled": c.is_review_enabled, "bulk_review_enabled": bool(c.bulk_review_enabled),
            "announcement_en": c.announcement_en or "", "announcement_bn": c.announcement_bn or "",
            "link": security.safe_http_url(c.link or ""),
            "hub_slug": c.hub.slug if c.hub else "", "hub_title": c.hub.title if c.hub else "",
            "locked_fields": locked_fields(c),
            "delete_request": delete_request_info(c) if is_adm else None,
            "can_request_delete": is_listed_admin(c, current_user) and not c.hub_id,
            "can_delete": can_delete(c, current_user) and not c.hub_id,
            "is_super_admin": is_super_admin(current_user),
            "allow_custom_points": allows_custom_points(c), "allow_bonus": allows_bonus(c),
            "custom_points_choice": (c.hub.custom_points_policy if c.hub else "project"),
            "review_assignment": c.review_assignment or "open",
            "validation_enabled": bool(c.validate_points and c.validate_points > 0),
            "validation_visible": validation_visible(c, current_user),
            "my_review_stats": my_review_stats(c, current_user) if is_jry and c.is_review_enabled else None,
            "is_admin": is_adm, "is_jury": is_jry, "can_approve": can_app,
            "my_pages_count": my_pages_count,
            "last_backup_iso": iso(c.last_backup_at) if is_adm else None,
            "backup_reminder": backup_reminder(c, now) if is_adm else None,
            "needs_sync": stale and c.approval_status == "approved" and not c.closed_at and (is_adm or not sync_admin_only(c)),
            # (before the start there is nothing to read for a visitor; an admin may still check the books)
            # (Sync answers "not approved" until the contest is approved: no button that can only refuse)
            "can_sync": c.approval_status == "approved" and not c.closed_at and (is_adm or (not sync_admin_only(c) and now >= c.start_time)),
            "closed": bool(c.closed_at), "closed_iso": iso(c.closed_at), "closed_by": c.closed_by or "",
            "submission_mode": mode,
            "submission_choice": (c.hub.submission_policy or "project") if c.hub else "project",
            "is_enrolled": enrolled_me, "enrolled_count": len(enrolled),
            "my_eligible_count": my_eligible,
            "can_enroll": mode == "enroll" and c.approval_status == "approved" and now <= last_moment(c.end_time) and not c.closed_at,
            # (nothing can be submitted before the start; after the end there is a day's grace, shown to the user)
            "can_submit": mode == "manual" and c.approval_status == "approved" and c.start_time <= now <= last_moment(c.end_time) + SUBMIT_GRACE
                          and not c.closed_at,
            "submit_until_iso": iso(last_moment(c.end_time) + SUBMIT_GRACE) if mode == "manual" else None,
            "sync_running": bool(c.sync_started_at and (now - c.sync_started_at).total_seconds() < 600),
            "look": contest_look(c),
        },
        "stats": {
            "total_books": len([b for b in c.books if b.is_active]),
            "total_book_pages": total_book_pages,
            "listed_pages": totals["listed"], "accepted_pages": totals["accepted"],
            "pending_pages": totals["pending"],
            "reviewed_pages": max(0, totals["listed"] - totals["pending"]), "rejected_hold_count": rejected_hold_count,
            "participants": len(leaderboard), "reverted_pages": totals["reverted"],
            "validated_pages": sum(r["validated"] for r in leaderboard),
        },
        "reverted": reverted,
        "held": held,
        "held_waiting": sum(1 for h in held if h["status"] == HELD),
        "can_decide_credit": bool(is_jry and not c.closed_at and c.approval_status == "approved"),
        "enrolled": enrolled,
        "books": books_data,
        "leaderboard": leaderboard,
        "jury_stats": compute_jury_statistics(c) if c.is_review_enabled else [],
        "daily_activity": compute_daily_activity(c),
        "needs_fix_alerts": my_needs_fix,
    }


@app.route("/api/contests/<int:cid>", methods=["GET"])
def api_get_contest(cid):
    """Returns cached data immediately. ?sync=1 forces a blocking sync (manual button)."""
    c = live_contest(cid)
    user = get_current_user()
    if not can_see_contest(c, user):
        abort(404)       # the list hides rejected contests too
    if request.args.get("sync") == "1" and c.approval_status == "approved" and user \
            and (not sync_admin_only(c) or is_contest_admin(c, user)) \
            and not _sync_too_soon(c, True) and rate_limit("sync", 10, 600, user) is None:
        sync_contest_books(c, deadline=sync_deadline())
    return jsonify(contest_payload(c, user))


def _sync_too_soon(c: Contest, force: bool) -> bool:
    """A sync walks the wiki history of every changed page; never run them back to back."""
    if not c.last_synced_at:
        return False
    age = (utcnow() - c.last_synced_at).total_seconds()
    return age < (app.config["FORCED_SYNC_MIN_SECONDS"] if force else 120)


@app.route("/api/contests/<int:cid>/close", methods=["POST"])
def api_close_contest(cid):
    """Close (results are final: no sync, reviews, submissions or result-changing settings) or reopen.
    Only the contest's admins and the tool admins."""
    c = live_contest(cid)
    user = get_current_user()
    if not is_contest_admin(c, user):
        return err("admin_only", 403)
    close = as_bool(json_body().get("closed"), None)
    if close is None:
        return err("invalid_value")
    if close == bool(c.closed_at):
        return jsonify({"success": True, "closed": close, "unchanged": True})
    if close:
        if c.approval_status != "approved":         # nothing to make final yet, and it could not be approved any more
            return err("contest_awaiting_approval")
        c.closed_at, c.closed_by = utcnow(), user
        c.sync_started_at = None
        log_action(c.id, "contest_closed", c.slug, new=iso(c.closed_at))
    else:
        log_action(c.id, "contest_reopened", c.slug, old={"closed_at": iso(c.closed_at), "closed_by": c.closed_by})
        c.closed_at, c.closed_by = None, None
        c.last_synced_at = None          # catch up with the wiki on the next visit
        if c.hub_id:                     # the central rules may have changed while it was closed
            _take_central_rules(c, True, True, user)
    db.session.commit()
    if not close and c.hub_id:
        assign_pending(c, rebalance=True)
    return jsonify({"success": True, "closed": close})


@app.route("/api/contests/<int:cid>/sync", methods=["POST"])
def api_sync_contest(cid):
    """Background sync called by the frontend after showing cached data."""
    c = live_contest(cid)
    if c.approval_status != "approved":
        return jsonify({"success": True, "skipped": True, "reason": "not_approved"})
    if c.closed_at:
        return jsonify({"success": True, "skipped": True, "reason": "closed"})
    user = get_current_user()
    if sync_admin_only(c) and not is_contest_admin(c, user):
        return jsonify({"success": True, "skipped": True, "reason": "admin_only"})
    force = as_bool(json_body().get("force")) and bool(user)   # only logged-in users can force a sync
    if _sync_too_soon(c, force):
        return jsonify({"success": True, "skipped": True, "reason": "fresh"})
    limited = rate_limit("sync", 10, 600, user) if force else None
    if limited:
        return limited
    res = sync_contest_books(c, deadline=sync_deadline())
    return jsonify({"success": True, **res})


CONFIG_FIELDS_TEXT = ["title", "description", "wiki_domain", "jury_mode", "reject_action", "admins", "juries",
                      "excluded_users", "announcement_en", "announcement_bn", "review_assignment", "submission_mode",
                      "review_conflicts"]
CONFIG_FIELDS_INT = ["proofread_points", "validate_points", "max_bonus_points"]
CONFIG_FIELDS_BOOL = ["jury_gets_points", "review_enabled", "bulk_review_enabled", "allow_custom_points"]
BOOL_DEFAULTS = {"review_enabled": True, "allow_custom_points": True}


@app.route("/api/contests/<int:cid>/config", methods=["POST"])
def api_update_contest_config(cid):
    c = live_contest(cid)
    if not is_contest_admin(c, get_current_user()):
        return err("admin_only", 403)
    data = dict(json_body())
    locked = set(locked_fields(c))
    if c.closed_at and as_bool(data.get("seen_open"), False) and locked & set(data):
        return err("contest_closed", 409)       # closed by somebody else while this form was open: say so, change nothing
    for f in locked:
        data.pop(f, None)
    raw_books = _text_value(data.get("books"))      # refused before anything is stored
    if data.get("submission_mode") not in (None,) + SUBMISSION_MODES:
        return err("invalid_value")
    if data.get("review_assignment") not in (None, "open", "equal") or \
            data.get("jury_mode") not in (None,) + JURY_MODES or \
            data.get("reject_action") not in (None,) + REJECT_ACTIONS:
        return err("invalid_value")
    if "title" in data and not clip(data.get("title"), LEN_TITLE):
        return err("title_required")
    if data.get("review_conflicts") is not None:
        try:
            data["review_conflicts"] = clean_conflicts(data["review_conflicts"])
        except ValueError as e:
            return err(str(e))
    domain_changed = False
    started = utcnow() >= c.start_time
    if "wiki_domain" in data and data["wiki_domain"] is not None:
        dom = normalize_wiki_domain(data["wiki_domain"])
        if not dom:
            return err("invalid_project")
        data["wiki_domain"] = dom
        domain_changed = dom != c.wiki_domain
        if domain_changed and started:
            return err("project_locked")      # the project cannot change once the contest has begun
        if domain_changed and _has_contest_data(c.id):
            # the books and pages belong to the old wiki; pointing them at another one would
            # leave every page title and proofreader wrong
            return err("wiki_has_data")

    changes = {}
    try:
        new_start = parse_dt_in(data["start_time"]) if data.get("start_time") else c.start_time
        new_end = parse_dt_in(data["end_time"]) if data.get("end_time") else c.end_time
    except ValueError:
        return err("invalid_dates")
    if new_end <= new_start:
        return err("end_before_start")
    if started and _minute(new_start) != _minute(c.start_time):
        # moving the start of a running contest changes which pages count: only after the warning was accepted
        if not as_bool(data.get("confirm_start_change"), False):
            return err("start_locked", 409)
    elif started:
        new_start = c.start_time

    new_slug = re.sub(r'[^a-zA-Z0-9_-]', '', str(data.get("slug") or "").strip()).lower()[:60]
    if str(data.get("slug") or "").strip() and not new_slug:
        return err("invalid_slug")            # nothing usable left (e.g. only Bangla letters): say so
    if started and new_slug and new_slug != c.slug:
        return err("slug_locked")             # shared links must keep pointing at the same address
    if new_slug and new_slug != c.slug:
        clash = (Contest.query.filter(Contest.slug == new_slug, Contest.id != c.id).first()
                 or SlugAlias.query.filter(SlugAlias.old_slug == new_slug, SlugAlias.contest_id != c.id).first())
        if clash:
            return err("slug_taken")
        SlugAlias.query.filter_by(old_slug=new_slug, contest_id=c.id).delete()
        if not SlugAlias.query.filter_by(old_slug=c.slug).first():
            db.session.add(SlugAlias(old_slug=c.slug, contest_id=c.id))
        changes["slug"] = (c.slug, new_slug)
        c.slug = new_slug
        try:
            db.session.flush()
        except IntegrityError:      # taken a moment ago by another request
            db.session.rollback()
            return err("slug_taken")

    if "link" in data and data["link"] is not None:
        link = str(data["link"]).strip()
        if link and not security.safe_http_url(link):
            return err("invalid_link")   # blocks javascript:/data: links (stored XSS)
        if link != (c.link or ""):
            changes["link"] = (c.link, link)
            c.link = link

    for f in CONFIG_FIELDS_TEXT:
        if f in data and data[f] is not None:
            val = clip(data[f], LEN_TITLE if f == "title" else LEN_TEXT if f.startswith("announcement") or f == "description" else LEN_USERS)
            if val != (getattr(c, f) or ""):
                changes[f] = (getattr(c, f), val)
                setattr(c, f, val)
    for f in CONFIG_FIELDS_INT:
        if f in data and data[f] not in (None, ""):
            val = to_int(data[f], 0, 0, 10000)
            if val != getattr(c, f):
                changes[f] = (getattr(c, f), val)
                setattr(c, f, val)
    if "max_bonus_points" in changes:
        # lowering the ceiling also lowers bonuses already given (they may never exceed it)
        ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.bonus_points > (c.max_bonus_points or 0)) \
            .update({"bonus_points": c.max_bonus_points or 0}, synchronize_session=False)
    for f in CONFIG_FIELDS_BOOL:
        if f in data and data[f] is not None:       # null = not sent, as for the other fields
            val = as_bool(data[f])
            cur = getattr(c, f)
            cur = BOOL_DEFAULTS.get(f, False) if cur is None else bool(cur)
            if val != cur:
                changes[f] = (cur, val)
                setattr(c, f, val)

    window_changed = new_start != c.start_time or new_end != c.end_time
    if window_changed:
        changes["window"] = ([iso(c.start_time), iso(c.end_time)], [iso(new_start), iso(new_end)])
        c.start_time, c.end_time = new_start, new_end

    if domain_changed and not c.hub_id and c.approval_status == "approved" \
            and not is_user_wiki_admin(c.wiki_domain, get_current_user()):
        # approval was given for the old wiki; an admin of the new wiki has to approve again
        changes["approval_status"] = (c.approval_status, "pending")
        c.approval_status, c.approved_by = "pending", None

    if domain_changed:                  # the same names are other books there
        for b in c.books:
            b.total_pages = 0
        forget_page_revs(contest_id=c.id)
        c.last_synced_at = None
    if not c.closed_at:
        apply_central_rules(c)   # child contests: central rules always win (not while closed)

    if "proofread_points" in changes or "allow_custom_points" in changes:
        _recalc_points(c)       # (a book's own points stay its own, also when the default happens to equal them)

    for key, (old, new) in changes.items():
        action = {"window": "contest_dates_change", "juries": "reviewers_change", "excluded_users": "user_exclusion",
                  "announcement_en": "announcement_change", "announcement_bn": "announcement_change",
                  "proofread_points": "points_change"}.get(key, "config_change")
        log_action(c.id, action, key, old=old, new=new)

    # A new window or a changed exclusion list must re-check every page: pages excluded before keep
    # their last_rev_id and would otherwise stay dropped after the exclusion is lifted. Who the reviewers and
    # admins are decides what a reopening means (wiki_engine.resolve_claims).
    if window_changed or "excluded_users" in changes:
        forget_page_revs(contest_id=c.id)
        c.last_synced_at = None
    elif {"juries", "admins"} & set(changes):
        forget_reopened_revs(c.id)
        if not c.closed_at:             # (reopening does it for a closed one)
            c.last_synced_at = None
    db.session.commit()

    if "submission_mode" in changes:
        listed = apply_submission_mode(c)
        taken = withdraw_listed_pages(c) if as_bool(data.get("withdraw_listed"), False) else 0
        if taken:
            log_action(c.id, "config_change", c.slug, details={"withdrawn_pages": taken}, username=get_current_user())
        if listed or taken:
            db.session.commit()
    if {"review_assignment", "juries", "review_enabled", "submission_mode", "review_conflicts"} & set(changes):
        assign_pending(c, rebalance=True)

    skipped = add_books_from_multiline(c, raw_books)[1] if raw_books.strip() else []
    return jsonify({"success": True, "changes": list(changes.keys()), "books_skipped": skipped})


def _has_contest_data(cid: int) -> bool:
    """Pages that somebody earned, may still earn, or that carry a decision."""
    return ContestPage.query.filter(
        ContestPage.contest_id == cid,
        or_(ContestPage.review_status.in_(LISTED_STATUSES + ('reverted', 'eligible', HELD)),
            ContestPage.validator.isnot(None))).first() is not None


def _recalc_points(contest: Contest, book: IndexBook = None):
    books = [book] if book else contest.books
    for b in books:
        pts = get_book_points(contest, b)
        (ContestPage.query.filter(ContestPage.book_id == b.id,
                                  ContestPage.review_status.in_(['accepted', 'pending_review']))
         .update({"base_points": pts}, synchronize_session=False))


def _same_minute(a, b) -> bool:
    """Book dates travel as minutes; a stored value with seconds is still 'the same' date."""
    if not a or not b:
        return a == b
    return a.replace(second=0, microsecond=0) == b.replace(second=0, microsecond=0)


def _validate_book_input(data, total_pages=0, contest=None, current=(None, None)):
    excl = clip(data.get("excluded_pages"), 5000)
    _, bad = parse_excluded_pages_strict(excl, total_pages or 0)
    if bad:
        return None, err("invalid_excluded_pages", invalid=bad)
    try:
        bs = parse_dt_in(data.get("start_time")) if data.get("start_time") else None
        be = parse_dt_in(data.get("end_time")) if data.get("end_time") else None
    except ValueError:
        return None, err("invalid_dates")
    if bs and be and be <= bs:
        return None, err("end_before_start")
    if contest is not None:
        # a book's own dates narrow the contest window, they never reach outside it
        # (dates the book already has are not re-judged: the contest window may have moved since)
        for d, cur in ((bs, current[0]), (be, current[1])):
            if d and not _same_minute(d, cur) and not (contest.start_time <= d <= contest.end_time):
                return None, err("book_dates_outside_contest")
    return {"excluded_pages": excl, "start_time": bs, "end_time": be}, None


@app.route("/api/contests/<int:cid>/books", methods=["POST"])
def api_add_contest_book(cid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    if not is_contest_admin(c, get_current_user()):
        return err("unauthorized", 403)
    data = json_body()
    raw_title = clip(data.get("title"), 1000)
    if not raw_title:
        return err("book_title_required")
    base_name = extract_base_book_name(c.wiki_domain, raw_title)
    norm_title = normalize_index_title(c.wiki_domain, raw_title)
    if not base_name or len(norm_title) > LEN_TITLE:
        return err("book_title_required")
    if _name_unsure(c.wiki_domain, base_name):
        return err("wiki_unavailable", 502)
    known = _find_book(cid, base_name)
    if known and known.is_active:
        return err("book_exists", 409)              # its settings are changed in its row, never by adding it again
    kept = known is not None and not clip(data.get("excluded_pages"), 5000).strip()
    if kept:        # added again without a word about them (the field left blank): they stay excluded
        data["excluded_pages"] = known.excluded_pages or ""
    total = (known.total_pages if known else 0) or fetch_index_page_count(c.wiki_domain, base_name)
    # (exclusions kept from before are not judged again: the page count may have become known since)
    vals, e = _validate_book_input(data, 0 if kept else total, c)
    if e:
        return e
    pts = to_int(data.get("points"), None, 0, 10000)
    pts = pts if pts is not None and pts != c.proofread_points else None

    try:
        b_obj, existing_book = _book_row(c, base_name, norm_title, total)
    except ContestClosed:
        return err("contest_closed", 409)
    if b_obj is None:
        return err("book_exists", 409)              # a second click: the first request added it a moment ago
    b_obj.custom_points = pts
    b_obj.excluded_pages = vals["excluded_pages"]
    b_obj.start_time, b_obj.end_time = vals["start_time"], vals["end_time"]
    db.session.flush()
    if existing_book:
        forget_page_revs(book_id=b_obj.id)      # its exclusions and dates may differ from before the removal
        _recalc_points(c, b_obj)       # pages kept from an earlier removal follow the points chosen now
    log_action(cid, "book_add", norm_title, new={"points": get_book_points(c, b_obj), "excluded": vals["excluded_pages"],
                                                 "start": iso(vals["start_time"]), "end": iso(vals["end_time"])})
    db.session.commit()
    sync_book_if_free(c, b_obj, full=True)
    return jsonify({"success": True, "book_id": b_obj.id, "total_pages": b_obj.total_pages})


@app.route("/api/contests/<int:cid>/books/<int:bid>/update", methods=["POST"])
def api_update_contest_book(cid, bid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    if not is_contest_admin(c, get_current_user()):
        return err("unauthorized", 403)
    book = IndexBook.query.filter_by(id=bid, contest_id=cid).first_or_404()
    data = json_body()
    payload = {"excluded_pages": data.get("excluded_pages", book.excluded_pages or ""),
               "start_time": data.get("start_time", book.start_time.strftime(DT_FMT_IN) if book.start_time else ""),
               "end_time": data.get("end_time", book.end_time.strftime(DT_FMT_IN) if book.end_time else "")}
    # (exclusions that did not change are not judged again: the page count may have become known since)
    unchanged = clip(payload["excluded_pages"], 5000) == (book.excluded_pages or "")
    vals, e = _validate_book_input(payload, 0 if unchanged else book.total_pages, c, current=(book.start_time, book.end_time))
    if e:
        return e
    old = {"points": get_book_points(c, book), "excluded": book.excluded_pages or "",
           "start": iso(book.start_time), "end": iso(book.end_time)}
    if "points" in data and data["points"] not in (None, ""):
        p = to_int(data["points"], 0, 0, 10000)
        book.custom_points = None if p == c.proofread_points else p
    window_changed = not (_same_minute(vals["start_time"], book.start_time) and _same_minute(vals["end_time"], book.end_time))
    book.excluded_pages = vals["excluded_pages"]
    if window_changed:
        book.start_time, book.end_time = vals["start_time"], vals["end_time"]
    _recalc_points(c, book)
    new = {"points": get_book_points(c, book), "excluded": book.excluded_pages,
           "start": iso(book.start_time), "end": iso(book.end_time)}
    if old != new:
        log_action(cid, "points_change" if old["points"] != new["points"] else "book_edit", book.title, old=old, new=new)
    recheck = window_changed or old["excluded"] != new["excluded"]
    if recheck:
        # stored in the database (not only full=True below), so a sync cut short by the time limit
        # still re-checks the remaining pages next time instead of skipping them as unchanged
        forget_page_revs(book_id=book.id)
    db.session.commit()
    sync_book_if_free(c, book, full=recheck)
    return jsonify({"success": True})


@app.route("/api/contests/<int:cid>/books/<int:bid>/remove", methods=["POST"])
def api_remove_contest_book(cid, bid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    if not is_contest_admin(c, get_current_user()):
        return err("unauthorized", 403)
    book = IndexBook.query.filter_by(id=bid, contest_id=cid).first_or_404()
    mode = json_body().get("mode", "keep_points")
    if mode not in ("keep_points", "delete_all"):
        return err("invalid_value", 400)     # only the two choices the dialog offers; a typo must never wipe a book
    if mode == "keep_points" and not book.is_active:
        return jsonify({"success": True, "unchanged": True})
    if mode == "keep_points":
        book.is_active = False
        # keep everything that was ever listed (incl. reverted); unsubmitted pages go with the book
        ContestPage.query.filter(ContestPage.book_id == book.id, ContestPage.validator.is_(None),     # validators keep their points too
                                 ContestPage.review_status.in_(['unproofread', 'eligible'])).delete(synchronize_session=False)
        ContestPage.query.filter(ContestPage.book_id == book.id, ContestPage.review_status == 'eligible').update(
            {"review_status": "unproofread", "proofreader": None, "base_points": 0}, synchronize_session=False)
    else:
        db.session.delete(book)
    log_action(cid, "book_remove", book.title, details={"mode": mode})
    db.session.commit()
    return jsonify({"success": True})


# Pages handed out by "Proofread any page" keep at least this many pages away from anything
# already submitted, proofread on the wiki, or reserved by someone else (when the book allows).
PAGE_GAP_STEPS = (10, 8, 5, 3, 1)


def _pick_spaced_page(book, wiki_domain, now, rng):
    """(page number, titles of the existing pages): a random unproofread page of `book`, as far from other
    people's work as the book allows; (None, ...) when there is none. Raises WikiUnavailable."""
    live_levels = fetch_all_existing_page_levels(wiki_domain, book.base_name)
    titles = getattr(live_levels, "titles", {})
    excluded_set = parse_excluded_pages_spec(book.excluded_pages)
    # length not known: only pages that exist for certain
    max_p = min(book.total_pages, 100000) if book.total_pages > 0 else max(live_levels, default=0)

    locked = (db.session.query(ContestPage.page_number, ContestPage.reserved_by_user)
              .filter(ContestPage.book_id == book.id, ContestPage.user_lock_expires > now).all())
    taken = {n for (n,) in db.session.query(ContestPage.page_number)
             .filter(ContestPage.book_id == book.id, ContestPage.review_status != 'unproofread').all()}  # incl. eligible/reverted
    taken |= {n for n, _ in locked}   # others' reservations, and your own earlier ones: each press gives a new page
    taken |= {n for n, lvl in live_levels.items() if lvl >= 3}

    available = [n for n in range(1, max_p + 1)         # (0 = "Without text": a blank page or a cover, nothing to proofread)
                 if live_levels.get(n, 1) in (1, 2) and n not in excluded_set and n not in taken]
    if not available:
        return None, titles
    if not taken:
        return rng.choice(available), titles
    marks = sorted(taken)

    def distance(n):
        i = bisect.bisect_left(marks, n)
        d = marks[i] - n if i < len(marks) else max_p
        if i:
            d = min(d, n - marks[i - 1])
        return d

    dist = {n: distance(n) for n in available}
    for gap in PAGE_GAP_STEPS:
        pool = [n for n in available if dist[n] > gap]
        if pool:
            return rng.choice(pool), titles
    return rng.choice(available), titles


def _reserve(contest_id: int, book_id: int, number: int, title: str, user: str, now) -> bool:
    """Reserves the page for 20 minutes unless somebody else has it (one conditional UPDATE or one INSERT)."""
    until = now + timedelta(minutes=20)
    for _ in range(2):
        if ContestPage.query.filter_by(book_id=book_id, page_number=number).first():
            got = (ContestPage.query.filter(
                ContestPage.book_id == book_id, ContestPage.page_number == number, ContestPage.review_status == 'unproofread',
                or_(ContestPage.user_lock_expires.is_(None), ContestPage.user_lock_expires <= now,
                    ContestPage.reserved_by_user == user))
                .update({"reserved_by_user": user, "user_lock_expires": until}, synchronize_session=False))
            db.session.commit()
            return bool(got)
        db.session.add(ContestPage(contest_id=contest_id, book_id=book_id, page_number=number, page_title=title, wiki_level=1,
                                   review_status='unproofread', reserved_by_user=user, user_lock_expires=until))
        try:
            db.session.commit()
            return True
        except IntegrityError:          # recorded a moment ago by a sync or another participant
            db.session.rollback()
    return False


@app.route("/api/contests/<int:cid>/reserve-page", methods=["POST"])
def api_reserve_contest_page(cid):
    c = live_contest(cid)
    if c.approval_status != 'approved':
        return err("contest_awaiting_approval")
    if c.closed_at:
        return err("contest_closed", 409)
    status = contest_status(c)
    if status != "running":         # a page proofread now would not count
        return err("contest_ended" if status == "ended" else "contest_not_started")
    current_user = get_current_user()
    if not current_user:
        # reservations block a page for everyone else, so they need an account
        return err("auth_required", 401)
    limited = rate_limit("reserve", 30, 600, current_user)
    if limited:
        return limited
    book_id = to_int(json_body().get("book_id"), None, 0, MAX_ID)
    books_q = IndexBook.query.filter_by(contest_id=cid, is_active=True)
    if book_id:
        books_q = books_q.filter_by(id=book_id)
    now = utcnow()
    # only books whose own dates include this moment: a page proofread in another one would not count
    active_books = [b for b in books_q.all() if b.window(c)[0] <= now <= last_moment(b.window(c)[1])]
    if not active_books:
        return err("no_active_book", 404)

    # Any book: try the books in random order, so every press can land in a different one.
    rng = random.SystemRandom()
    order = active_books[:]
    rng.shuffle(order)
    page_title, unread, until = None, False, time.monotonic() + 25
    for candidate in order:
        if time.monotonic() > until:
            unread = True
            break
        for _ in range(3):              # somebody may take the page between choosing and saving it
            try:
                number, titles = _pick_spaced_page(candidate, c.wiki_domain, now, rng)
            except wiki_engine.WikiUnavailable:
                unread = True
                break
            if not number:
                break
            title = titles.get(number) or page_title_for(c.wiki_domain, candidate.base_name, number, titles)
            if _reserve(cid, candidate.id, number, title, current_user, now):
                page_title = title
                break
        if page_title:
            break
    if not page_title:
        # "nothing left" is said only when every book could be read
        return err("wiki_unavailable", 502) if unread else err("no_unproofread_pages", 404)
    edit_url = f"https://{c.wiki_domain}/w/index.php?" + urlencode({"title": page_title, "action": "edit"})
    return jsonify({"success": True, "page_title": page_title, "edit_url": edit_url})


def _eligible_query(c: Contest, username: str):
    """Pages of `username` that meet the counting rules but were not submitted yet."""
    return ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status == 'eligible',
                                    ContestPage.proofreader == canonical_username(username))


def _list_eligible(c: Contest, pages) -> int:
    n = 0
    for p in pages:
        if p.review_status == 'eligible':
            _list_page(p, get_book_points(c, p.book))
            n += 1
    return n


def apply_submission_mode(c: Contest):
    """After the mode changes, pages already waiting as 'eligible' follow the new rule."""
    mode = submission_mode(c)
    if mode == "manual":
        return 0
    q = ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status == 'eligible')
    if mode == "enroll":
        names = list(enrolled_names(c))
        if not names:
            return 0
        q = q.filter(func.lower(ContestPage.proofreader).in_(names))
    return _list_eligible(c, q.all())


def withdraw_listed_pages(c: Contest) -> int:
    """When admins choose so while leaving automatic submission: pages still waiting for review go back to
    waiting for their proofreader (to submit them, or to enrol). Reviewed pages keep their decision."""
    mode = submission_mode(c)
    if mode == "auto":
        return 0
    q = ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status == 'pending_review')
    if mode == "enroll":
        names = list(enrolled_names(c))
        if names:
            q = q.filter(func.lower(ContestPage.proofreader).notin_(names))
    pages = q.all()
    for p in pages:
        p.review_status = 'eligible'
        p.base_points = p.bonus_points = 0
        p.assigned_to = p.locked_by_jury = p.jury_lock_expires = None
    return len(pages)


@app.route("/api/contests/<int:cid>/enroll", methods=["POST"])
def api_enroll(cid):
    """Semi-automatic submission: from now on this participant's eligible pages are listed automatically
    (including pages they already proofread in this contest)."""
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    user = get_current_user()
    if not user:
        return err("auth_required", 401)
    if submission_mode(c) != "enroll":
        return err("enrollment_closed")
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    if utcnow() > last_moment(c.end_time):
        return err("contest_ended")
    if is_enrolled(c, user):
        return jsonify({"success": True, "already": True, "listed": 0})
    db.session.add(Enrollment(contest_id=c.id, username=user))
    try:
        db.session.flush()
    except IntegrityError:          # a second click/tab enrolled at the same moment
        db.session.rollback()
        return jsonify({"success": True, "already": True, "listed": 0})
    listed = _list_eligible(c, _eligible_query(c, user).all())
    log_action(c.id, "enroll", user, details={"listed_now": listed}, username=user)
    db.session.commit()
    try:
        assign_pending(c)
    except Exception:
        db.session.rollback()
    return jsonify({"success": True, "listed": listed})


@app.route("/api/contests/<int:cid>/my-eligible", methods=["GET"])
def api_my_eligible(cid):
    """Manual submission: the logged-in user's pages that qualify but are not submitted yet."""
    c = live_contest(cid)
    user = get_current_user()
    if not user:
        return err("auth_required", 401)
    titles = {b.id: b.title for b in c.books}
    rows = _eligible_query(c, user).order_by(ContestPage.book_id, ContestPage.page_number).limit(5000).all()
    return jsonify({"success": True, "mode": submission_mode(c), "pages": [{
        "id": p.id, "page_title": p.page_title, "book_title": titles.get(p.book_id, ""), "page_number": p.page_number,
        "wiki_level": p.wiki_level, "proofread_iso": iso(p.proofread_time),
        "points": get_book_points(c, p.book)} for p in rows]})


@app.route("/api/contests/<int:cid>/submit", methods=["POST"])
def api_submit_pages(cid):
    """Manual submission of selected eligible pages (only the proofreader can submit their pages)."""
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    user = get_current_user()
    if not user:
        return err("auth_required", 401)
    if submission_mode(c) != "manual":
        return err("manual_submission_off")
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    if utcnow() > last_moment(c.end_time) + SUBMIT_GRACE:
        return err("contest_ended")
    raw_ids = json_body().get("page_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return err("nothing_selected")
    ids = {to_int(x, 0, 0, MAX_ID) for x in raw_ids[:5000]}
    pages = _eligible_query(c, user).filter(ContestPage.id.in_(ids)).all()   # foreign/listed ids are ignored
    submitted = _list_eligible(c, pages)
    if submitted:
        log_action(c.id, "manual_submit", user, details={"pages": submitted, "titles": [p.page_title for p in pages][:50]},
                   username=user)
    db.session.commit()
    if submitted:
        try:
            assign_pending(c)
        except Exception:
            db.session.rollback()
    return jsonify({"success": True, "submitted": submitted, "skipped": len(ids) - submitted})


def _user_pages_query(c: Contest, username: str):
    """A participant's own contest work: pages they proofread, plus pages they validated only when
    validation earns points (never a jury's in-tool work when juries get no validation points)."""
    cond = and_(ContestPage.proofreader == username, ContestPage.review_status.in_(LISTED_STATUSES + ('reverted',)))
    # (an excluded user's and a bot's validations earn nothing on the leaderboard: none listed here either)
    out = canonical_username(username).lower() in excluded_user_keys(c) | identify_bot_users(c.wiki_domain, [username])
    if not out and validation_visible(c, username) and (submission_mode(c) != "enroll" or is_enrolled(c, username)):
        # includes validation-only rows ('unproofread' + validator: proofread before the contest)
        vcond = and_(ContestPage.validator == username, ContestPage.wiki_level == 4)
        if not c.jury_gets_points:
            vcond = and_(vcond, ~_in_tool_validation())
        cond = or_(cond, vcond)
    return ContestPage.query.filter(ContestPage.contest_id == c.id, cond)


@app.route("/api/contests/<int:cid>/user/<path:username>/pages", methods=["GET"])
def api_contest_user_pages(cid, username):
    c = visible_contest(cid)
    username = renamed_name(c.wiki_domain, username)   # a link with the old name opens the new one
    page_no = min(10**6, max(1, request.args.get("page", default=1, type=int)))
    per = min(500, max(10, request.args.get("per", default=100, type=int)))
    status = request.args.get("status") or "all"
    base = _user_pages_query(c, username)
    q = base
    if status == "validated":
        q = q.filter(ContestPage.validator == username, ContestPage.wiki_level == 4)
    elif status != "all":
        q = q.filter(ContestPage.proofreader == username)
        if status == "accepted" and not c.is_review_enabled:
            q = q.filter(ContestPage.review_status.in_(["accepted", "pending_review"]))
        else:
            q = q.filter(ContestPage.review_status.in_(NEEDS_FIX_STATUSES) if status == "needs_fix"
                         else ContestPage.review_status == status)
    # pages waiting for the contestant's own correction come first, so they are never buried on a later page
    q = q.order_by(case((ContestPage.review_status.in_(NEEDS_FIX_STATUSES), 0), else_=1), ContestPage.book_id.asc(), ContestPage.page_number.asc())
    total = q.count()
    pages = q.offset((page_no - 1) * per).limit(per).all()
    titles = {b.id: b.title for b in c.books}
    show_val = validation_visible(c, username)

    board = compute_contest_leaderboard(c)
    rank, me = None, None
    for r in board:
        if same_user(r["username"], username):
            rank, me = r["rank"], r
            break
    summary = {"rank": rank, "participants": len(board),
               "proofread": me["submitted"] if me else 0, "accepted": me["accepted"] if me else 0,
               "pending": me["pending"] if me else 0, "needs_fix": me["needs_fix"] if me else 0,
               "bonus": me["bonus"] if me else 0,
               "points": me["points"] if me else 0}
    if show_val:
        summary["validated"] = me["validated"] if me else 0
    by_book = {}
    for bid, n in (base.with_entities(ContestPage.book_id, func.count(ContestPage.id))
                   .filter(ContestPage.proofreader == username, ContestPage.review_status.in_(LISTED_STATUSES)).group_by(ContestPage.book_id).all()):
        by_book[titles.get(bid, "")] = n

    def row(p):
        is_proof = same_user(p.proofreader, username)
        acc = p.counts_as_accepted(c)
        return {
            "id": p.id, "book_id": p.book_id, "book_title": titles.get(p.book_id, ""),
            "page_number": p.page_number, "page_title": p.page_title, "wiki_level": p.wiki_level,
            "proofreader": p.proofreader, "role": "proofreader" if is_proof else "validator",
            "credit_note": (p.credit_note or "") if is_proof else "", "prev_proofreader": p.prev_proofreader,
            "reopened_by": p.reopened_by,
            "proofread_rev_id": p.proofread_rev_id, "proofread_iso": iso(p.proofread_time),
            "review_status": ("accepted" if acc else p.review_status) if is_proof else "validated",
            "total_points": ((p.base_points + p.bonus_points) if acc else 0) if is_proof else c.validate_points,
            # (a page back in the queue shows no verdict: the earlier note is not about what waits now)
            "reviewed_by": p.reviewed_by if c.is_review_enabled and p.review_status != 'pending_review' else None,
            "jury_note": p.jury_note if c.is_review_enabled and p.review_status != 'pending_review' else None,
            "revert_reason": (p.revert_reason or "ineligible") if p.review_status == 'reverted' and is_proof else None,
        }

    return jsonify({"username": username, "wiki_domain": c.wiki_domain, "total": total, "page": page_no, "per": per,
                    "summary": summary, "by_book": by_book, "show_validation": show_val,
                    "review_enabled": c.is_review_enabled, "pages": [row(p) for p in pages]})


# =====================================================================
#  Messages to proofreaders (talk page): pages that need a fix
# =====================================================================

_BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

NOTICE_TEXT = {
    "bn": {"subject": "আপনার মুদ্রণ সংশোধন সম্পর্কে ({title})",
           "needs_fix": "আপনার মুদ্রণ সংশোধন করা নিচের পাতাগুলোর সংশোধন প্রয়োজন।"},
    "en": {"subject": "About your proofreading ({title})",
           "needs_fix": "The following pages you proofread need to be fixed."},
}


def _short_page_label(page_title: str, lang: str) -> str:
    label = page_title.split(":", 1)[1] if ":" in page_title else page_title
    return label.translate(_BN_DIGITS) if lang == "bn" else label


def pending_notice_pages(c: Contest, username: str) -> dict:
    """Pages of this proofreader that still wait for a message: needs a fix, and not
    mentioned in a message since their latest review."""
    rows = (ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.proofreader == username,
                                     ContestPage.review_status.in_(NEEDS_FIX_STATUSES),
                                     or_(ContestPage.notified_at.is_(None),
                                         ContestPage.notified_at < ContestPage.reviewed_at))
            .order_by(ContestPage.book_id.asc(), ContestPage.page_number.asc()).all())
    return {"needs_fix": rows}


def build_notice(c: Contest, groups: dict) -> dict:
    """The draft message. With very many pages it names as many as fit in one message ("page_ids"); the others
    stay waiting for the next one."""
    lang = "bn" if c.lang_code == "bn" else "en"
    tx = NOTICE_TEXT[lang]
    blocks, ids, size = [], [], 0
    for status in ("needs_fix",):
        lines = [tx[status]]
        for p in groups[status]:
            reason = " ".join((p.jury_note or "").split())
            line = f"# [[{p.page_title}|{_short_page_label(p.page_title, lang)}]]"
            line = f"{line}; {reason}" if reason else line
            if size + len(line) > LEN_TEXT - 2000:       # room for the reviewer's own words
                break
            size += len(line) + 1
            lines.append(line)
            ids.append(p.id)
        if len(lines) > 1:
            blocks.append("\n".join(lines))
    return {"subject": tx["subject"].format(title=c.title), "text": "\n\n".join(blocks), "page_ids": ids}


def _notice_access(c: Contest):
    user = get_current_user()
    if not user:
        return None, err("login_required", 401)
    if not (is_reviewer(c, user) or is_contest_admin(c, user)):
        return None, err("unauthorized", 403)
    if c.approval_status != "approved":
        return None, err("contest_awaiting_approval")       # nothing is posted on a wiki for a contest that is not approved
    return user, None


@app.route("/api/contests/<int:cid>/user/<path:username>/notice", methods=["GET"])
def api_user_notice_draft(cid, username):
    c = live_contest(cid)
    user, e = _notice_access(c)
    if e:
        return e
    username = renamed_name(c.wiki_domain, username)
    groups = pending_notice_pages(c, username)
    draft = build_notice(c, groups)
    return jsonify({"username": username, "count": len(draft["page_ids"]),
                    "waiting": len(groups["needs_fix"]) - len(draft["page_ids"]),
                    "talk_title": "User talk:" + username, **draft})


@app.route("/api/contests/<int:cid>/user/<path:username>/notice", methods=["POST"])
def api_user_notice_send(cid, username):
    c = live_contest(cid)
    user, e = _notice_access(c)
    if e:
        return e
    limited = rate_limit("notice", 30, 3600, user)
    if limited:
        return limited
    username = renamed_name(c.wiki_domain, username)
    data = json_body()
    subject = " ".join(clip(data.get("subject"), 200).split())
    text = _text_value(data.get("text")).strip()
    if not subject or not text:
        return err("notice_empty")
    if len(text) > LEN_TEXT:
        return err("notice_too_long")       # never cut: the pages at its end would count as told
    groups = pending_notice_pages(c, username)
    raw_ids = data.get("page_ids") or []
    if not isinstance(raw_ids, list):
        return err("invalid_value")
    wanted = {to_int(i, 0, 0, MAX_ID) for i in raw_ids}
    pages = [p for g in groups.values() for p in g if p.id in wanted]
    if not pages:
        return err("notice_no_pages")
    if "~~~~" not in text:
        text += "\n\n~~~~"
    # Marked first, with one conditional UPDATE: two quick clicks (or two reviewers) never post it twice.
    now, before = utcnow(), {p.id: p.notified_at for p in pages}
    creds = get_oauth_creds()
    claimed = (ContestPage.query.filter(ContestPage.id.in_(list(before)),
                                        or_(ContestPage.notified_at.is_(None), ContestPage.notified_at < ContestPage.reviewed_at))
               .update({"notified_at": now}, synchronize_session=False))
    if claimed != len(pages):
        db.session.rollback()
        return err("notice_no_pages")
    db.session.commit()
    res = post_talk_message(c.wiki_domain, username, subject, text, creds)
    if not res.get("saved_on_wiki"):
        for pid, was in before.items():
            ContestPage.query.filter(ContestPage.id == pid).update({"notified_at": was}, synchronize_session=False)
        db.session.commit()
        return err("notice_failed", 502, detail=res.get("error") or "")
    log_action(c.id, "user_notified", username, details={"pages": [p.page_title for p in pages], "revid": res.get("revid")})
    db.session.commit()
    return jsonify({"success": True, "sent": len(pages)})


# =====================================================================
#  Review
# =====================================================================

def _unassigned_count(c: Contest) -> int:
    """Equal share: waiting pages that no reviewer may take (their own, or a conflict of interest)."""
    if c.review_assignment != 'equal' or not c.is_review_enabled:
        return 0
    return ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status == 'pending_review',
                                    ContestPage.assigned_to.is_(None)).count()


def not_reviewable_by(c: Contest, reviewer: str) -> list:
    """Proofreaders (lower case) whose pages never reach this reviewer: themself and their conflicts of interest."""
    return sorted(conflict_keys(c, reviewer) | {(reviewer or "").strip().lower()})


def assign_pending(contest: Contest, rebalance: bool = False) -> dict:
    """
    Equal-distribution mode: every reviewer ends up with about the same number of pages
    (already reviewed + assigned). Pages are handed out in book/page order, keeping runs of
    consecutive pages of the same book with the same reviewer where possible.
    rebalance=True first releases all pending assignments (used when the mode or reviewer list changes).
    """
    if contest.review_assignment != 'equal' or not contest.is_review_enabled:
        return {"assigned": 0}
    juries = split_users(contest.juries)
    if not juries:
        return {"assigned": 0}
    key = lambda n: canonical_username(n).lower()          # "some_reviewer" in the form is "Some reviewer" on the wiki
    jl = {key(j): canonical_username(j) for j in juries}
    pending_q = ContestPage.query.filter(ContestPage.contest_id == contest.id,
                                         ContestPage.review_status == 'pending_review')
    # whose pages each reviewer never gets: their own, and those of the people they have a conflict of interest with
    barred = {k: conflict_keys(contest, k) | {k} for k in jl}
    if rebalance:
        pending_q.update({"assigned_to": None}, synchronize_session=False)
    else:
        for k, users in barred.items():         # given out before the rule was made
            pending_q.filter(func.lower(ContestPage.assigned_to) == k, func.lower(ContestPage.proofreader).in_(sorted(users))) \
                .update({"assigned_to": None}, synchronize_session=False)
    db.session.flush()

    load = {k: 0 for k in jl}
    for name, n in (db.session.query(ContestPage.reviewed_by, func.count(ContestPage.id))
                    .filter(ContestPage.contest_id == contest.id,
                            ContestPage.review_status.in_(['accepted', 'needs_fix', 'rejected']),
                            ContestPage.reviewed_by.isnot(None))
                    .group_by(ContestPage.reviewed_by).all()):
        if name and key(name) in load:
            load[key(name)] += n
    for name, n in (db.session.query(ContestPage.assigned_to, func.count(ContestPage.id))
                    .filter(ContestPage.contest_id == contest.id, ContestPage.review_status == 'pending_review',
                            ContestPage.assigned_to.isnot(None))
                    .group_by(ContestPage.assigned_to).all()):
        if name and key(name) in load:
            load[key(name)] += n

    unassigned = (ContestPage.query.filter(ContestPage.contest_id == contest.id,
                                           ContestPage.review_status == 'pending_review',
                                           or_(ContestPage.assigned_to.is_(None),
                                               ~func.lower(ContestPage.assigned_to).in_(list(load.keys()))))
                  .order_by(ContestPage.book_id, ContestPage.page_number).all())
    if not unassigned:
        db.session.commit()
        return {"assigned": 0}
    allowed = {u: [j for j in load if u not in barred[j]] for u in {key(p.proofreader or "") for p in unassigned}}
    # the pages that the fewest reviewers can take first: later those would have no room left to balance it
    unassigned.sort(key=lambda p: len(allowed[key(p.proofreader or "")]))
    total = sum(load.values()) + len(unassigned)
    target = -(-total // len(load))   # ceil
    last_owner = {}
    assigned = 0
    for p in unassigned:
        candidates = allowed[key(p.proofreader or "")]
        prev = last_owner.get(p.book_id)
        if prev in candidates and load[prev] < target:
            pick = prev
        else:
            if not candidates:
                # every reviewer is its proofreader or has a conflict of interest: it would count as waiting
                # with somebody who can never do it. It stays free for an admin, and goes to the next
                # reviewer who may take it.
                p.assigned_to = None
                continue
            pick = min(candidates, key=lambda j: (load[j], j))
        p.assigned_to = jl[pick]
        load[pick] += 1
        last_owner[p.book_id] = pick
        assigned += 1
    db.session.commit()
    return {"assigned": assigned, "target": target}


def review_scope(c: Contest, reviewer: str, requested: str = None) -> str:
    if c.review_assignment != 'equal':
        return 'all'
    if requested == 'all' and is_contest_admin(c, reviewer):
        return 'all'
    if requested is None and is_contest_admin(c, reviewer) and not user_in_list(reviewer, c.juries):
        return 'all'
    return 'mine'


def my_review_stats(c: Contest, reviewer: str) -> dict:
    done = ContestPage.query.filter(ContestPage.contest_id == c.id,
                                    func.lower(ContestPage.reviewed_by) == (reviewer or "").strip().lower(),
                                    ContestPage.review_status.in_(['accepted', 'needs_fix', 'rejected'])).count()
    assigned = 0
    me = (reviewer or "").strip().lower()
    if c.review_assignment == 'equal':
        assigned = ContestPage.query.filter(ContestPage.contest_id == c.id,
                                            func.lower(ContestPage.assigned_to) == me,
                                            ContestPage.review_status == 'pending_review').count()
    # what the review panel opens with: pages waiting in this reviewer's own view, never what they may not review
    waiting = ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.review_status == 'pending_review',
                                       ContestPage.proofreader.isnot(None),
                                       ~func.lower(ContestPage.proofreader).in_(not_reviewable_by(c, reviewer)))
    if review_scope(c, reviewer) == 'mine':
        waiting = waiting.filter(func.lower(ContestPage.assigned_to) == me)
    return {"done": done, "assigned_pending": assigned, "waiting": waiting.count(), "mode": c.review_assignment or 'open'}


def _review_query(c: Contest, reviewer: str, book_id=None, status="pending_review", contributor=None, scope='all'):
    now = utcnow()
    q = ContestPage.query.filter(
        ContestPage.contest_id == c.id,
        ContestPage.review_status.in_(LISTED_STATUSES),
        ContestPage.proofreader.isnot(None),
        ~func.lower(ContestPage.proofreader).in_(not_reviewable_by(c, reviewer)),
        or_(ContestPage.locked_by_jury.is_(None), ContestPage.locked_by_jury == reviewer,
            ContestPage.jury_lock_expires.is_(None), ContestPage.jury_lock_expires < now))
    if book_id:
        q = q.filter(ContestPage.book_id == book_id)
    if contributor:
        q = q.filter(func.lower(ContestPage.proofreader) == contributor.strip().lower())
    if status and status != "all":
        q = q.filter(ContestPage.review_status.in_(NEEDS_FIX_STATUSES) if status == "needs_fix"
                     else ContestPage.review_status == status)
    if scope == 'mine':
        # case-insensitive: the reviewer list may spell a name differently from the login ("sakib" / "Sakib")
        # (a page back in the queue belongs to whoever it is assigned to now, not to its earlier reviewer)
        me = (reviewer or "").strip().lower()
        q = q.filter(or_(func.lower(ContestPage.assigned_to) == me,
                         and_(func.lower(ContestPage.reviewed_by) == me, ContestPage.review_status != 'pending_review')))
    return q


@app.route("/api/contests/<int:cid>/jury/next-page", methods=["GET"])
def api_jury_next_page(cid):
    c = live_contest(cid)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return jsonify({"has_page": False, "error_code": "unauthorized", "error": "Unauthorized"}), 403
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    if not c.is_review_enabled:
        return jsonify({"has_page": False, "error_code": "review_disabled", "queue": []})

    book_id = arg_id("book_id")
    after_page = arg_id("after_page") or 0
    after_book = arg_id("after_book")
    specific_page_id = arg_id("page_id")
    status_filter = request.args.get("status", default="pending_review", type=str)
    contributor = (request.args.get("contributor") or "").strip() or None
    peek = request.args.get("peek") == "1"
    now = utcnow()

    scope = review_scope(c, reviewer, request.args.get("scope"))
    fq = _review_query(c, reviewer, book_id, status_filter, contributor, scope)
    order = (ContestPage.book_id.asc(), ContestPage.page_number.asc())

    if specific_page_id:
        next_page = ContestPage.query.filter(
            ContestPage.id == specific_page_id, ContestPage.contest_id == cid,
            ContestPage.review_status.in_(LISTED_STATUSES),
            ~func.lower(ContestPage.proofreader).in_(not_reviewable_by(c, reviewer))).first()
    else:
        if after_book:
            nq = fq.filter(or_(ContestPage.book_id > after_book,
                               and_(ContestPage.book_id == after_book, ContestPage.page_number > after_page)))
        else:
            nq = fq.filter(ContestPage.page_number > after_page)
        next_page = nq.order_by(*order).first()
        if not next_page and (after_page > 0 or after_book):
            next_page = fq.order_by(*order).first()

    queue_total = fq.count()
    queue_rows = (fq.with_entities(ContestPage.id, ContestPage.book_id, ContestPage.page_number, ContestPage.review_status)
                  .order_by(*order).limit(500).all())
    queue = [{"id": i, "book_id": b, "page_number": n, "review_status": s} for i, b, n, s in queue_rows]

    stats = my_review_stats(c, reviewer)
    if not next_page:
        return jsonify({"has_page": False, "queue": queue, "queue_total": queue_total, "scope": scope, "my_stats": stats})

    locked_by = None
    if not peek and _review_obstacle(c, next_page, reviewer) is None \
            and not take_review_lock(next_page.id, reviewer, now):   # never steals another reviewer's live lock
        locked_by = db.session.query(ContestPage.locked_by_jury).filter(ContestPage.id == next_page.id).scalar()

    wiki_data = fetch_page_content_and_image(c.wiki_domain, next_page.book.base_name,
                                             next_page.page_number, next_page.page_title)
    return jsonify({
        "has_page": True, "queue": queue, "queue_total": queue_total, "scope": scope, "my_stats": stats,
        "locked_by": locked_by,
        "page": {
            "id": next_page.id, "book_id": next_page.book_id, "book_title": next_page.book.title,
            "page_number": next_page.page_number, "page_title": next_page.page_title,
            "wiki_level": next_page.wiki_level, "proofreader": next_page.proofreader,
            "credit_note": next_page.credit_note or "", "prev_proofreader": next_page.prev_proofreader,
            "reopened_by": next_page.reopened_by,
            "review_status": next_page.review_status, "reviewed_by": next_page.reviewed_by,
            "bonus_points": next_page.bonus_points, "jury_note": next_page.jury_note or "",
            "header": wiki_data["header"], "body": wiki_data["body"], "footer": wiki_data["footer"],
            "first_body": wiki_data["first_body"], "first_rev_id": wiki_data["first_rev_id"],
            "diff_tokens": wiki_data["diff_tokens"], "rendered_html": wiki_data["rendered_html"],
            "image_url": wiki_data["image_url"], "unread": bool(wiki_data.get("unread")),
            "rev_id": wiki_data["rev_id"] or next_page.proofread_rev_id
        }
    })


@app.route("/api/contests/<int:cid>/jury/reviewed", methods=["GET"])
def api_jury_reviewed(cid):
    """The pages this reviewer has decided, newest first, to look at and decide again."""
    c = live_contest(cid)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return err("unauthorized", 403)
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    if not c.is_review_enabled:
        return err("review_disabled")
    me = (reviewer or "").strip().lower()
    groups = {"accepted": ["accepted"], "rejected": list(NEEDS_FIX_STATUSES)}
    q = ContestPage.query.filter(ContestPage.contest_id == c.id, func.lower(ContestPage.reviewed_by) == me,
                                 ContestPage.review_status.in_(["accepted", *NEEDS_FIX_STATUSES]))
    book_id = arg_id("book_id")
    if book_id:
        q = q.filter(ContestPage.book_id == book_id)
    contributor = (request.args.get("contributor") or "").strip()
    if contributor:
        q = q.filter(func.lower(ContestPage.proofreader) == contributor.lower())
    counts = {k: q.filter(ContestPage.review_status.in_(v)).count() for k, v in groups.items()}
    status = request.args.get("status")
    if status in groups:
        q = q.filter(ContestPage.review_status.in_(groups[status]))
    total = q.count()
    per = 50
    page_no = to_int(request.args.get("page"), 1, 1, MAX_ID // per)
    rows = (q.order_by(ContestPage.reviewed_at.desc(), ContestPage.id.desc())
            .offset((page_no - 1) * per).limit(per).all())
    titles = {b.id: b.title for b in c.books}
    return jsonify({
        "success": True, "total": total, "page": page_no, "per": per, "counts": counts,
        "pages": [{
            "id": p.id, "page_title": p.page_title, "book_title": titles.get(p.book_id, ""),
            "page_number": p.page_number, "proofreader": p.proofreader, "review_status": p.review_status,
            "reviewed_iso": iso(p.reviewed_at), "jury_note": p.jury_note or "", "bonus_points": p.bonus_points,
            "can_redo": _review_obstacle(c, p, reviewer) is None,
        } for p in rows]})


@app.route("/api/contests/<int:cid>/jury/lock", methods=["POST"])
def api_jury_lock(cid):
    """Lightweight lock used when the UI shows a prefetched page instantly."""
    c = live_contest(cid)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return err("unauthorized", 403)
    page = ContestPage.query.filter_by(id=to_int(json_body().get("page_id"), 0, 0, MAX_ID), contest_id=cid).first_or_404()
    obstacle = _review_obstacle(c, page, reviewer)
    if obstacle:
        return obstacle
    if not take_review_lock(page.id, reviewer, utcnow()):
        db.session.refresh(page)
        return err("page_locked", 409, locked_by=page.locked_by_jury)
    return jsonify({"success": True, "review_status": page.review_status, "reviewed_by": page.reviewed_by})


def _review_obstacle(c: Contest, page: ContestPage, reviewer: str):
    """Why this reviewer may not decide (or hold) this page: an error answer, or None. Another reviewer's
    lock is checked separately."""
    if c.closed_at:
        return err("contest_closed", 409)
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    if not c.is_review_enabled:
        return err("review_disabled")
    if page.review_status not in LISTED_STATUSES:   # unsubmitted or reverted pages are never reviewed
        return err("page_not_reviewable")
    if same_user(page.proofreader, reviewer):
        return err("own_page_review")
    if has_conflict(c, reviewer, page.proofreader):         # (for an admin too, and whatever the distribution)
        return err("conflict_review", 403)
    if c.review_assignment == 'equal' and page.assigned_to and not same_user(page.assigned_to, reviewer) \
            and not is_contest_admin(c, reviewer) \
            and not (page.review_status != 'pending_review' and same_user(page.reviewed_by, reviewer)):
        return err("not_assigned_to_you", 403)          # (their own earlier decision they may always revisit)
    return None


def take_review_lock(page_id: int, reviewer: str, now) -> bool:
    """Locks a page for this reviewer for 10 minutes with one conditional UPDATE, so two reviewers
    asking at the same moment cannot both get it (a read followed by a write could)."""
    got = (ContestPage.query
           .filter(ContestPage.id == page_id,
                   or_(ContestPage.locked_by_jury.is_(None),
                       func.lower(ContestPage.locked_by_jury) == (reviewer or "").strip().lower(),
                       ContestPage.jury_lock_expires.is_(None),
                       ContestPage.jury_lock_expires < now))
           .update({"locked_by_jury": reviewer, "jury_lock_expires": now + timedelta(minutes=10)},
                   synchronize_session=False))
    db.session.commit()
    return bool(got)


@app.route("/api/contests/<int:cid>/jury/preview", methods=["POST"])
def api_jury_preview(cid):
    c = live_contest(cid)
    if not is_reviewer(c, get_current_user()):
        return err("unauthorized", 403)
    limited = rate_limit("preview", 120, 600)
    if limited:
        return limited
    data = json_body()
    html = render_wikitext_preview(c.wiki_domain, clip(data.get("page_title"), LEN_TITLE),
                                   to_int(data.get("wiki_level"), 3, 0, 4),
                                   get_current_user() or "User", str(data.get("header") or ""),
                                   str(data.get("body") or ""), str(data.get("footer") or ""))
    return jsonify({"rendered_html": html})


def _decided_since(page: ContestPage, seen_status, seen_by, reviewer: str) -> bool:
    """Another reviewer decided the page after this one opened (or listed) it: that decision is never replaced
    unseen. seen_status is what the reviewer's screen showed; a client that does not send it is not held up."""
    if not isinstance(seen_status, str) or same_user(page.reviewed_by, reviewer):
        return False
    if page.review_status != seen_status:
        return page.review_status != "pending_review"
    return page.review_status != "pending_review" and isinstance(seen_by, str) and not same_user(page.reviewed_by, seen_by)


def _wiki_edit_due(c: Contest, page: ContestPage, decision: str) -> bool:
    """The page already has this decision, but the wiki edit that belongs to it failed: deciding the same again
    tries the edit once more."""
    return page.wiki_level == 3 and ((decision == "accepted" and c.jury_mode == "in_app_validate")
                                     or (decision == "rejected" and c.reject_action == "instant_revert"))


def _apply_review(c: Contest, page: ContestPage, reviewer: str, decision: str, bonus: int, note: str,
                  oauth_creds: dict, header="", body="", footer="", touch_wiki=True, base_revid=None):
    """Single place that applies a review decision. The wiki is edited first, with nothing pending in the database
    (a slow wiki must not keep rows locked); then the page is read again and the decision stored. Caller commits.
    Returns the result of the wiki edit, or None when the page left the review meanwhile (nothing is stored)."""
    wiki_result = {"saved_on_wiki": False}
    accept_edit = decision == "accepted" and c.jury_mode == "in_app_validate"
    reject_edit = decision == "rejected" and c.reject_action == "instant_revert"
    if touch_wiki and (accept_edit or reject_edit):
        edit = dict(wiki_domain=c.wiki_domain, page_title=page.page_title, username=reviewer, header=header, body=body,
                    footer=footer, oauth_creds=oauth_creds, base_revid=base_revid)
        if accept_edit:
            edit.update(level=4, summary=f"{ACCEPT_SUMMARY}{c.title})", fetch_existing_if_empty=not body)
        else:
            # only the status changes: what the reviewer typed in the panel is not saved (they were told so)
            edit.update(level=1, summary=f"Reverted to unproofread via ProofSource ({c.title})", fetch_existing_if_empty=True,
                        header="", body="", footer="")
        pid, title = page.id, page.page_title
        db.session.commit()
        wiki_result = edit_wikisource_live(**edit)
        db.session.commit()
        db.session.refresh(c)
        page = db.session.get(ContestPage, pid, populate_existing=True)
        if page is None or page.review_status not in LISTED_STATUSES or c.closed_at:       # (results are final once closed)
            if wiki_result.get("saved_on_wiki"):        # the edit is on the wiki all the same: the log tells it
                log_action(c.id, "review_decision", title, new=decision, details={"wiki_saved": True, "stored": False},
                           username=reviewer)
                db.session.commit()
            return None
        if wiki_result.get("not_proofread"):
            # Set back on the wiki since the last sync. An accepted page must not count until the next one; any other
            # is left to it (another reviewer may be rejecting the page at this very moment: that decision stands).
            if page.review_status == 'accepted':
                _drop_page(c, page, "not_proofread", wiki_result["current_level"])
                db.session.commit()
            return None
    saved = bool(wiki_result.get("saved_on_wiki"))
    # False: the page was validated on the wiki already and only its text was corrected here
    raised = saved and wiki_result.get("raised", True)
    known = raised or same_user(page.validator, wiki_result.get("user"))
    if saved:
        page.wiki_level = wiki_result.get("level", 4 if accept_edit else 1)
        if not known or accept_edit:
            pass            # the next sync reads the page once: whose validation counts depends on its whole history
        elif "replaced" not in wiki_result or not page.last_rev_id or wiki_result["replaced"] == page.last_rev_id:
            page.last_rev_id = wiki_result.get("revid") or page.last_rev_id
        # else: somebody edited the page since the last sync (perhaps proofread it anew). The old revision
        # stays noted, so the next sync reads the page and sees that.
    elif reject_edit and "current_level" in wiki_result:
        page.wiki_level = wiki_result["current_level"]          # it was set back on the wiki already
    old_status = page.review_status
    page.review_status = decision
    _settle_validation(page)
    if saved and reject_edit:
        _set_validator(page, None)      # set back on the wiki: no validation is left on it (a full read finds the same)
    page.reviewed_by = reviewer
    page.reviewed_at = utcnow()
    page.jury_note = (note or "")[:500]
    page.locked_by_jury = None
    page.jury_lock_expires = None
    if decision == "accepted":
        page.base_points = get_book_points(c, page.book)
        page.bonus_points = to_int(bonus, 0, 0, c.max_bonus_points or 0)
        start, end = page.book.window(c)
        if raised and page.wiki_level == 4 and page.validator:
            pass            # validated before and set back since: that first validation is the one that counts
        elif raised and page.wiki_level == 4 and start <= utcnow() <= last_moment(end):
            # a validation made after the end earns nothing, here as on the wiki
            _set_validator(page, wiki_result.get("user", reviewer), in_tool=True)
        elif raised and page.wiki_level == 4 and not page.tool_validator:
            page.tool_validator = wiki_result.get("user", reviewer)       # remembered in case the end is moved over it later
    else:
        page.base_points = 0 if decision != "pending_review" else get_book_points(c, page.book)
        page.bonus_points = 0

    log_action(c.id, "review_decision", page.page_title, old=old_status, new=decision,
               details={"bonus": page.bonus_points, "note": page.jury_note, "wiki_saved": saved}, username=reviewer)
    return wiki_result


def _held_row(p, titles: dict) -> dict:
    d = _dispute_of(p) or {}
    return {"id": p.id, "page_title": p.page_title, "book_title": titles.get(p.book_id, ""),
            "page_number": p.page_number, "status": p.review_status, "proofreader": p.proofreader,
            "first": d.get("first"), "second": d.get("second"), "decision": p.credit_decision,
            "reason": p.revert_reason}


@app.route("/api/contests/<int:cid>/pages/<int:pid>/credit-decision", methods=["POST"])
def api_credit_decision(cid, pid):
    """A held page (someone reopened it and proofread it again themself): a contest admin or
    reviewer decides who earns it — the earlier proofreader ('first'), the one who reopened it
    ('second'), or nobody ('none'). Can be changed later; the sync keeps it while the page's
    history gives the same dispute."""
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    user = get_current_user()
    if not is_reviewer(c, user):
        return err("unauthorized", 403)
    page = ContestPage.query.filter_by(id=pid, contest_id=cid).first_or_404()
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    d = _dispute_of(page)
    # the chosen person was excluded since: the page itself still counts and can go to the other one
    person_out = page.revert_reason == "excluded" and page.page_number not in parse_excluded_pages_spec(page.book.excluded_pages)
    if not d or not (page.review_status == HELD or page.credit_decision) \
            or (page.wiki_level or 0) < 3 or (page.review_status == 'reverted' and page.revert_reason != NO_CREDIT and not person_out):
        # (a page that left the contest for another reason, e.g. it is no longer proofread, cannot be given to anyone)
        return err("no_dispute")
    choice = json_body().get("choice")
    if choice == page.credit_decision and page.review_status != HELD:      # the same choice again: nothing changes
        return jsonify({"success": True, "page": _held_row(page, {b.id: b.title for b in c.books})})
    if choice not in ("first", "second", "none") or (choice == "first" and not d.get("first")):
        return err("invalid_decision")
    if any(x and same_user(user, x.get("user")) for x in (d.get("first"), d.get("second"))):
        return err("own_page_review")          # nobody decides a dispute they are part of
    if any(x and has_conflict(c, user, x.get("user")) for x in (d.get("first"), d.get("second"))):
        return err("conflict_review", 403)
    old_user, old_status = page.proofreader, page.review_status
    if choice == "none":
        _drop_page(c, page, NO_CREDIT)
    else:
        pick = _dispute_pick(d, choice)
        if pick["user"].lower() in excluded_user_keys(c) | identify_bot_users(c.wiki_domain, [pick["user"]]):
            return err("cannot_earn")
        page.proofreader = pick["user"]
        page.proofread_rev_id = pick.get("rev")
        page.proofread_time = datetime.fromisoformat(pick["time"]) if pick.get("time") else page.proofread_time
        page.credit_note = "decided"
        _list_page(page, get_book_points(c, page.book))   # who earns it is settled; review goes on as usual
    page.credit_decision = choice
    log_action(cid, "credit_decided", page.page_title, old=old_user, new=page.proofreader if choice != "none" else "",
               details={"choice": choice, "from": old_status,
                        "first": (d.get("first") or {}).get("user"), "second": d["second"].get("user")},
               username=user)
    db.session.commit()
    try:
        assign_pending(c)
    except Exception:
        db.session.rollback()
    return jsonify({"success": True, "page": _held_row(page, {b.id: b.title for b in c.books})})


@app.route("/api/contests/<int:cid>/jury/submit", methods=["POST"])
def api_jury_submit(cid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return err("unauthorized", 403)
    data = json_body()
    decision = data.get("decision")
    if not isinstance(decision, str) or decision not in VALID_DECISIONS:
        return err("invalid_decision")
    page = ContestPage.query.filter_by(id=to_int(data.get("page_id"), 0, 0, MAX_ID), contest_id=cid).first_or_404()
    obstacle = _review_obstacle(c, page, reviewer)
    if obstacle:
        return obstacle
    if decision != "rejected" and (page.wiki_level or 0) < 3:
        return err("page_not_reviewable")           # set back on the wiki: nothing proofread to review
    if _decided_since(page, data.get("seen_status"), data.get("seen_reviewed_by"), reviewer):
        return err("decided_meanwhile", 409)
    if page.locked_by_jury and not same_user(page.locked_by_jury, reviewer) \
            and page.jury_lock_expires and page.jury_lock_expires > utcnow():
        return err("page_locked", 409, locked_by=page.locked_by_jury)
    bonus = to_int(data.get("bonus_points"), 0, 0, c.max_bonus_points or 0) if decision == "accepted" else 0
    if page.review_status == decision and same_user(page.reviewed_by, reviewer) \
            and bonus == (page.bonus_points or 0) \
            and clip(data.get("jury_note"), LEN_NOTE) == (page.jury_note or "") \
            and not _wiki_edit_due(c, page, decision) \
            and not (data.get("text_changed") and decision == "accepted" and c.jury_mode == "in_app_validate"):
        return jsonify({"success": True, "duplicate": True, "book_id": page.book_id,
                        "page_number": page.page_number, "wiki_result": {"saved_on_wiki": False}})

    wiki_result = _apply_review(c, page, reviewer, decision, bonus,
                                clip(data.get("jury_note"), LEN_NOTE), get_oauth_creds(),
                                str(data.get("header") or ""), str(data.get("body") or ""),
                                str(data.get("footer") or ""), base_revid=to_int(data.get("rev_id"), 0, 0, 2**62) or None)
    if wiki_result is None:
        return err("contest_closed", 409) if c.closed_at else err("page_not_reviewable")
    db.session.commit()
    if decision == "pending_review":        # reopened: somebody has to review it (equal distribution)
        try:
            assign_pending(c)
        except Exception:
            db.session.rollback()
    return jsonify({"success": True, "book_id": page.book_id, "page_number": page.page_number,
                    "wiki_result": wiki_result})


@app.route("/api/contests/<int:cid>/bulk/candidates", methods=["GET"])
def api_bulk_candidates(cid):
    c = live_contest(cid)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return err("unauthorized", 403)
    if not (c.is_review_enabled and c.bulk_review_enabled):
        return err("bulk_disabled", 403)
    q = _review_query(c, reviewer, arg_id("book_id"),
                      request.args.get("status", "pending_review"),
                      (request.args.get("contributor") or "").strip() or None,
                      review_scope(c, reviewer, request.args.get("scope")))
    rows = (q.with_entities(ContestPage.id, ContestPage.page_title, ContestPage.proofreader, ContestPage.review_status)
            .order_by(ContestPage.book_id, ContestPage.page_number).limit(5000).all())
    return jsonify({"success": True, "total": q.count(),
                    "pages": [{"id": i, "page_title": t, "proofreader": u, "review_status": s} for i, t, u, s in rows]})


@app.route("/api/contests/<int:cid>/bulk/review", methods=["POST"])
def api_bulk_review(cid):
    """Processes up to 50 pages per call (frontend sends chunks). Each page commits on its own,
    so a failure never loses the pages that already succeeded."""
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    reviewer = get_current_user()
    if not is_reviewer(c, reviewer):
        return err("unauthorized", 403)
    data = json_body()
    # reviewing one's own earlier decisions again in one go is open to every reviewer, whatever the bulk setting
    redo = data.get("again") is True
    if not c.is_review_enabled or not (c.bulk_review_enabled or redo):
        return err("bulk_disabled", 403)
    decision = data.get("decision")
    if decision not in ("accepted", "rejected"):
        return err("invalid_decision")
    raw_ids = data.get("page_ids") or []
    if not isinstance(raw_ids, list):
        return err("invalid_value")
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")
    ids = [to_int(x, 0, 0, MAX_ID) for x in raw_ids][:50]
    touch_wiki = as_bool(data.get("touch_wiki"), True)
    seen = data.get("seen") if isinstance(data.get("seen"), dict) else {}      # page id: the status it was listed with
    creds = get_oauth_creds()
    done, skipped_own, unchanged, failed = [], [], [], []
    for pid in ids:
        if c.closed_at:         # closed while this request was running (every commit reloads it)
            failed.append({"id": pid, "error_code": "contest_closed"})
            continue
        page = ContestPage.query.filter_by(id=pid, contest_id=cid).first()
        if not page or page.review_status not in LISTED_STATUSES \
                or (decision == "accepted" and (page.wiki_level or 0) < 3):
            failed.append({"id": pid, "error_code": "page_not_reviewable"})
            continue
        mine = page.review_status != "pending_review" and same_user(page.reviewed_by, reviewer)
        if _decided_since(page, seen.get(str(pid)), None, reviewer):
            failed.append({"id": pid, "error_code": "decided_meanwhile"})
            continue
        if redo and not mine:
            failed.append({"id": pid, "error_code": "page_not_reviewable"})     # changed by somebody since it was listed
            continue
        if same_user(page.proofreader, reviewer):
            skipped_own.append(pid)
            continue
        if has_conflict(c, reviewer, page.proofreader):
            failed.append({"id": pid, "error_code": "conflict_review"})
            continue
        if c.review_assignment == 'equal' and page.assigned_to and not same_user(page.assigned_to, reviewer) \
                and not is_contest_admin(c, reviewer) and not mine:
            failed.append({"id": pid, "error_code": "not_assigned_to_you"})
            continue
        again = page.review_status == decision
        if again and not (touch_wiki and _wiki_edit_due(c, page, decision)):
            unchanged.append(pid)
            continue
        if page.locked_by_jury and not same_user(page.locked_by_jury, reviewer) \
                and page.jury_lock_expires and page.jury_lock_expires > utcnow():
            # another reviewer has this page open right now (same rule as jury/submit)
            failed.append({"id": pid, "error_code": "page_locked", "locked_by": page.locked_by_jury})
            continue
        try:
            # no note in the request = each page keeps its own note (a bulk decision has no note of its own),
            # but what was said with the other verdict does not follow the page to this one
            flipped = page.review_status != "pending_review" and (decision == "accepted") != (page.review_status == "accepted")
            note = clip(data.get("jury_note"), LEN_NOTE) if "jury_note" in data else "" if flipped else (page.jury_note or "")
            res = _apply_review(c, page, reviewer, decision, page.bonus_points if again else 0, note, creds,
                                touch_wiki=touch_wiki)
            if res is None:
                failed.append({"id": pid, "error_code": "contest_closed" if c.closed_at else "page_not_reviewable"})
                continue
            db.session.commit()
            done.append(pid)
            if touch_wiki and res.get("error"):
                failed.append({"id": pid, "error_code": "wiki_edit_failed", "error": res.get("error"), "status_saved": True})
        except Exception:
            db.session.rollback()
            log.exception("bulk review failed for page %s", pid)
            failed.append({"id": pid, "error_code": "exception", "error": "internal error"})
    log_action(cid, "bulk_review", f"{decision}:{len(ids)}",
               details={"done": len(done), "skipped_own": len(skipped_own), "unchanged": len(unchanged),
                        "failed": len(failed)}, username=reviewer)
    db.session.commit()
    names = dict(db.session.query(ContestPage.id, ContestPage.page_title).filter(
        ContestPage.contest_id == cid, ContestPage.id.in_([f["id"] for f in failed])).all()) if failed else {}
    for f in failed:
        f["page_title"] = names.get(f["id"])
    return jsonify({"success": True, "done": done, "skipped_own": skipped_own, "unchanged": unchanged, "failed": failed})


@app.route("/api/contests/<int:cid>/batch-revert", methods=["POST"])
def api_batch_revert(cid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    reviewer = get_current_user()
    if not is_contest_admin(c, reviewer):
        return err("unauthorized", 403)
    if c.approval_status != "approved":
        return err("contest_awaiting_approval")             # (as every other action that edits the wiki)
    creds = get_oauth_creds()
    data = json_body()
    after_id = to_int(data.get("after_id"), 0, 0, 2**62)
    todo = ContestPage.query.filter(ContestPage.contest_id == cid, ContestPage.review_status == 'rejected',
                                    ContestPage.wiki_level == 3)
    # a small batch per request (each page is a wiki edit); the caller continues from `next_after_id`, so pages
    # that failed (protected, no rights) are passed over instead of being picked again and again
    rejected_pages = todo.filter(ContestPage.id > after_id).order_by(ContestPage.id).limit(10).all()
    reverted, errors, last_id = 0, [], after_id
    for pid in [p.id for p in rejected_pages]:
        db.session.commit()         # both are read afresh: a reviewer may have decided otherwise meanwhile
        if c.closed_at:
            break
        last_id = pid
        p = db.session.get(ContestPage, pid)
        if p is None or p.review_status != 'rejected' or p.wiki_level != 3:
            continue
        res = edit_wikisource_live(wiki_domain=c.wiki_domain, page_title=p.page_title, level=1, username=reviewer,
                                   header="", body="", footer="",
                                   summary=f"Batch revert rejected page via ProofSource ({c.title})",
                                   oauth_creds=creds, fetch_existing_if_empty=True, expect_level=3, unchanged_since=p.reviewed_at)
        db.session.commit()
        p = db.session.get(ContestPage, pid)
        if p is None:
            continue                # its book was removed during the edit
        if res.get("saved_on_wiki"):
            p.wiki_level = 1
            if p.review_status == 'rejected':       # else decided otherwise during the edit: the next sync reads the page
                p.last_rev_id = res.get("revid") or p.last_rev_id
            reverted += 1
        elif res.get("skipped"):
            p.wiki_level = res.get("current_level", p.wiki_level)   # someone changed it on the wiki since: leave it as it is
        else:
            errors.append(res.get("error", "Failed"))
        db.session.commit()
    remaining = todo.filter(ContestPage.id > last_id).count()
    log_action(cid, "batch_revert", str(len(rejected_pages)), details={"reverted": reverted, "errors": len(errors)})
    db.session.commit()
    return jsonify({"success": True, "total_rejected": len(rejected_pages), "reverted_on_wiki": reverted,
                    "remaining": remaining, "next_after_id": last_id if remaining else 0,
                    "error": errors[0] if errors else None})


# =====================================================================
#  Export, backup, restore, audit
# =====================================================================

@app.route("/api/contests/<int:cid>/export-csv", methods=["GET"])
def api_export_csv(cid):
    c = visible_contest(cid)
    si = io.StringIO()
    cw = csv.writer(si)
    # same columns as the on-screen leaderboard: Accepted/Pending/Needs fix/Rejected only with review,
    # Validated only when validation earns points
    review = c.is_review_enabled
    val = bool(c.validate_points and c.validate_points > 0)
    cols = [("Rank", None), ("Participant", "username"), ("Proofread", "submitted")]
    if review:
        cols += [("Accepted", "accepted"), ("Pending", "pending"), ("Needs Fix", "needs_fix")]
    if val:
        cols.append(("Validated", "validated"))
    if review:
        cols.append(("Bonus Points", "bonus"))
    cols.append(("Total Points", "points"))
    cw.writerow([h for h, _ in cols])
    for r in compute_contest_leaderboard(c):
        cw.writerow([r["rank"] if k is None else backup_engine.csv_safe(r[k]) if k == "username" else r[k]
                     for _, k in cols])
    return Response(si.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment;filename=proofsource_{c.slug}_results.csv"})


@app.route("/api/contests/<int:cid>/backup.json", methods=["GET"])
def api_backup_json(cid):
    c = live_contest(cid)
    if not is_contest_admin(c, get_current_user()):
        return err("admin_only", 403)
    limited = rate_limit("backup", 20, 3600)
    if limited:
        return limited
    payload = backup_engine.export_contest(c, ContestPage, AuditLog, secret=app.secret_key)
    try:
        backup_engine.save_json_file(payload, f"contest{c.id}-{c.slug}")   # server-side copy too
    except Exception:
        log.exception("server-side backup copy failed")
    c.last_backup_at = utcnow()
    log_action(c.id, "backup_export", "json", details=payload["counts"])
    db.session.commit()
    body = json.dumps(payload, ensure_ascii=False)
    fname = f"proofsource_{c.slug}_backup_{utcnow().strftime('%Y%m%d-%H%M')}.json"
    return Response(body, mimetype="application/json",
                    headers={"Content-Disposition": f"attachment;filename={fname}"})


@app.route("/api/contests/<int:cid>/backup-pages.csv", methods=["GET"])
def api_backup_pages_csv(cid):
    c = live_contest(cid)
    if not is_contest_admin(c, get_current_user()):
        return err("admin_only", 403)
    log_action(c.id, "backup_export", "csv")
    db.session.commit()
    fname = f"proofsource_{c.slug}_pages_{utcnow().strftime('%Y%m%d-%H%M')}.csv"
    return Response(stream_with_context(backup_engine.pages_csv_iter(c, ContestPage)), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment;filename={fname}"})


def _read_backup_upload():
    if "file" in request.files:
        raw = request.files["file"].read()
    else:
        raw = request.get_data()
    payload = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("not_json_object")
    return payload


def _backup_problems(payload, c: Contest, user: str) -> list:
    """Backups are signed with the server secret: a contest admin cannot hand-craft one (e.g. to
    give pages points nobody earned). Only the tool admin may restore unsigned/legacy files."""
    problems = backup_engine.validate_backup(payload, expected_contest_id=c.id, secret=app.secret_key,
                                             allow_unsigned=is_super_admin(user))
    if not problems and payload["data"]["contest"].get("wiki_domain") != c.wiki_domain:
        problems = ["different_wiki"]           # made before the contest moved to another wiki: other books and pages
    return problems


@app.route("/api/contests/<int:cid>/restore/validate", methods=["POST"])
def api_restore_validate(cid):
    c = live_contest(cid)
    if not is_contest_admin(c, get_current_user()):
        return err("admin_only", 403)
    try:
        payload = _read_backup_upload()
    except RequestEntityTooLarge:
        return _too_large()
    except Exception:
        return err("invalid_backup", problems=["not_json"])
    problems = _backup_problems(payload, c, get_current_user())
    return jsonify({"success": not problems, "problems": problems, "counts": payload.get("counts"),
                    "exported_at": payload.get("exported_at")})


@app.route("/api/contests/<int:cid>/restore", methods=["POST"])
def api_restore(cid):
    c = live_contest(cid)
    if c.closed_at:
        return err("contest_closed", 409)
    user = get_current_user()
    if not is_contest_admin(c, user):
        return err("admin_only", 403)
    try:
        payload = _read_backup_upload()
    except RequestEntityTooLarge:
        return _too_large()
    except Exception:
        return err("invalid_backup", problems=["not_json"])
    problems = _backup_problems(payload, c, user)
    if problems:
        return err("invalid_backup", problems=problems)
    limited = rate_limit("restore", 5, 600, user)
    if limited:
        return limited
    try:
        backup_engine.snapshot_database(db.engine, f"pre-restore-c{c.id}")
    except Exception:
        log.exception("pre-restore snapshot failed")
    try:
        res = backup_engine.restore_contest(db, c, payload, {
            "Contest": Contest, "IndexBook": IndexBook, "ContestPage": ContestPage,
            "AuditLog": AuditLog, "Hub": Hub, "Enrollment": Enrollment}, user)
    except Exception:
        log.exception("restore failed for contest %s", c.id)
        return err("restore_failed", 500)
    try:
        _after_restore(c, to_int(payload["data"].get("last_rename"), 0, 0, MAX_ID))
    except Exception:
        db.session.rollback()
        log.exception("re-applying rules after the restore of contest %s failed", c.id)
    return jsonify({"success": True, **res})


def _after_restore(c: Contest, last_rename: int = 0):
    """A backup may be older than the central contest's current rules or than some account
    renames: the central rules win again, and every rename the backup does not contain yet is applied
    again (never an older one: somebody else may have taken the old name since)."""
    db.session.refresh(c)
    if c.hub_id:
        apply_central_rules(c)
        apply_submission_mode(c)
        _recalc_points(c)
    if not allows_bonus(c):
        ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.bonus_points != 0) \
            .update({"bonus_points": 0}, synchronize_session=False)
    for r in (UserRename.query.filter(UserRename.wiki_domain == c.wiki_domain, UserRename.id > last_rename)
              .order_by(UserRename.renamed_at, UserRename.id).all()):
        apply_user_rename(c.wiki_domain, r.old_name, r.new_name, r.renamed_at, only=c)
    c.rules_version = None      # the backup may have been decided by older rules: check all pages again
    db.session.commit()
    assign_pending(c, rebalance=True)


@app.route("/api/contests/<int:cid>/audit", methods=["GET"])
def api_audit(cid):
    c = live_contest(cid)
    if not is_contest_admin(c, get_current_user()):
        return err("admin_only", 403)
    page_no = min(10**6, max(1, request.args.get("page", default=1, type=int)))
    per = min(200, max(10, request.args.get("per", default=50, type=int)))
    q = AuditLog.query.filter_by(contest_id=cid)
    action = request.args.get("action")
    if action:
        q = q.filter_by(action=action)
    total = q.count()
    rows = q.order_by(AuditLog.id.desc()).offset((page_no - 1) * per).limit(per).all()
    return jsonify({"success": True, "total": total, "page": page_no, "per": per, "entries": [
        {"id": a.id, "username": a.username, "action": a.action, "target": a.target,
         "old_value": a.old_value, "new_value": a.new_value, "details": a.details,
         "created_iso": iso(a.created_at)} for a in rows]})


def _tool_admins_payload():
    rows = ToolAdmin.query.order_by(ToolAdmin.created_at.asc()).all()
    return {"success": True,
            "root": sorted(ROOT_ADMINS),
            "admins": [{"username": a.username, "added_by": a.added_by, "iso": iso(a.created_at)} for a in rows]}


@app.route("/api/admin/tool-admins", methods=["GET", "POST"])
def api_tool_admins():
    user = get_current_user()
    if not is_super_admin(user):
        return err("super_admin_only", 403)
    if request.method == "GET":
        return jsonify(_tool_admins_payload())
    name = canonical_username(clip(json_body().get("username"), 120))
    if name.lower().startswith("user:"):
        name = canonical_username(name[5:])
    if not name or len(name) > 85 or any(ch in name for ch in "#<>[]|{}/@:"):
        return err("invalid_username")
    if name in ROOT_ADMINS or ToolAdmin.query.filter(func.lower(ToolAdmin.username) == name.lower()).first():
        return err("already_tool_admin")
    if global_account_exists(name) is False:
        return err("user_not_found")
    db.session.add(ToolAdmin(username=name, added_by=user))
    log_action(None, "tool_admin_add", name, username=user)
    try:
        db.session.commit()
    except IntegrityError:          # added a moment ago by another tool admin
        db.session.rollback()
        return err("already_tool_admin")
    invalidate_tool_admin_cache()
    return jsonify(_tool_admins_payload())


@app.route("/api/admin/tool-admins/<path:username>", methods=["DELETE"])
def api_tool_admin_remove(username):
    user = get_current_user()
    if not is_super_admin(user):
        return err("super_admin_only", 403)
    name = canonical_username(username)
    if name in ROOT_ADMINS:
        return err("cannot_remove_root_admin")
    row = ToolAdmin.query.filter(ToolAdmin.username == name).first()
    if not row:
        return err("not_found", 404)
    db.session.delete(row)
    log_action(None, "tool_admin_remove", name, username=user)
    db.session.commit()
    invalidate_tool_admin_cache()
    return jsonify(_tool_admins_payload())


@app.route("/api/admin/snapshots", methods=["GET", "POST"])
def api_snapshots():
    user = get_current_user()
    if not is_super_admin(user):
        return err("super_admin_only", 403)
    if request.method == "POST":
        res = backup_engine.snapshot_database(db.engine, "manual")
        return jsonify({"success": res.get("ok", False), **res})
    return jsonify({"success": True, "snapshots": backup_engine.list_snapshots(), "dir": backup_engine.backup_dir()})


# =====================================================================
#  Deletion (request by a contest admin, executed by the tool admin)
# =====================================================================

TRASH_DAYS = 7


def _actor() -> str:
    """Who an audit entry is written for: the logged-in user, or 'system' outside a request."""
    return (get_current_user() if request else None) or "system"


def _trash_contest(c: Contest, actor: str, reason: str = "", when=None) -> str:
    """Deleting puts the contest in the trash (hidden from everybody but the tool admin) after a
    server-side JSON backup; it is really removed after TRASH_DAYS or when the trash is emptied."""
    payload = backup_engine.export_contest(c, ContestPage, AuditLog, secret=app.secret_key)
    path = backup_engine.save_json_file(payload, f"deleted-contest{c.id}-{c.slug}", keep=None)
    log_action(c.id, "contest_deleted", c.slug, details={"title": c.title, "requested_by": c.delete_requested_by,
                                                         "reason": reason or c.delete_reason, "backup": os.path.basename(path)},
               username=actor)
    c.deleted_at, c.deleted_by = when or utcnow(), actor
    c.delete_requested_by, c.delete_requested_at, c.delete_reason = None, None, ""
    return os.path.basename(path)


def _purge_contest(c: Contest, actor: str = None):
    """The real removal (after the trash period). The audit log keeps the record."""
    log_action(c.id, "contest_purged", c.slug, details={"title": c.title}, username=actor or _actor())
    SlugAlias.query.filter_by(contest_id=c.id).delete()
    Enrollment.query.filter_by(contest_id=c.id).delete(synchronize_session=False)
    ContestPage.query.filter_by(contest_id=c.id).delete(synchronize_session=False)
    IndexBook.query.filter_by(contest_id=c.id).delete(synchronize_session=False)
    db.session.delete(c)


def _purge_hub(h: Hub, actor: str = None):
    for c in list(h.contests):
        _purge_contest(c, actor)
    log_action(None, "central_purged", h.slug, details={"title": h.title}, username=actor or _actor())
    db.session.delete(h)


_last_trash_sweep = [0.0]


def purge_expired_trash(force: bool = False) -> int:
    """Removes whatever has been in the trash longer than TRASH_DAYS. Cheap: runs at most every 10 minutes."""
    if not force and time.monotonic() - _last_trash_sweep[0] < 600:
        return 0
    _last_trash_sweep[0] = time.monotonic()
    cutoff = utcnow() - timedelta(days=TRASH_DAYS)
    n = 0
    for h in Hub.query.filter(Hub.deleted_at.isnot(None), Hub.deleted_at < cutoff).all():
        _purge_hub(h, "system"); n += 1       # (whoever's visit started the sweep did not do it)
    for c in Contest.query.filter(Contest.deleted_at.isnot(None), Contest.deleted_at < cutoff).all():
        if c.hub_id is None or db.session.get(Hub, c.hub_id) is None:
            _purge_contest(c, "system"); n += 1
    if n:
        db.session.commit()
    return n


def _request_delete(obj, user, reason):
    obj.delete_requested_by = user
    obj.delete_requested_at = utcnow()
    obj.delete_reason = clip(reason, 1000)


@app.route("/api/contests/<int:cid>/delete-request", methods=["POST", "DELETE"])
def api_contest_delete_request(cid):
    c = live_contest(cid)
    user = get_current_user()
    if c.hub_id:
        return err("delete_via_central")
    if not is_listed_admin(c, user):
        return err("admin_only", 403)
    if request.method == "DELETE":
        c.delete_requested_by = None; c.delete_requested_at = None; c.delete_reason = ""
        log_action(c.id, "delete_request_cancelled", c.slug)
    else:
        _request_delete(c, user, json_body().get("reason"))
        log_action(c.id, "delete_requested", c.slug, details=c.delete_reason)
    db.session.commit()
    return jsonify({"success": True})


@app.route("/api/contests/<int:cid>/delete", methods=["POST"])
def api_contest_delete(cid):
    c = live_contest(cid)
    user = get_current_user()
    if c.hub_id:
        return err("delete_via_central")
    if not can_delete(c, user):
        return err("delete_forbidden", 403)
    backup = _trash_contest(c, user)
    db.session.commit()
    return jsonify({"success": True, "backup": backup, "trash_days": TRASH_DAYS})


@app.route("/api/central/<slug>/delete-request", methods=["POST", "DELETE"])
def api_central_delete_request(slug):
    h = live_hub(slug)
    user = get_current_user()
    if not is_listed_admin(h, user):
        return err("admin_only", 403)
    if request.method == "DELETE":
        h.delete_requested_by = None; h.delete_requested_at = None; h.delete_reason = ""
    else:
        _request_delete(h, user, json_body().get("reason"))
    log_action(None, "central_delete_request" if request.method == "POST" else "central_delete_request_cancelled", h.slug)
    db.session.commit()
    return jsonify({"success": True})


@app.route("/api/central/<slug>/delete", methods=["POST"])
def api_central_delete(slug):
    h = live_hub(slug)
    user = get_current_user()
    if not can_delete(h, user):
        return err("delete_forbidden", 403)
    when = utcnow()
    backups = [_trash_contest(c, user, f"central {h.slug} deleted", when) for c in list(h.contests)]
    log_action(None, "central_deleted", h.slug, details={"title": h.title, "requested_by": h.delete_requested_by,
                                                        "reason": h.delete_reason, "backups": backups}, username=user)
    h.deleted_at, h.deleted_by = when, user
    h.delete_requested_by, h.delete_requested_at, h.delete_reason = None, None, ""
    db.session.commit()
    return jsonify({"success": True, "backups": backups, "trash_days": TRASH_DAYS})


# ---------- trash (tool admin only) ----------

def _trash_entries():
    out = []
    for h in Hub.query.filter(Hub.deleted_at.isnot(None)).all():
        out.append({"type": "central", "slug": h.slug, "title": h.title, "deleted_by": h.deleted_by,
                    "deleted_iso": iso(h.deleted_at), "purge_iso": iso(h.deleted_at + timedelta(days=TRASH_DAYS)),
                    "projects": len(h.contests)})
    for c in Contest.query.filter(Contest.deleted_at.isnot(None)).all():
        if c.hub_id and c.hub and c.hub.deleted_at:
            continue            # listed under its central contest
        out.append({"type": "contest", "id": c.id, "slug": c.slug, "lang_code": c.lang_code, "title": c.title,
                    "wiki_domain": c.wiki_domain, "deleted_by": c.deleted_by, "deleted_iso": iso(c.deleted_at),
                    "purge_iso": iso(c.deleted_at + timedelta(days=TRASH_DAYS)),
                    "pages": ContestPage.query.filter_by(contest_id=c.id).count()})
    out.sort(key=lambda e: e["deleted_iso"], reverse=True)
    return out


def _trash_target(data):
    """(object, kind) for a trash request body, or (None, None)."""
    if data.get("type") == "central":
        h = Hub.query.filter_by(slug=str(data.get("slug") or "").lower()).first()
        return (h, "central") if h and h.deleted_at else (None, None)
    c = db.session.get(Contest, to_int(data.get("id"), 0, 0, 2**31 - 1)) if str(data.get("id") or "").isdigit() else None
    return (c, "contest") if c and c.deleted_at else (None, None)


@app.route("/api/admin/trash", methods=["GET"])
def api_trash():
    user = get_current_user()
    if not is_super_admin(user):
        return err("admin_only", 403)
    purge_expired_trash(force=True)
    return jsonify({"items": _trash_entries(), "days": TRASH_DAYS})


@app.route("/api/admin/trash/restore", methods=["POST"])
def api_trash_restore():
    user = get_current_user()
    if not is_super_admin(user):
        return err("admin_only", 403)
    obj, kind = _trash_target(json_body())
    if obj is None:
        return err("not_found", 404)
    if kind == "contest" and obj.hub_id and obj.hub and obj.hub.deleted_at:
        return err("restore_central_first")
    if kind == "central":
        for c in obj.contests:
            if c.deleted_at:
                c.deleted_at = c.deleted_by = None
    obj.deleted_at = obj.deleted_by = None
    log_action(getattr(obj, "id", None) if kind == "contest" else None, "trash_restored", obj.slug, username=user)
    db.session.commit()
    return jsonify({"success": True})


@app.route("/api/admin/trash/purge", methods=["POST"])
def api_trash_purge():
    """Removes one trashed item for good, or (without a body target) empties the whole trash."""
    user = get_current_user()
    if not is_super_admin(user):
        return err("admin_only", 403)
    data = json_body()
    if as_bool(data.get("all")):
        n = 0
        for h in Hub.query.filter(Hub.deleted_at.isnot(None)).all():
            _purge_hub(h); n += 1
        for c in Contest.query.filter(Contest.deleted_at.isnot(None)).all():
            _purge_contest(c); n += 1
        log_action(None, "trash_emptied", "", details={"items": n}, username=user)
        db.session.commit()
        return jsonify({"success": True, "removed": n})
    obj, kind = _trash_target(data)
    if obj is None:
        return err("not_found", 404)
    _purge_hub(obj) if kind == "central" else _purge_contest(obj)
    log_action(None, "trash_purged", obj.slug, username=user)
    db.session.commit()
    return jsonify({"success": True, "removed": 1})


# =====================================================================
#  Central contests (central control panel)
# =====================================================================

POLICY_VALUES = ("yes", "no", "project")


def central_status(h: Hub, now=None) -> str:
    now = now or utcnow()
    if h.approval_status == 'pending':
        return "pending_approval"
    if h.approval_status == 'rejected':
        return "rejected"
    if h.start_time and now < h.start_time:
        return "upcoming"
    if h.end_time and now > last_moment(h.end_time):
        return "ended"
    return "running"


def is_central_admin(h: Hub, user: str) -> bool:
    if not user:
        return False
    if is_super_admin_name(user) or same_user(h.created_by, user):
        return True
    return user_in_list(user, h.admins)


def can_approve_central(h: Hub, user: str, domains=None) -> bool:
    if not user:
        return False
    if is_super_admin_name(user):
        return True
    domains = domains if domains is not None else [c.wiki_domain for c in h.contests]
    return any(is_user_wiki_admin(d, user) for d in set(domains))


def can_see_central(h: Hub, user: str) -> bool:
    """As can_see_contest: a rejected one exists only for its admins and for those who can approve it; and for
    the admins of its projects, whose own project page links to it."""
    return h.approval_status != "rejected" or is_central_admin(h, user) or can_approve_central(h, user) \
        or any(is_listed_admin(c, user) for c in h.contests)


def _parse_projects(raw) -> list:
    out, seen = [], set()
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 100:
        raise ValueError("invalid_project")
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid_project")
        if not str(item.get("wiki_domain") or "").strip():
            continue
        dom = normalize_wiki_domain(item.get("wiki_domain"))
        if not dom:
            raise ValueError("invalid_project")
        if dom in seen:
            continue
        seen.add(dom)
        out.append({"wiki_domain": dom, "admins": clip(", ".join(split_users(str(item.get("admins") or ""))), LEN_USERS)})
    return out


def _merge_projects(h: Hub, projects: list, base: list) -> list:
    """The project list a central contest gets when the form was opened on `base`: what another admin added,
    removed or changed since then stays, unless the same row was edited in the form too."""
    now = {c.wiki_domain: ", ".join(split_users(c.admins)) for c in h.contests}
    was = {p["wiki_domain"]: p["admins"] for p in base}
    out, sent = [], set()
    for p in projects:
        dom = p["wiki_domain"]
        sent.add(dom)
        if dom in was and p["admins"] == was[dom]:
            if dom in now:
                out.append({"wiki_domain": dom, "admins": now[dom]})
        else:
            out.append(p)
    return out + [{"wiki_domain": d, "admins": a} for d, a in now.items() if d not in was and d not in sent]


def sync_children(h: Hub, projects: list, actor: str):
    """Create / update one child contest per project. Raises ValueError('project_has_data') when a
    project with recorded pages would be removed."""
    existing = {c.wiki_domain: c for c in h.contests}
    wanted = {p["wiki_domain"]: p for p in projects}
    for dom, c in existing.items():
        if dom not in wanted:
            if _has_contest_data(c.id):
                raise ValueError("project_has_data")
            log_action(c.id, "project_removed", dom, username=actor)
            db.session.delete(c)
    for dom, p in wanted.items():
        c = existing.get(dom)
        admins = p["admins"] or with_user(h.created_by)
        is_new = not c
        if is_new:
            lang = dom.split(".")[0] if dom.count(".") >= 2 else "mul"
            c = Contest(rules_version=RULES_VERSION, slug=generate_unique_slug(f"{h.slug}-{lang}"), title=h.title, description=h.description or "",
                        wiki_domain=dom, start_time=h.start_time, end_time=h.end_time, created_by=actor,
                        admins=admins, juries=admins, hub_id=h.id, approval_status=h.approval_status,
                        approved_by=h.approved_by, last_synced_at=None)
            db.session.add(c)
            db.session.flush()
            log_action(c.id, "contest_create", c.slug, new={"central": h.slug, "admins": admins}, username=actor)
        elif split_users(c.admins) != split_users(admins):
            log_action(c.id, "config_change", "admins", old=c.admins, new=admins, username=actor)
            c.admins = admins
            forget_reopened_revs(c.id)
            if not c.closed_at:
                c.last_synced_at = None
        c.hub = h
        if is_new:
            apply_central_rules(c)      # the others: propagate_central, which also brings their pages in line


CENTRAL_RULE_FIELDS = ("start_time", "end_time", "proofread_points", "validate_points", "review_enabled", "allow_custom_points",
                       "max_bonus_points", "submission_mode")


def _take_central_rules(c: Contest, dates_changed: bool, points_changed: bool, actor: str, withdraw: bool = False) -> bool:
    """Brings one project and its pages in line with the central rules (logged field by field). True when its
    review assignment must be re-balanced."""
    def rules():
        return {f: iso(v) if isinstance(v := getattr(c, f), datetime) else v for f in CENTRAL_RULE_FIELDS}

    old, old_mode, old_review = rules(), submission_mode(c), c.is_review_enabled
    apply_central_rules(c)
    new = rules()
    diff = [f for f in CENTRAL_RULE_FIELDS if old[f] != new[f]]
    if diff:
        log_action(c.id, "config_change", "central", old={f: old[f] for f in diff}, new={f: new[f] for f in diff}, username=actor)
    if submission_mode(c) != old_mode:
        apply_submission_mode(c)
        if withdraw and (taken := withdraw_listed_pages(c)):
            log_action(c.id, "config_change", "central", details={"withdrawn_pages": taken}, username=actor)
    if not allows_bonus(c):
        # no bonus in this central contest: bonus points given before the change stop counting too
        (ContestPage.query.filter(ContestPage.contest_id == c.id, ContestPage.bonus_points != 0)
         .update({"bonus_points": 0}, synchronize_session=False))
    if dates_changed:
        forget_page_revs(contest_id=c.id)
        c.last_synced_at = None
    if points_changed:
        _recalc_points(c)
    return c.is_review_enabled != old_review or submission_mode(c) != old_mode


def propagate_central(h: Hub, dates_changed: bool, points_changed: bool, actor: str = "", withdraw: bool = False) -> list:
    """Applies the central rules to every open project. Returns the projects whose review
    assignment must be re-balanced (call assign_pending after committing)."""
    # a closed project keeps its results; it takes the new rules when reopened
    return [c for c in h.contests if not c.closed_at and _take_central_rules(c, dates_changed, points_changed, actor, withdraw)]


def _central_fields_from(data: dict, h: Hub, lock_started: bool = False):
    if "title" in data:
        if not clip(data.get("title"), LEN_TITLE):
            raise ValueError("title_required")
        h.title = clip(data["title"], LEN_TITLE)
    if "link" in data and data["link"] is not None:
        link = str(data["link"]).strip()
        if link and not security.safe_http_url(link):
            raise ValueError("invalid_link")   # blocks javascript:/data: links (stored XSS)
        h.link = link
    for f, n in (("description", LEN_TEXT), ("admins", LEN_USERS), ("announcement_en", LEN_TEXT), ("announcement_bn", LEN_TEXT)):
        if f in data and data[f] is not None:
            setattr(h, f, clip(data[f], n))
    def _dt(raw):
        try:
            return parse_dt_in(raw)
        except ValueError:
            raise ValueError("invalid_dates")      # never the raw text the user typed
    if data.get("start_time"):
        new_start = _dt(data["start_time"])
        if lock_started and h.start_time and utcnow() >= h.start_time:
            if _minute(new_start) != _minute(h.start_time):
                raise ValueError("start_locked")      # once begun, the start moves only with the warning accepted
        else:
            h.start_time = new_start
    if data.get("end_time"):
        # the end may move either way, also into the past or after the contest ended: the next sync
        # counts the pages again for the new dates (see _drop_page / outside_window)
        h.end_time = _dt(data["end_time"])
    if not h.start_time or not h.end_time:
        raise ValueError("invalid_dates")
    if h.end_time <= h.start_time:
        raise ValueError("end_before_start")
    for f in ("proofread_points", "validate_points"):
        if f in data and data[f] not in (None, ""):
            setattr(h, f, to_int(data[f], 0, 0, 10000))
    for f in ("custom_points_policy", "bonus_policy", "review_policy"):
        if f in data:
            if data[f] not in POLICY_VALUES:
                raise ValueError("invalid_value")
            setattr(h, f, data[f])
    if "submission_policy" in data:
        if data["submission_policy"] not in ("project",) + SUBMISSION_MODES:
            raise ValueError("invalid_value")
        h.submission_policy = data["submission_policy"]


def central_brief(h: Hub, now=None) -> dict:
    return {"slug": h.slug, "title": h.title, "status": central_status(h, now), "approval_status": h.approval_status,
            "start_iso": iso(h.start_time), "end_iso": iso(h.end_time), "link": security.safe_http_url(h.link),
            "child_ids": [c.id for c in h.contests], "project_count": len(h.contests)}


@app.route("/api/central", methods=["GET"])
def api_list_central():
    user = get_current_user()
    now = utcnow()
    out = []
    for h in Hub.query.filter(Hub.deleted_at.is_(None)).order_by(Hub.start_time.desc()).all():
        if not can_see_central(h, user):
            continue
        out.append(central_brief(h, now))
    return jsonify({"centrals": out})


@app.route("/api/central", methods=["POST"])
def api_create_central():
    user = get_current_user()
    if not user:
        return err("auth_required", 401)
    data = json_body()
    try:
        projects = _parse_projects(data.get("projects"))
    except ValueError as e:
        return err(str(e))
    if not projects:
        return err("projects_required")
    limited = rate_limit("create", 10, 3600, user)
    if limited:
        return limited
    raw_slug = clip(data.get("slug"), 200)
    slug = re.sub(r'[^a-zA-Z0-9_-]', '', raw_slug).lower()[:60] or str(random.randint(100000, 999999))
    if Hub.query.filter_by(slug=slug).first():
        return err("slug_taken")
    h = Hub(slug=slug, title="", created_by=user, admins="")
    if not clip(data.get("title"), LEN_TITLE):
        return err("title_required")
    try:
        _central_fields_from(data, h)
    except ValueError as e:
        return err(str(e))
    h.admins = with_user(user, h.admins)
    auto = can_approve_central(h, user, [p["wiki_domain"] for p in projects])
    h.approval_status = 'approved' if auto else 'pending'
    h.approved_by = user if auto else None
    db.session.add(h)
    try:
        db.session.flush()
    except IntegrityError:          # the same address was taken a moment ago by another request
        db.session.rollback()
        return err("slug_taken")
    try:
        sync_children(h, projects, user)
    except ValueError as e:
        db.session.rollback()
        return err(str(e))
    log_action(None, "central_create", slug, new={"title": h.title, "projects": [p["wiki_domain"] for p in projects]})
    db.session.commit()
    return jsonify({"success": True, "slug": h.slug, "approval_status": h.approval_status})


@app.route("/api/central/<slug>/config", methods=["POST"])
def api_update_central(slug):
    h = live_hub(slug)
    user = get_current_user()
    if not is_central_admin(h, user):
        return err("admin_only", 403)
    data = json_body()
    old = (h.start_time, h.end_time, h.proofread_points, h.custom_points_policy)
    began = bool(h.start_time) and utcnow() >= h.start_time      # judged by the start it had, not by the one just sent
    try:
        _central_fields_from(data, h, lock_started=not as_bool(data.get("confirm_start_change"), False))
        if "projects" in data:
            sent = projects = _parse_projects(data["projects"])
            if isinstance(data.get("projects_base"), list):
                projects = _merge_projects(h, sent, _parse_projects(data["projects_base"]))
            if not projects:
                # as when it was created: a central contest has a project. (A list that is empty only after
                # another admin's change was merged in: the form is out of date.)
                raise ValueError("projects_changed" if sent else "projects_required")
            if began and \
                    {c.wiki_domain for c in h.contests} - {p["wiki_domain"] for p in projects}:
                raise ValueError("project_locked")    # projects can be added, not taken away, once begun
            sync_children(h, projects, user)
    except ValueError as e:
        db.session.rollback()
        return err(str(e))
    rebalance = propagate_central(h, dates_changed=(old[0], old[1]) != (h.start_time, h.end_time),
                                  points_changed=(old[2], old[3]) != (h.proofread_points, h.custom_points_policy), actor=user,
                                  withdraw=as_bool(data.get("withdraw_listed"), False))
    log_action(None, "central_config", h.slug, details={k: v for k, v in data.items() if k not in ("projects", "projects_base")})
    db.session.commit()
    for c in rebalance:
        try:
            assign_pending(c, rebalance=True)
        except Exception:
            db.session.rollback()
            log.exception("re-balancing the review of contest %s failed", c.id)
    return jsonify({"success": True})


@app.route("/api/central/<slug>/approve", methods=["POST"])
def api_approve_central(slug):
    h = live_hub(slug)
    user = get_current_user()
    if not can_approve_central(h, user):
        return err("approve_forbidden", 403)
    decision = json_body().get("decision")
    if decision not in ("approved", "rejected"):
        return err("invalid_value", 400)
    if decision == h.approval_status:
        return jsonify({"success": True, "approval_status": decision, "unchanged": True})
    if decision == "rejected" and any(c.closed_at for c in h.contests):
        return err("contest_closed", 409)       # as for a single contest: closed results are final
    h.approval_status = decision
    h.approved_by = user
    for c in h.contests:
        was, c.approval_status = c.approval_status, h.approval_status
        c.approved_by = user
        log_action(c.id, "contest_approval", c.slug, old=was, new=decision, details={"central": h.slug})
    log_action(None, "central_approval", h.slug, new=h.approval_status)
    db.session.commit()
    return jsonify({"success": True, "approval_status": h.approval_status})


@app.route("/api/central/<slug>", methods=["GET"])
def api_get_central(slug):
    h = live_hub(slug)
    user = get_current_user()
    if not can_see_central(h, user):
        abort(404)
    now = utcnow()
    combined, projects, daily = {}, [], {}
    totals = {"listed": 0, "accepted": 0, "books": 0, "pending": 0, "reviewed": 0, "total_pages": 0}
    any_review = False
    _warm_bot_flags(h.contests)
    for c in sorted(h.contests, key=lambda x: x.wiki_domain):
        board = compute_contest_leaderboard(c)
        bstats = book_stats_map(c.id)
        listed = sum(v["listed"] for v in bstats.values())
        accepted = sum(v["accepted"] + (0 if c.is_review_enabled else v["pending"]) for v in bstats.values())
        reverted = sum(v["reverted"] for v in bstats.values())
        totals["reverted"] = totals.get("reverted", 0) + reverted
        books = len([b for b in c.books if b.is_active])
        totals["listed"] += listed
        totals["accepted"] += accepted
        totals["books"] += books
        totals["total_pages"] += sum(effective_page_count(b) for b in c.books if b.is_active)
        if c.is_review_enabled:
            any_review = True
            pending = sum(v["pending"] for v in bstats.values())
            totals["pending"] += pending
            totals["reviewed"] += max(0, listed - pending)
        projects.append({"contest_id": c.id, "slug": c.slug, "lang_code": c.lang_code, "wiki_domain": c.wiki_domain,
                         "title": c.title, "admins_list": split_users(c.admins), "books": books, "listed": listed,
                         "accepted": accepted, "reverted": reverted, "participants": len(board),
                         "points": sum(r["points"] for r in board), "submission_mode": submission_mode(c),
                         "review_enabled": c.is_review_enabled, "is_admin": is_contest_admin(c, user)})
        for r in board:
            key = r["username"].strip().lower()   # SUL: one global account name on every wiki
            d = combined.setdefault(key, {"username": r["username"], "points": 0, "accepted": 0, "submitted": 0,
                                          "validated": 0, "pending": 0, "needs_fix": 0, "projects": {}})
            d["points"] += r["points"]
            d["accepted"] += r["accepted"]
            d["submitted"] += r["submitted"]
            d["validated"] += r["validated"]
            d["pending"] += r["pending"]
            d["needs_fix"] += r["needs_fix"]
            d["projects"][c.wiki_domain] = d["projects"].get(c.wiki_domain, 0) + r["points"]
        for row in compute_daily_activity(c):
            d = daily.setdefault(row["date"], {"date": row["date"], "proofread": 0, "accepted": 0})
            d["proofread"] += row["proofread"]
            d["accepted"] += row["accepted"]
    board = rank_rows(list(combined.values()))
    is_adm = is_central_admin(h, user)
    return jsonify({
        "central": {
            **central_brief(h, now), "description": h.description or "",
            "announcement_en": h.announcement_en or "", "announcement_bn": h.announcement_bn or "",
            "proofread_points": h.proofread_points, "validate_points": h.validate_points or 0,
            "custom_points_policy": h.custom_points_policy or "project", "bonus_policy": h.bonus_policy or "project",
            "review_policy": h.review_policy or "project",
            "submission_policy": h.submission_policy or "project",
            # leaderboard columns: Accepted only when some project reviews; Validated when it earns points
            "review_enabled": any(c.is_review_enabled for c in h.contests),
            "validation_enabled": bool(h.validate_points and h.validate_points > 0),
            "start_time": h.start_time.strftime(DT_FMT_IN) if h.start_time else "",
            "end_time": h.end_time.strftime(DT_FMT_IN) if h.end_time else "",
            "admins": h.admins or "", "admins_list": split_users(h.admins), "created_by": h.created_by,
            "is_admin": is_adm,
            "can_approve": can_approve_central(h, user) if h.approval_status in ('pending', 'rejected') and user else False,
            "delete_request": delete_request_info(h) if is_adm else None,   # the reason is for the admins only
            "can_request_delete": is_listed_admin(h, user), "can_delete": can_delete(h, user),
        },
        "projects": projects,
        "leaderboard": board,
        "stats": {"participants": len(board), "listed": totals["listed"], "accepted": totals["accepted"],
                  "reverted": totals.get("reverted", 0),
                  "books": totals["books"], "projects": len(projects), "total_pages": totals["total_pages"],
                  "pending": totals["pending"], "reviewed": totals["reviewed"], "review_enabled": any_review,
                  "daily": sorted(daily.values(), key=lambda x: x["date"])},
    })


application = app

if __name__ == "__main__":
    app.run(debug=False, port=5000)
