import logging
from datetime import datetime, timezone
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Engine

db = SQLAlchemy()


def utcnow() -> datetime:
    """Naive UTC 'now' (what the DB columns store); replaces the deprecated datetime.utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

# MariaDB/ToolsDB: always utf8mb4 (Bangla and every other script) with a binary collation, so
# text comparisons behave exactly like SQLite. The default *_ci collations are case- AND
# accent-insensitive: "José" and "Jose" would be merged into one leaderboard entry.
MYSQL_TABLE_ARGS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_bin", "mysql_engine": "InnoDB"}


class Hub(db.Model):
    """
    Central contest = central control panel. It owns the shared rules (dates, points, policies)
    and one child Contest per Wikisource project; project admins configure books etc. there.
    (Table keeps the old name 'hubs' for backward compatibility.)
    """
    __tablename__ = 'hubs'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(100), nullable=False, unique=True, index=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, default="")
    created_by = db.Column(db.String(100), nullable=False, default="")
    admins = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=utcnow)
    # --- v7: central control panel ---
    link = db.Column(db.String(500), default="")
    start_time = db.Column(db.DateTime, nullable=True)
    end_time = db.Column(db.DateTime, nullable=True)
    approval_status = db.Column(db.String(30), default='approved', index=True)
    approved_by = db.Column(db.String(100), nullable=True)
    proofread_points = db.Column(db.Integer, default=3)
    validate_points = db.Column(db.Integer, default=0)
    custom_points_policy = db.Column(db.String(10), default='project')   # yes | no | project
    bonus_policy = db.Column(db.String(10), default='project')           # yes | no | project
    review_policy = db.Column(db.String(10), default='project')          # yes (required) | no | project
    # --- v8 ---
    submission_policy = db.Column(db.String(10), default='project')      # auto | enroll | manual | project
    delete_requested_by = db.Column(db.String(100), nullable=True)
    delete_requested_at = db.Column(db.DateTime, nullable=True)
    delete_reason = db.Column(db.Text, default="")
    # --- v10: deleted contests wait in the trash for a week before they are really removed ---
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by = db.Column(db.String(100), nullable=True)
    # --- v10: notice board of the central contest (the Bangla one only for central contests with a bn project) ---
    announcement_en = db.Column(db.Text, default="")
    announcement_bn = db.Column(db.Text, default="")

    contests = db.relationship('Contest', backref='hub', lazy=True)


class Contest(db.Model):
    __tablename__ = 'contests'
    # ids are never used again: the audit log of a removed contest must not turn up in a new one (as on MariaDB)
    __table_args__ = {**MYSQL_TABLE_ARGS, "sqlite_autoincrement": True}
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(100), nullable=False, unique=True, index=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, default="")
    wiki_domain = db.Column(db.String(100), nullable=False, default="bn.wikisource.org")
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime, nullable=False)
    proofread_points = db.Column(db.Integer, default=3)
    validate_points = db.Column(db.Integer, default=1)
    max_bonus_points = db.Column(db.Integer, default=0)
    jury_mode = db.Column(db.String(30), default='accept_reject')
    jury_gets_points = db.Column(db.Boolean, default=False)
    reject_action = db.Column(db.String(30), default='hold_batch')
    created_by = db.Column(db.String(100), nullable=False, default="")
    admins = db.Column(db.Text, default="")
    juries = db.Column(db.Text, default="")
    excluded_users = db.Column(db.Text, default="")
    review_conflicts = db.Column(db.Text, default="")     # conflicts of interest, one "Reviewer > User, User" per line
    approval_status = db.Column(db.String(30), default='pending', index=True)
    approved_by = db.Column(db.String(100), nullable=True)
    last_synced_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    # --- v6 ---
    review_enabled = db.Column(db.Boolean, default=True)
    bulk_review_enabled = db.Column(db.Boolean, default=False)
    announcement_en = db.Column(db.Text, default="")
    announcement_bn = db.Column(db.Text, default="")
    last_backup_at = db.Column(db.DateTime, nullable=True)
    sync_started_at = db.Column(db.DateTime, nullable=True)
    hub_id = db.Column(db.Integer, db.ForeignKey('hubs.id', ondelete='SET NULL'), nullable=True, index=True)
    # --- v7 ---
    allow_custom_points = db.Column(db.Boolean, default=True)
    review_assignment = db.Column(db.String(10), default='open')   # open | equal
    delete_requested_by = db.Column(db.String(100), nullable=True)
    delete_requested_at = db.Column(db.DateTime, nullable=True)
    delete_reason = db.Column(db.Text, default="")
    # --- v12: closed = results are final; nothing (sync, reviews, settings) changes them ---
    closed_at = db.Column(db.DateTime, nullable=True)
    closed_by = db.Column(db.String(100), nullable=True)
    # Version of the counting rules the stored page decisions were made with (app.RULES_VERSION).
    # When the rules change, every page of an open contest is checked again once.
    rules_version = db.Column(db.Integer, nullable=True)
    # --- v8: how eligible pages enter the contest ---
    #   auto   = every eligible page is listed automatically (original behaviour)
    #   enroll = semi-automatic: only pages of participants who enrolled are listed automatically
    #   manual = participants pick and submit their eligible pages themselves
    submission_mode = db.Column(db.String(10), default='auto')
    link = db.Column(db.String(500), default="")   # optional contest page on the wiki (title links to it)
    # --- v10: trash (see Hub.deleted_at) ---
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by = db.Column(db.String(100), nullable=True)
    # leaderboard design chosen by a tool admin for this contest; empty = the tool-wide one (ToolSetting)
    lb_phone = db.Column(db.String(20), nullable=True)
    lb_desktop = db.Column(db.String(20), nullable=True)
    look = db.Column(db.Text, nullable=True)      # JSON {device: {setting: value}}: the other appearance settings of this contest

    books = db.relationship('IndexBook', backref='contest', cascade="all, delete-orphan", lazy=True)
    pages = db.relationship('ContestPage', backref='contest', cascade="all, delete-orphan", lazy=True)
    enrollments = db.relationship('Enrollment', backref='contest', cascade="all, delete-orphan", lazy=True)

    @property
    def lang_code(self):
        parts = (self.wiki_domain or "bn.wikisource.org").split(".")
        if parts[0] in ("wikisource", "www"):
            return "mul"
        return parts[0]

    @property
    def is_review_enabled(self):
        return self.review_enabled is not False


class IndexBook(db.Model):
    __tablename__ = 'index_books'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.Integer, primary_key=True)
    contest_id = db.Column(db.Integer, db.ForeignKey('contests.id', ondelete='CASCADE'), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    base_name = db.Column(db.String(255), nullable=False)
    # {page number: revision id} of pages read last time that earn nothing in this contest (they have no
    # row of their own), so their whole history is not read again until they are edited
    skipped_revs = db.Column(db.Text, nullable=True)
    total_pages = db.Column(db.Integer, default=0)
    custom_points = db.Column(db.Integer, nullable=True)
    excluded_pages = db.Column(db.Text, default="")
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    # --- v6: optional per-book window (falls back to contest window) ---
    start_time = db.Column(db.DateTime, nullable=True)
    end_time = db.Column(db.DateTime, nullable=True)
    # --- v9: books are synced oldest first, so a sync that runs out of time continues where it stopped ---
    last_synced_at = db.Column(db.DateTime, nullable=True)

    pages = db.relationship('ContestPage', backref='book', cascade="all, delete-orphan", lazy=True)

    def window(self, contest):
        """The book's own dates, kept inside the contest's: when the contest end moves before a
        book's own end, the contest end wins."""
        start = max(self.start_time, contest.start_time) if self.start_time else contest.start_time
        end = min(self.end_time, contest.end_time) if self.end_time else contest.end_time
        return start, end


