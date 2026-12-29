#!/usr/bin/env python3
"""
ProofSource maintenance commands (run from the repository root, inside the tool's venv).

  python3 manage.py check-db
      Show which database is configured and how many rows each table has.

  python3 manage.py copy-db --from SOURCE [--to URL] [--force]
      Copy every table into the configured database (or --to URL), creating the schema first.
      SOURCE may be an SQLAlchemy URL, a path to an SQLite file, or a snapshot dump
      (db-*.json.gz written by the automatic MariaDB snapshots). OAuth logins are not copied:
      users simply log in again. Refuses to write into a non-empty database unless --force.

      Typical move from SQLite to ToolsDB on Toolforge:
        toolforge envvars create TOOLSDB_DATABASE proofsource
        python3 manage.py copy-db --from ~/www/python/src/instance/proofsource_v5.db

  python3 manage.py snapshot [--reason NAME]
      Write a whole-database snapshot to the backup folder now (suitable for a scheduled job:
      toolforge jobs run --schedule "17 */12 * * *" --command "..." snapshot).

  python3 manage.py check-i18n
      Check translations/*.json: same keys in every language, same {placeholders}, every key the page
      uses exists, every error code the server can send has a message. Needs no database.

  python3 manage.py sync [--stale-minutes N] [--all]
      Sync every approved, running contest with its wiki, with no time limit (the web pages only
      sync in short slices). Run it from a scheduled job so the leaderboards stay fresh even when
      nobody has a contest open:
        toolforge jobs run proofsource-sync --image python3.11 --schedule "*/15 * * * *" \
          --command "cd ~/www/python/src && ~/www/python/venv/bin/python manage.py sync"
      --stale-minutes: skip contests synced more recently than this (default 10).
      --all: also contests that ended up to 2 days ago (late edits, final results).
"""
import argparse
import gzip
import json
import os
import sys
from datetime import datetime

from sqlalchemy import Boolean, DateTime, create_engine, func, inspect, select

import db_config
from models import db, utcnow

SKIP_TABLES = {"oauth_logins"}


def _engine(url: str):
    return create_engine(url, **db_config.engine_options(url))


def _source_url(src: str) -> str:
    if "://" in src:
        return _app_url(src)
    return "sqlite:///" + os.path.abspath(os.path.expanduser(src))


def _app_url(url: str) -> str:
    """The database the web app uses for this URL: Flask looks for a relative SQLite file in instance/."""
    if not url.startswith("sqlite:///"):
        return url
    path = url[len("sqlite:///"):]
    if not path or path.startswith(":memory:") or os.path.isabs(path):
        return url
    return "sqlite:///" + os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance", path)


def _check_source(url: str):
    """Opening a missing SQLite file would create an empty one and "copy" nothing."""
    path = url[len("sqlite:///"):] if url.startswith("sqlite:///") else ""
    if path and not path.startswith(":memory:") and not os.path.isfile(path):
        raise SystemExit(f"No such database file: {path}")


def _counts(engine) -> dict:
    insp = inspect(engine)
    out = {}
    with engine.connect() as conn:
        for t in db.metadata.sorted_tables:
            if insp.has_table(t.name):
                out[t.name] = conn.execute(select(func.count()).select_from(t)).scalar()
    return out


def _coerce(table, row: dict) -> dict:
    """JSON dumps carry datetimes as ISO strings; turn them back into Python values."""
    out = {}
    for k, v in row.items():
        if k not in table.c:
            continue
        col_type = table.c[k].type
        if v is not None and isinstance(col_type, DateTime) and isinstance(v, str):
            v = datetime.fromisoformat(v.replace("Z", ""))
        elif v is not None and isinstance(col_type, Boolean):
            v = bool(v)
        out[k] = v
    return out


def _rows_from_engine(src_engine, table):
    insp = inspect(src_engine)
    if not insp.has_table(table.name):
        return
    have = {c["name"] for c in insp.get_columns(table.name)}
    cols = [c for c in table.columns if c.name in have]   # older databases may lack new columns
    pk = [c for c in table.primary_key.columns if c.name in have]
    q = select(*cols)
    if pk:
        q = q.order_by(*pk)
    with src_engine.connect() as conn:
        for r in conn.execute(q).mappings():
            yield dict(r)


