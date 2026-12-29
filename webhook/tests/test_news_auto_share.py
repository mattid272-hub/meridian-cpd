"""NEWS_MEMBERS_AUTO: off by default; on, a new item that passes the member rule is stored
already shown to members, one the rule keeps out is stored unshared, and if the member
columns are missing the item is still stored (unshared)."""
import os, sys
from datetime import datetime, timezone
os.environ.setdefault("NEWS_SCHEDULER", "off")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import news


class _T:
    def __init__(s, db): s.db, s.row = db, None
    def select(s, *a, **k): return s
    def eq(s, *a): return s
    def limit(s, *a): return s
    def insert(s, row): s.row = row; return s
    def execute(s):
        if s.row is None:
            return type("R", (), {"data": []})()
        if s.db.no_column and "member_visible" in s.row:
            raise RuntimeError("column news_items.member_visible does not exist")
        s.db.rows.append(s.row)
        return type("R", (), {"data": [s.row]})()
class _DB:
    def __init__(s, no_column=False): s.rows, s.no_column = [], no_column
    def table(s, name): return _T(s)

GOV = next(x for x in news.SOURCES if x.get("members") is True)
OTHER = next(x for x in news.SOURCES if not x.get("members") and x["kind"] == "feed")
PAST = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _add(db, src, title):
    return news._store(db, src, title, title, "https://www.gov.uk/x", PAST, "", [])


def test_auto_share(monkeypatch):
    monkeypatch.delenv("NEWS_MEMBERS_AUTO", raising=False)
    db = _DB(); assert _add(db, GOV, "Warm Homes Plan update")
    assert "member_visible" not in db.rows[0]                      # off by default

    monkeypatch.setenv("NEWS_MEMBERS_AUTO", "on")
    db = _DB(); _add(db, GOV, "Warm Homes Plan update")
    assert db.rows[0]["member_visible"] is True and db.rows[0]["member_approved_at"]

    db = _DB(); _add(db, GOV, "New accreditation scheme rules")    # the rule keeps it out
    assert "member_visible" not in db.rows[0]
    db = _DB(); _add(db, OTHER, "Warm Homes Plan update")           # not a cleared source
    assert "member_visible" not in db.rows[0]

    db = _DB(no_column=True); assert _add(db, GOV, "Warm Homes Plan update")
    assert len(db.rows) == 1 and "member_visible" not in db.rows[0]  # still stored