@event.listens_for(Engine, "connect")
def _sqlite_lower(dbapi_connection, _record):
    """SQLite's own lower() knows only A-Z; MariaDB's (utf8mb4) knows every script. Same results on both."""
    if type(dbapi_connection).__module__.startswith("sqlite3"):
        dbapi_connection.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)


class ContestPage(db.Model):
    __tablename__ = 'contest_pages'
    __table_args__ = (
        db.Index('ix_cp_contest_status', 'contest_id', 'review_status'),
        # one row per page of a book: two syncs running at once can never record a page twice
        db.Index('uq_cp_book_page', 'book_id', 'page_number', unique=True),
        db.Index('ix_cp_contest_proofreader', 'contest_id', 'proofreader'),
        MYSQL_TABLE_ARGS,
    )
    id = db.Column(db.Integer, primary_key=True)
    contest_id = db.Column(db.Integer, db.ForeignKey('contests.id', ondelete='CASCADE'), nullable=False, index=True)
    book_id = db.Column(db.Integer, db.ForeignKey('index_books.id', ondelete='CASCADE'), nullable=False, index=True)
    page_number = db.Column(db.Integer, nullable=False, index=True)
    page_title = db.Column(db.String(255), nullable=False)
    wiki_level = db.Column(db.Integer, default=1)
    proofreader = db.Column(db.String(100), nullable=True, index=True)
    validator = db.Column(db.String(100), nullable=True, index=True)
    proofread_rev_id = db.Column(db.BigInteger, nullable=True)
    proofread_time = db.Column(db.DateTime, nullable=True)
    review_status = db.Column(db.String(30), default='unproofread', index=True)
    reviewed_by = db.Column(db.String(100), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    base_points = db.Column(db.Integer, default=0)
    bonus_points = db.Column(db.Integer, default=0)
    jury_note = db.Column(db.String(500), nullable=True)
    locked_by_jury = db.Column(db.String(100), nullable=True)
    jury_lock_expires = db.Column(db.DateTime, nullable=True)
    reserved_by_user = db.Column(db.String(100), nullable=True)
    user_lock_expires = db.Column(db.DateTime, nullable=True)
    # --- v6: incremental sync ---
    last_rev_id = db.Column(db.BigInteger, nullable=True)
    # --- v7: equal review distribution ---
    assigned_to = db.Column(db.String(100), nullable=True, index=True)
    # --- v8: a listed page that stopped qualifying is kept as 'reverted' (never deleted) ---
    reverted_from = db.Column(db.String(30), nullable=True)     # status it had before
    revert_reason = db.Column(db.String(30), nullable=True)     # not_proofread | ineligible | excluded
    reverted_at = db.Column(db.DateTime, nullable=True)
    # --- v11: proofread again after it was reopened (set below Proofread) during the contest ---
    credit_note = db.Column(db.String(20), nullable=True)       # reopened | takeover | restored
    prev_proofreader = db.Column(db.String(100), nullable=True) # the other proofreader involved
    reopened_by = db.Column(db.String(100), nullable=True)      # who set it below Proofread
    # A page someone reopened and proofread again themself is held ('held') for the admins/reviewers:
    # credit_dispute = JSON {"key", "first": {user, rev, time} | null, "second": {...}},
    # credit_decision = 'first' | 'second' | 'none' once decided (kept while the dispute is the same).
    credit_dispute = db.Column(db.Text, nullable=True)
    credit_decision = db.Column(db.String(10), nullable=True)
    # True = the validation was saved from the review screen of this tool; False = made on the wiki itself;
    # None = recorded before this was stored (then a validator who also reviewed the page counts as in-tool)
    validated_in_tool = db.Column(db.Boolean, nullable=True)
    # who that was; kept while the validation does not count (dates moved, page excluded), so that it returns as what it was
    tool_validator = db.Column(db.String(100), nullable=True)
    # --- v10: the proofreader was told on their talk page that this page needs a fix / was not accepted ---
    notified_at = db.Column(db.DateTime, nullable=True)

    def counts_as_accepted(self, contest):
        if self.review_status == 'accepted':
            return True
        return (not contest.is_review_enabled) and self.review_status == 'pending_review'

    @property
    def total_points(self):
        if self.review_status == 'accepted':
            return self.base_points + self.bonus_points
        return 0


class AuditLog(db.Model):
    """Append-only action history. Rows can never be updated or deleted through the ORM."""
    __tablename__ = 'audit_logs'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.Integer, primary_key=True)
    contest_id = db.Column(db.Integer, nullable=True, index=True)   # no FK: log survives contest deletion
    username = db.Column(db.String(100), nullable=False, default="")
    action = db.Column(db.String(60), nullable=False, index=True)
    target = db.Column(db.String(255), default="")
    old_value = db.Column(db.Text, default="")
    new_value = db.Column(db.Text, default="")
    details = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=utcnow, index=True)