def _rows_from_dump(dump: dict, table):
    for r in dump.get("tables", {}).get(table.name, []):
        yield _coerce(table, r)


def copy_db(source: str, target_url: str, force: bool = False) -> dict:
    if not source.endswith((".json.gz", ".json")):
        _check_source(_source_url(source))
    target = _engine(target_url)
    db.metadata.create_all(target)
    existing = {k: v for k, v in _counts(target).items() if v and k not in SKIP_TABLES}
    if existing and not force:
        raise SystemExit(f"Target database is not empty ({existing}). "
                         "--force copies all the same, but only works when no table has rows on both sides.")

    dump, src_engine = None, None
    if source.endswith(".json.gz") or source.endswith(".json"):
        opener = gzip.open if source.endswith(".gz") else open
        with opener(os.path.expanduser(source), "rt", encoding="utf-8") as f:
            dump = json.load(f)
        if dump.get("format") != "proofsource-db-dump":
            raise SystemExit("Not a ProofSource database dump.")
    else:
        src_engine = _engine(_source_url(source))

    copied, seen_ids, orphans = {}, {}, {}
    with target.begin() as conn:
        for table in db.metadata.sorted_tables:     # parents before children (foreign keys)
            if table.name in SKIP_TABLES:
                continue
            rows = _rows_from_dump(dump, table) if dump is not None else _rows_from_engine(src_engine, table)
            # SQLite never enforced foreign keys, so old data can hold rows whose parent is gone
            # (e.g. slug aliases of a deleted contest). MariaDB would refuse them: skip and report.
            fks = [(fk.parent.name, fk.column.table.name) for fk in table.foreign_keys]
            ids = seen_ids.setdefault(table.name, set())
            batch, n = [], 0
            for row in rows:
                if any(row.get(col) is not None and row.get(col) not in seen_ids.get(parent, ()) for col, parent in fks):
                    orphans[table.name] = orphans.get(table.name, 0) + 1
                    continue
                if "id" in row:
                    ids.add(row["id"])
                batch.append(row)
                if len(batch) >= 1000:
                    conn.execute(table.insert(), batch)
                    n += len(batch)
                    batch = []
            if batch:
                conn.execute(table.insert(), batch)
                n += len(batch)
            copied[table.name] = n
    for k, v in orphans.items():
        copied[f"{k} (orphans skipped)"] = v
    return copied


def sync_to_the_end(web, c) -> dict:
    """Runs a contest's sync to its end in slices shorter than the sync lock's life, taking the lock anew for
    each: one long run would outlive its lock, and a sync started from the website would then record the same
    pages a second time."""
    import time
    res = {}
    for _ in range(200):
        res = web.sync_contest_books(c, deadline=time.monotonic() + web.SYNC_LOCK_SECONDS / 2)
        if not res.get("partial") or c.closed_at:
            break
    return res


def cmd_sync(stale_minutes: int = 10, include_ended: bool = False) -> int:
    from datetime import timedelta
    import app as web
    from models import Contest, migrate_schema
    failed = 0
    with web.app.app_context():
        migrate_schema()
        now = utcnow()
        # past the end too: pages proofread in the last minutes of a contest are found, and in manual
        # mode they must be found within the 24 h in which they can still be submitted
        grace = timedelta(days=2) if include_ended else web.SUBMIT_GRACE + timedelta(hours=1)
        # renamed accounts, for every wiki with a contest (ended ones included: only names change)
        for (domain,) in web.db.session.query(Contest.wiki_domain).filter(Contest.deleted_at.is_(None)).distinct():
            try:
                n = web.sync_user_renames(domain)
                if n:
                    print(f"{domain}: {n} renamed account(s) applied")
            except Exception as e:
                web.db.session.rollback()
                print(f"{domain}: reading the rename log FAILED {e!r}")
        contests = Contest.query.filter(Contest.deleted_at.is_(None), Contest.approval_status == "approved", Contest.start_time <= now,
                                        Contest.end_time >= now - grace).order_by(Contest.id).all()
        for c in contests:
            if c.last_synced_at and (now - c.last_synced_at) < timedelta(minutes=stale_minutes):
                print(f"contest {c.id} ({c.slug}): fresh, skipped")
                continue
            try:
                res = sync_to_the_end(web, c)
                print(f"contest {c.id} ({c.slug}): {res}")
            except Exception as e:                     # one broken contest must not stop the others
                web.db.session.rollback()
                failed += 1
                print(f"contest {c.id} ({c.slug}): FAILED {e!r}")
    return 1 if failed else 0


