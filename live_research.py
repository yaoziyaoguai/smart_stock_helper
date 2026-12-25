"""历史研究库定位与状态查询。"""
from contextlib import closing
from pathlib import Path

import db_backend
import research_history


def research_path(account_db):
    if db_backend.is_postgres_conn(account_db):
        return account_db.dsn
    filename = account_db.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()[0]
    return Path(filename).with_name("research.sqlite3") if filename else None


def has_research_store(target) -> bool:
    if target is None:
        return False
    if db_backend.is_postgres_target(target):
        with closing(research_history.open_research(target)) as db:
            return db_backend.has_table(db, "span")
    return Path(target).is_file()


def status(path):
    if not has_research_store(path):
        return {"status": "missing", "start": None, "end": None, "revision": None}
    with closing(research_history.open_research(path)) as db:
        return research_history.coverage(db)