@event.listens_for(AuditLog, 'before_update')
def _audit_no_update(mapper, connection, target):
    raise RuntimeError("Audit log is append-only")


@event.listens_for(AuditLog, 'before_delete')
def _audit_no_delete(mapper, connection, target):
    raise RuntimeError("Audit log is append-only")


class SlugAlias(db.Model):
    """Old slugs keep working after a contest's slug is changed (they redirect to the new one)."""
    __tablename__ = 'slug_aliases'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.Integer, primary_key=True)
    old_slug = db.Column(db.String(100), nullable=False, unique=True, index=True)
    contest_id = db.Column(db.Integer, db.ForeignKey('contests.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class Enrollment(db.Model):
    """Semi-automatic submission: participants who registered for a contest."""
    __tablename__ = 'enrollments'
    __table_args__ = (
        db.UniqueConstraint('contest_id', 'username', name='uq_enrollment_user'),
        MYSQL_TABLE_ARGS,
    )
    id = db.Column(db.Integer, primary_key=True)
    contest_id = db.Column(db.Integer, db.ForeignKey('contests.id', ondelete='CASCADE'), nullable=False, index=True)
    username = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)


class ToolAdmin(db.Model):
    """Tool administrators added from the UI (in addition to PROOFSOURCE_SUPER_ADMINS)."""
    __tablename__ = 'tool_admins'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), nullable=False, unique=True)
    added_by = db.Column(db.String(100), nullable=False, default="")
    created_at = db.Column(db.DateTime, default=utcnow)