def cmd_rescan(contest_ids: list) -> int:
    """Re-check every page of the given contests against the current counting rules (normally pages
    whose latest revision is unchanged are skipped). Use after a rule change, e.g. for ended contests."""
    from datetime import timedelta
    import app as web
    from models import Contest, migrate_schema
    failed = 0
    with web.app.app_context():
        migrate_schema()
        for cid in contest_ids:
            c = web.db.session.get(Contest, cid)
            if not c or c.deleted_at:
                print(f"contest {cid}: not found")
                failed += 1
                continue
            if c.closed_at:
                print(f"contest {c.id} ({c.slug}): closed by {c.closed_by}, skipped (reopen it first)")
                continue
            if c.sync_started_at and utcnow() - c.sync_started_at < timedelta(seconds=web.SYNC_LOCK_SECONDS):
                # never break a running sync's lock: two syncs at once would record the same pages twice
                print(f"contest {c.id} ({c.slug}): a sync is running, skipped (try again in a few minutes)")
                failed += 1
                continue
            web.forget_page_revs(contest_id=c.id)
            web.db.session.commit()
            try:
                res = sync_to_the_end(web, c)        # every page is read again: their revisions were forgotten above
                print(f"contest {c.id} ({c.slug}): {res}")
            except Exception as e:
                web.db.session.rollback()
                failed += 1
                print(f"contest {c.id} ({c.slug}): FAILED {e!r}")
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="ProofSource maintenance")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-db")
    cp = sub.add_parser("copy-db")
    cp.add_argument("--from", dest="source", required=True)
    cp.add_argument("--to", dest="target", default=None)
    cp.add_argument("--force", action="store_true")
    sp = sub.add_parser("snapshot")
    sp.add_argument("--reason", default="manual")
    sy = sub.add_parser("sync")
    sy.add_argument("--stale-minutes", type=int, default=10)
    sy.add_argument("--all", action="store_true")
    rs = sub.add_parser("rescan", help="re-check all pages of these contests with the current rules")
    rs.add_argument("contest_ids", type=int, nargs="+")
    sub.add_parser("check-i18n")
    args = ap.parse_args(argv)

    if args.cmd == "check-i18n":            # needs no database
        import i18n_tools
        found = i18n_tools.problems()
        for line in found:
            print(" ", line)
        print(f"{len(found)} problem(s) in translations/*.json" if found else "translations are consistent")
        return 1 if found else 0

    url = _app_url(db_config.resolve_database_url())
    if args.cmd == "check-db":
        engine = _engine(url)
        print("database:", db_config.redact(url), f"({engine.dialect.name})")
        for k, v in _counts(engine).items():
            print(f"  {k:15s} {v}")
        return 0
    if args.cmd == "copy-db":
        target_url = _app_url(args.target) if args.target else url
        print("copying", db_config.redact(_source_url(args.source)) if "://" in args.source or not args.source.endswith(".gz")
              else args.source, "->", db_config.redact(target_url))
        for k, v in copy_db(args.source, target_url, args.force).items():
            print(f"  {k:15s} {v} rows")
        print("done. OAuth logins were not copied: users log in again once.")
        return 0
    if args.cmd == "sync":
        return cmd_sync(args.stale_minutes, args.all)
    if args.cmd == "rescan":
        return cmd_rescan(args.contest_ids)
    if args.cmd == "snapshot":
        import backup_engine
        res = backup_engine.snapshot_database(_engine(url), args.reason)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