class ToolSetting(db.Model):
    """Tool-wide settings changed from the UI by tool admins (key -> value)."""
    __tablename__ = 'tool_settings'
    __table_args__ = MYSQL_TABLE_ARGS
    name = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text, default="")
    updated_by = db.Column(db.String(100), nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class UserRename(db.Model):
    """An account renamed on a wiki (Special:Log/renameuser, or seen as the same revision under a new
    name). Applied to every stored name of the wiki's contests so the person keeps one identity."""
    __tablename__ = 'user_renames'
    __table_args__ = (
        db.Index('ix_user_renames_wiki_old', 'wiki_domain', 'old_name'),
        MYSQL_TABLE_ARGS,
    )
    id = db.Column(db.Integer, primary_key=True)
    wiki_domain = db.Column(db.String(100), nullable=False, index=True)
    old_name = db.Column(db.String(100), nullable=False)
    new_name = db.Column(db.String(100), nullable=False)
    renamed_at = db.Column(db.DateTime, nullable=False)
    log_id = db.Column(db.BigInteger, nullable=True)        # renameuser log entry; None when inferred
    source = db.Column(db.String(20), nullable=False, default="log")   # log | revision
    created_at = db.Column(db.DateTime, default=utcnow)


class RenameScan(db.Model):
    """How far each wiki's rename log has been read (the log is read incrementally)."""
    __tablename__ = 'rename_scans'
    __table_args__ = MYSQL_TABLE_ARGS
    wiki_domain = db.Column(db.String(100), primary_key=True)
    scanned_until = db.Column(db.DateTime, nullable=True)
    checked_at = db.Column(db.DateTime, nullable=True)


class OAuthLogin(db.Model):
    """OAuth 2.0 tokens are stored server-side (they are too long for a cookie)."""
    __tablename__ = 'oauth_logins'
    __table_args__ = MYSQL_TABLE_ARGS
    id = db.Column(db.String(64), primary_key=True)
    username = db.Column(db.String(255), nullable=False, index=True)
    access_token = db.Column(db.Text, nullable=False)
    refresh_token = db.Column(db.Text, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)


# Which of two rows for the same page survives the clean-up: the one that carries a decision.
_STATUS_RANK = {"accepted": 6, "rejected": 5, "needs_fix": 5, "pending_review": 4, "reverted": 3, "eligible": 2, "unproofread": 1}


def dedupe_contest_pages(conn) -> int:
    """Removes duplicate (book, page number) rows left by older versions, keeping the row with the
    most advanced review state (then the oldest). Returns how many rows were removed."""
    removed = 0
    dups = conn.execute(text("SELECT book_id, page_number FROM contest_pages "
                             "GROUP BY book_id, page_number HAVING COUNT(*) > 1")).fetchall()
    for book_id, number in dups:
        rows = conn.execute(text("SELECT id, review_status, reviewed_at FROM contest_pages "
                                 "WHERE book_id = :b AND page_number = :n"), {"b": book_id, "n": number}).fetchall()
        keep = max(rows, key=lambda r: (_STATUS_RANK.get(r[1], 0), r[2] is not None, -r[0]))
        for r in rows:
            if r[0] != keep[0]:
                conn.execute(text("DELETE FROM contest_pages WHERE id = :i"), {"i": r[0]})
                removed += 1
    if removed:
        logging.getLogger("proofsource").warning("removed %s duplicate page rows before adding the unique index", removed)
    return removed


def migrate_schema():
    """
    Backward-compatible migration: create new tables, then ADD any missing columns /
    indexes to existing tables. Never drops or rewrites existing data.
    """
    db.create_all()
    engine = db.engine
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in db.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing_cols = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing_cols:
                    continue
                col_type = col.type.compile(dialect=engine.dialect)
                default_sql = ""
                if col.default is not None and getattr(col.default, "is_scalar", False):
                    val = col.default.arg
                    if isinstance(val, bool):
                        default_sql = f" DEFAULT {1 if val else 0}"
                    elif isinstance(val, (int, float)):
                        default_sql = f" DEFAULT {val}"
                    elif isinstance(val, str) and engine.dialect.name == "sqlite":
                        default_sql = " DEFAULT ''"
                try:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col_type}{default_sql}'))
                except Exception:
                    # another worker that started at the same moment may have added it just now
                    if col.name not in {c["name"] for c in inspect(engine).get_columns(table.name)}:
                        raise
            existing_idx = {i["name"] for i in insp.get_indexes(table.name)}
            for idx in table.indexes:
                if idx.name and idx.name not in existing_idx:
                    try:
                        if idx.name == "uq_cp_book_page":
                            dedupe_contest_pages(conn)
                        idx.create(conn)
                    except Exception:
                        logging.getLogger("proofsource").exception("could not create index %s", idx.name)
