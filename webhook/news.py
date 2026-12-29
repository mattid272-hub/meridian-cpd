"""News and insights for the admin sidebar.

Every few hours the web process checks a short list of sources and stores anything new in
the news_items table:

- feeds (RSS or Atom): each new entry becomes an item. Feeds from the assessment schemes
  are kept whole; government feeds are broad, so only entries that mention one of the
  subject topics in TOPICS are kept (a mention of Scotland or Ireland alone is not enough).
- watched pages (no feed): the page's main text is hashed; when it changes, one
  "Page updated" item is stored, at most once a week per page so a page that changes on
  every load cannot flood the list.

Nothing here sends anything anywhere. NEWS_SCHEDULER=off stops the checks without a
deploy; Admin → News → Check now runs one by hand. Each source's last result is kept in
news_sources so a broken feed shows up in Admin rather than failing silently.
"""
import asyncio
import hashlib
import html
import os
import random
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import httpx

USER_AGENT = "MeridianCPD-news/1.0 (+https://meridiancpd.co.uk)"
TIMEOUT = 20.0
DEFAULT_INTERVAL_HOURS = 3
PAGE_ITEM_GAP = timedelta(days=7)      # at most one "page updated" item per page per week
SUMMARY_CHARS = 280

# kind: "feed" or "page". filter: keep only entries that match a topic (broad feeds).
# members: True lets a source's items reach My CPD once an admin switches them on. Every
# other source (schemes, lodging-software companies, watched pages) never reaches members.
SOURCES = [
    {"id": "desnz", "members": True, "name": "DESNZ (GOV.UK)", "kind": "feed", "filter": True,
     "url": "https://www.gov.uk/government/organisations/department-for-energy-security-and-net-zero.atom"},
    {"id": "mhclg", "members": True, "name": "MHCLG (GOV.UK)", "kind": "feed", "filter": True,
     "url": "https://www.gov.uk/government/organisations/ministry-of-housing-communities-local-government.atom"},
    {"id": "ofgem", "members": True, "name": "Ofgem (GOV.UK)", "kind": "feed", "filter": True,
     "url": "https://www.gov.uk/government/organisations/ofgem.atom"},
    {"id": "elmhurst", "name": "Elmhurst Energy", "kind": "feed", "filter": False,
     "url": "https://www.elmhurstenergy.co.uk/feed/"},
    {"id": "ecmk", "name": "ECMK", "kind": "feed", "filter": False,
     "url": "https://www.ecmk.co.uk/feed/"},
    {"id": "quidos", "name": "Quidos", "kind": "feed", "filter": False,
     "url": "https://www.quidos.co.uk/feed/"},
    {"id": "gov-sap-hem", "name": "GOV.UK: SAP and the Home Energy Model", "kind": "page",
     "url": "https://www.gov.uk/guidance/standard-assessment-procedure"},
    {"id": "bre-sap10", "name": "BRE: SAP 10 and RdSAP 10 documents", "kind": "page",
     "url": "https://bregroup.com/expertise/energy/sap/sap-10"},
    {"id": "trustmark-news", "name": "TrustMark news", "kind": "page",
     "url": "https://www.trustmark.org.uk/news"},
    {"id": "scot-epc-reform", "name": "gov.scot: EPC reform updates", "kind": "page",
     "url": "https://www.gov.scot/publications/energy-performance-certificate-reform-updates/"},
    {"id": "seai-deap", "name": "SEAI: DEAP software and methodology", "kind": "page",
     "url": "https://www.seai.ie/ber/support-for-ber-assessors/deap"},
]

# Topic tags. A broad feed's entry is kept only if it matches at least one.
TOPICS = [
    ("HEM", r"\bhome energy model\b|\bHEM\b"),
    ("RdSAP", r"\brd ?sap\b|\bsap 10\b|\bstandard assessment procedure\b"),
    ("EPC", r"\benergy performance certificate|\bEPCs?\b|\benergy performance of buildings\b"),
    ("MEES", r"\bminimum energy efficiency\b|\bMEES\b|\bprivate rented\b|\brenters'? rights\b"),
    ("Retrofit", r"\bPAS ?2035\b|\bretrofit\b|\bTrustMark\b"),
    ("Schemes", r"\bECO4?\b|\bgreat british insulation\b|\bGBIS\b|\bwarm homes\b|\bboiler upgrade\b|\benergy company obligation\b"),
    ("Heat pumps", r"\bheat pumps?\b"),
    # Only the energy parts of the building regulations (L, F, O and the Future Homes and
    # Buildings Standards); a GOV.UK notice about fire safety or EV chargers is not ours.
    ("Building regs", r"\bfuture (?:homes|buildings) standard\b|\bconservation of fuel and power\b"
                      r"|\b(?:approved document|part) [lfo]\b"),
    ("Damp", r"\bdamp\b|\bmould\b|\bawaab"),
    ("Scotland", r"\bscotland\b|\bscottish\b"),
    ("Ireland", r"\bSEAI\b|\bDEAP\b|\bBER\b|\bireland\b|\birish\b"),
    ("Efficiency", r"\benergy efficien|\binsulation\b|\bfuel poverty\b"),
]
_TOPIC_RES = [(name, re.compile(rx, re.I)) for name, rx in TOPICS]
# Place tags say where an item applies, not what it is about. A GOV.UK notice that merely
# mentions Scotland (a parking code that applies UK-wide, say) is not on topic, so a broad
# feed's entry needs at least one subject tag besides these.
PLACE_TAGS = {"Scotland", "Ireland"}


def on_topic(tags: list) -> bool:
    return any(t not in PLACE_TAGS for t in tags)


def tags_for(*texts: str) -> list:
    blob = " ".join(t for t in texts if t)
    return [name for name, rx in _TOPIC_RES if rx.search(blob)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def clean_text(s: str, limit: int | None = None) -> str:
    """HTML or entity-laden text to one plain line."""
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
    return s


def _parse_date(s: str | None):
    if not s:
        return None
    s = s.strip()
    try:
        return parsedate_to_datetime(s)                       # RSS: RFC 822
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))  # Atom: RFC 3339
    except ValueError:
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_feed(xml_text: str) -> list:
    """RSS 2.0 or Atom to [{title, url, published, summary}]. Unknown shapes give []."""
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError:
        return []
    entries = []
    if _local(root.tag) == "rss":
        for item in root.iter("item"):
            get = lambda name: (item.findtext(name) or "").strip()
            entries.append({"title": clean_text(get("title")), "url": get("link"),
                            "published": _parse_date(get("pubDate")),
                            "summary": clean_text(get("description"), SUMMARY_CHARS)})
    elif _local(root.tag) == "feed":
        for entry in [e for e in root if _local(e.tag) == "entry"]:
            fields = {_local(c.tag): c for c in entry}
            link = ""
            for c in entry:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "")
                    break
            summary = fields.get("summary") if "summary" in fields else fields.get("content")
            published = fields.get("published") if "published" in fields else fields.get("updated")
            entries.append({"title": clean_text("".join(fields["title"].itertext()) if "title" in fields else ""),
                            "url": link,
                            "published": _parse_date(published.text if published is not None else None),
                            "summary": clean_text("".join(summary.itertext()) if summary is not None else "", SUMMARY_CHARS)})
    return [e for e in entries if e["title"] and e["url"].startswith(("http://", "https://"))]


def page_fingerprint(html_text: str) -> tuple:
    """(title, sha256 of the page's main text, an 'updated' hint or '')."""
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    title = clean_text(m.group(1)) if m else ""
    main = re.search(r"<main\b.*?</main>", html_text, re.S | re.I)
    body = main.group(0) if main else html_text
    body = re.sub(r"<(nav|header|footer|aside|form)\b.*?</\1>", " ", body, flags=re.S | re.I)
    text = clean_text(body)
    hint = re.search(r"\b(?:Last updated|Updated|Published)\s*:?\s*(\d{1,2} [A-Z][a-z]+ \d{4})", text)
    return title, hashlib.sha256(text.encode("utf-8")).hexdigest(), (hint.group(0) if hint else "")


# ── Storage ───────────────────────────────────────────────────────────────────

def _state(db, source_id: str) -> dict | None:
    rows = db.table("news_sources").select("*").eq("source_id", source_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _save_state(db, source_id: str, fields: dict) -> None:
    if _state(db, source_id):
        db.table("news_sources").update(fields).eq("source_id", source_id).execute()
    else:
        db.table("news_sources").insert({"source_id": source_id, **fields}).execute()


def _exists(db, key: str) -> bool:
    return bool(db.table("news_items").select("id").eq("key", key).limit(1).execute().data)


def members_auto() -> bool:
    """NEWS_MEMBERS_AUTO=on: a new item that passes member_block_reason() goes to My CPD as it
    arrives, with no admin click. Off by default. Withdraw in Admin still takes one down."""
    return os.environ.get("NEWS_MEMBERS_AUTO", "off").strip().lower() == "on"


def _store(db, src: dict, key: str, title: str, url: str, published, summary: str, tags: list) -> bool:
    if _exists(db, key):
        return False
    row = {
        "key": key, "source": src["name"], "kind": src["kind"], "title": title[:300], "url": url,
        "published_at": _iso(published) or _iso(utcnow()), "summary": summary, "tags": tags,
        "dismissed": False,
    }
    if members_auto() and not member_block_reason(row):
        try:
            db.table("news_items").insert({**row, "member_visible": True,
                                           "member_approved_at": _iso(utcnow())}).execute()
            return True
        except Exception as e:      # the member columns are not there yet: store it unshared
            print(f"News: could not share a new item with members automatically ({type(e).__name__}); stored unshared")
    db.table("news_items").insert(row).execute()
    return True


# ── Checking ──────────────────────────────────────────────────────────────────

def ingest_feed(db, src: dict, body: str, now: datetime) -> int:
    added = 0
    for e in parse_feed(body):
        tags = tags_for(e["title"], e["summary"])
        if src.get("filter") and not on_topic(tags):
            continue
        if _store(db, src, e["url"], e["title"], e["url"], e["published"], e["summary"], tags):
            added += 1
    return added


def ingest_page(db, src: dict, body: str, now: datetime) -> int:
    title, digest, hint = page_fingerprint(body)
    state = _state(db, src["id"]) or {}
    previous = state.get("page_hash")
    fields = {"page_hash": digest, "page_title": title}
    added = 0
    if previous and previous != digest:
        last_item = _parse_date(state.get("last_item_at"))
        if not last_item or now - last_item >= PAGE_ITEM_GAP:
            summary = hint or "The page has changed since it was last checked."
            name = title or src["name"]
            if _store(db, src, f"{src['url']}#{digest[:16]}", f"Page updated: {name}", src["url"], now,
                       summary, tags_for(name, src["name"], summary)):
                added = 1
                fields["last_item_at"] = _iso(now)
    _save_state(db, src["id"], fields)
    return added


async def check_source(db, src: dict, http: httpx.AsyncClient, now: datetime) -> int:
    try:
        r = await http.get(src["url"])
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        added = ingest_feed(db, src, r.text, now) if src["kind"] == "feed" else ingest_page(db, src, r.text, now)
        _save_state(db, src["id"], {"url": src["url"], "last_checked": _iso(now), "last_ok": _iso(now),
                                    "last_error": None, "last_added": added})
        return added
    except Exception as e:
        _save_state(db, src["id"], {"url": src["url"], "last_checked": _iso(now), "last_error": str(e)[:300]})
        return 0


async def check_all(db, now: datetime | None = None, transport=None) -> dict:
    now = now or utcnow()
    added = {}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, transport=transport,
                                 headers={"User-Agent": USER_AGENT}) as http:
        for src in SOURCES:
            added[src["id"]] = await check_source(db, src, http, now)
    return added


async def scheduler_loop(get_db, interval_hours: float = DEFAULT_INTERVAL_HOURS, first_delay: float = 120) -> None:
    """Runs inside the web process: a first check two minutes after start-up, then every few hours."""
    await asyncio.sleep(first_delay)
    while True:
        try:
            added = await check_all(get_db())
            if any(added.values()):
                print(f"News: {added}")
        except Exception as e:
            print(f"News scheduler error: {e}")
        await asyncio.sleep(interval_hours * 3600 * random.uniform(0.9, 1.1))


# ── Briefs: a few bullet points on what an item says ──────────────────────────
# Written the first time an item is opened in Admin and saved on the item. With
# ANTHROPIC_API_KEY set (Railway Variables), Claude summarises the article in plain
# bullets from its own text; without it, the article's opening paragraphs are trimmed
# into bullets instead. Either way the source link sits underneath.

BRIEF_MODEL = "claude-haiku-5-5"
BRIEF_SOURCE_CHARS = 9000          # how much of the article is sent for summarising
BRIEF_PROMPT = """You write short news briefs for a working UK domestic energy assessor and retrofit assessor.

Summarise the article below in 3 to 5 bullet points, then one line on why it matters to an energy or retrofit assessor.
Rules:
- Use only what the article says. Do not add facts, dates, figures or opinions that are not in it.
- If the article is a page that lists updates, lead with the most recent update and its date.
- Plain British English, no hype, no exclamation marks. Each bullet under 30 words.
- If the text is empty, an error page or not an article, reply with exactly: NO CONTENT
Format exactly:
- first point
- second point
Why it matters: one sentence.

Title: {title}
Source: {source}

Article text:
{text}"""


def article_text(html_text: str) -> tuple:
    """(plain text of the article body, list of its paragraphs). Prefers <article>, then <main>."""
    for tag in ("article", "main"):
        m = re.search(rf"<{tag}\b.*?</{tag}>", html_text, re.S | re.I)
        if m:
            body = m.group(0)
            break
    else:
        m = re.search(r"<body\b.*?</body>", html_text, re.S | re.I)
        body = m.group(0) if m else html_text
    body = re.sub(r"<(script|style|nav|header|footer|aside|form|noscript|svg|figure)\b.*?</\1>", " ", body, flags=re.S | re.I)
    paras = [clean_text(p) for p in re.findall(r"<(?:p|li|h2|h3)\b[^>]*>(.*?)</(?:p|li|h2|h3)>", body, re.S | re.I)]
    paras = [p for p in paras if len(p) >= 40 and not re.search(r"cookie|subscribe to|sign up|javascript", p, re.I)]
    return clean_text(body), paras


def extract_brief(paras: list, summary: str = "") -> str:
    """No model available: the first few substantial paragraphs as bullets."""
    picked = [clean_text(p, 220) for p in paras[:4]] or ([clean_text(summary, 220)] if summary else [])
    return "\n".join(f"- {p}" for p in picked)


BRIEF_MAX_TOKENS = 2000            # room for the bullets even if the model thinks first


async def ai_brief(title: str, source: str, text: str, http: httpx.AsyncClient, key: str) -> str | None:
    """Claude's bullets, or None if the model says the page is not an article."""
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    payload = {
        "model": BRIEF_MODEL, "max_tokens": BRIEF_MAX_TOKENS,
        # A summary needs no extended thinking; left on, it can use up the output allowance
        # before any text is written.
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": BRIEF_PROMPT.format(
            title=title, source=source, text=text[:BRIEF_SOURCE_CHARS])}],
    }
    r = await http.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
    if r.status_code == 400 and "thinking" in r.text.lower():
        payload.pop("thinking")            # this model won't switch thinking off: ask without
        r = await http.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
    if r.status_code != 200:
        # The API's own error type and message (never the key) say what is wrong: a bad or
        # revoked key, a key scoped to the whole organisation, no credit, overloaded.
        try:
            err = r.json().get("error") or {}
        except ValueError:
            err = {}
        detail = " ".join(x for x in (err.get("type"), err.get("message")) if x)
        raise RuntimeError(f"Anthropic API {r.status_code}" + (f": {detail[:160]}" if detail else ""))
    data = r.json()
    blocks = data.get("content") or []
    out = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    if not out:
        kinds = ",".join(sorted({b.get("type", "?") for b in blocks})) or "none"
        raise RuntimeError(f"Claude's reply had no text (stop_reason {data.get('stop_reason')}, blocks {kinds})")
    return None if out.startswith("NO CONTENT") else out


async def make_brief(item: dict, transport=None, state: dict | None = None) -> tuple:
    """(brief text, how it was made: 'ai' | 'extract' | 'feed' | 'none').
    If state is given, it gets "model_ok" or "model_error" when the model was tried."""
    state = state if state is not None else {}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, transport=transport,
                                 headers={"User-Agent": USER_AGENT}) as http:
        text, paras = "", []
        try:
            r = await http.get(item["url"])
            if r.status_code == 200 and "html" in r.headers.get("content-type", "html"):
                text, paras = article_text(r.text)
        except Exception as e:
            print(f"News brief fetch: {e}")
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if key and len(text) > 200:
            try:
                out = await ai_brief(item.get("title") or "", item.get("source") or "", text, http, key)
                state["model_ok"] = True
                if out:
                    return out, "ai"
            except Exception as e:
                state["model_error"] = str(e) or type(e).__name__
                print(f"News brief model: {state['model_error']}")
        if paras:
            return extract_brief(paras), "extract"
        if item.get("summary"):
            return extract_brief([], item["summary"]), "feed"
        return "", "none"


async def get_brief(db, item_id: str, transport=None) -> dict:
    rows = db.table("news_items").select("*").eq("id", item_id).limit(1).execute().data or []
    if not rows:
        return {}
    item = rows[0]
    if item.get("brief") and not _worth_retrying(db, item):
        return item
    state = {}
    brief, how = await make_brief(item, transport=transport, state=state)
    _record_model(db, state)
    if item.get("brief") and how != "ai":
        return item                     # the retry did no better: keep what was saved
    fields = {"brief": brief, "brief_kind": how, "brief_at": _iso(utcnow())}
    if brief:
        try:
            db.table("news_items").update(fields).eq("id", item_id).execute()
        except Exception as e:          # brief columns not added yet: show it anyway, unsaved
            print(f"News brief not saved: {e}")
    return {**item, **fields}


# How the model is doing, kept as a row in news_sources so Admin → News can say so (and
# no brief has to). A brief made without the model is retried once the model works again,
# but not more than every RETRY_AFTER while it keeps failing.
BRIEF_STATE_ID = "briefs"
RETRY_AFTER = timedelta(minutes=30)


def _worth_retrying(db, item: dict) -> bool:
    if item.get("brief_kind") == "ai" or not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return False
    try:
        st = _state(db, BRIEF_STATE_ID) or {}
    except Exception:
        return False
    failed_at = _parse_date(st.get("last_checked")) if st.get("last_error") else None
    return not failed_at or utcnow() - failed_at >= RETRY_AFTER


def _record_model(db, state: dict) -> None:
    if not state:
        return
    now = _iso(utcnow())
    fields = {"last_checked": now}
    if state.get("model_error"):
        fields["last_error"] = state["model_error"][:300]
    else:
        fields.update({"last_ok": now, "last_error": None})
    try:
        _save_state(db, BRIEF_STATE_ID, fields)
    except Exception as e:
        print(f"News brief state not saved: {e}")


def brief_status(db) -> dict:
    """For Admin → News: is the key set, and did the model last work or fail."""
    try:
        st = _state(db, BRIEF_STATE_ID) or {}
    except Exception:
        st = {}
    return {"key_set": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
            "last_ok": st.get("last_ok"), "last_error": st.get("last_error"),
            "last_checked": st.get("last_checked")}


# ── Reading, for Admin ────────────────────────────────────────────────────────

def latest(db, limit: int = 12, include_dismissed: bool = False, tag: str | None = None) -> list:
    q = db.table("news_items").select("*")
    if not include_dismissed:
        q = q.eq("dismissed", False)
    rows = q.order("published_at", desc=True).limit(limit if not tag else 500).execute().data or []
    if tag:
        rows = [r for r in rows if tag in (r.get("tags") or [])][:limit]
    return rows


def sources_status(db) -> list:
    rows = {r["source_id"]: r for r in (db.table("news_sources").select("*").execute().data or [])}
    return [{**s, "state": rows.get(s["id"], {})} for s in SOURCES]


def mark(db, item_id: str, field: str) -> None:
    if field == "read":
        db.table("news_items").update({"read_at": _iso(utcnow())}).eq("id", item_id).execute()
    elif field == "dismiss":
        db.table("news_items").update({"dismissed": True}).eq("id", item_id).execute()


# ── For members: News and insights on My CPD ──────────────────────────────────
# Nothing reaches a member on its own. An admin switches an item on (Admin → News, "Show to
# members"), and every item, switched on or not, must also pass member_block_reason() each
# time My CPD is drawn. The rule (proposed in the PR for Matt to agree):
#   1. only items from a source marked "members": True in SOURCES (the three GOV.UK feeds);
#      every other source, including schemes and lodging-software companies, is kept out;
#   2. never an item whose title or summary names one, or talks about accreditation or
#      lodging software (MEMBER_BLOCKED_NAMES);
#   3. never anything dated in the future: a published date after today, a GOV.UK
#      statistics release notice, or a title or summary that names a month, day or
#      quarter still to come (e.g. "May 2027", "3 Dec 2026", "01/12/2026", "Q4 2026");
#   4. never a watched page's "Page updated" notice (it tells a member nothing);
#   5. only a plain https link.
# Until the member_visible column exists (webhook/migrations/2026-11-24_news_for_members.sql)
# the query fails and members see nothing.

MEMBER_LIMIT = 5
MEMBER_SOURCES = {s["name"] for s in SOURCES if s.get("members") is True}
MEMBER_BLOCKED_NAMES = re.compile(
    r"\belmhurst\b|\becmk\b|\bquidos\b|\bstroma\b|\bsterling\b|\bNHER\b|\bfocus ?360\b|\bkestrel\b"
    r"|\btrust ?mark\b|\bapproved organisations?\b|\baccredit|\bcertification bod(?:y|ies)\b"
    r"|\bMCS\b|\bUKAS\b|\bPAS ?Hub\b|\bretrofit academy\b|\bscheme operat|\bsava\b|\bBRE\b|\bCIBSE\b"
    r"|\b(?:energy assessor|assessor|EPC|accreditation|certification|competent persons?) schemes?\b"
    r"|\bscheme operating requirements\b"
    r"|\b(?:lodg(?:e)?ment|rd ?sap|sap|epc|assessor|software) software\b|\bsoftware (?:launch|release|update|version)\b",
    re.I)
_MONTH_RX = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
             r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_MONTHS3 = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DATE_WORDS = re.compile(r"\b(?:(\d{1,2})(?:st|nd|rd|th)?\s+)?" + _MONTH_RX + r",?\s+(20\d\d)\b", re.I)
_DATE_NUM = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b")
_QUARTER = re.compile(r"\bQ([1-4])\s+(20\d\d)\b", re.I)


def _names_future_date(text: str, now: datetime) -> bool:
    """True if the text names a month, a day or a quarter that has not arrived yet (or, for a
    quarter, has not ended)."""
    text = text or ""
    today, this_month = (now.year, now.month, now.day), (now.year, now.month)
    for day, month, year in _DATE_WORDS.findall(text):
        y, m = int(year), _MONTHS3.index(month.lower()[:3]) + 1
        if (y, m) > this_month or (day and (y, m, int(day)) > today):
            return True
    for day, month, year in _DATE_NUM.findall(text):           # UK order: dd/mm/yyyy
        if 1 <= int(month) <= 12 and (int(year), int(month), int(day)) > today:
            return True
    for q, year in _QUARTER.findall(text):
        if (int(year), int(q) * 3) > this_month:
            return True
    return False


def member_block_reason(item: dict, now: datetime | None = None) -> str:
    """Why an item must not be shown to members, or "" if it may be."""
    now = now or utcnow()
    url = str(item.get("url") or "")
    title, summary = str(item.get("title") or ""), str(item.get("summary") or "")
    if not url.startswith("https://"):
        return "no https link"
    if item.get("source") not in MEMBER_SOURCES:
        return "not from a source cleared for members"
    if MEMBER_BLOCKED_NAMES.search(f"{title} {summary} {item.get('source') or ''}"):
        return "names a scheme, accreditation or lodging software"
    if item.get("kind") == "page" or title.startswith("Page updated"):
        return "a watched-page change notice"
    published = _parse_date(str(item.get("published_at") or ""))
    if published and published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if published and published > now:
        return "dated in the future"
    if "/statistics/announcements/" in url or _names_future_date(f"{title} {summary}", now):
        return "a notice of something still to come"
    return ""


def member_items(db, limit: int = MEMBER_LIMIT, now: datetime | None = None) -> list:
    """The items My CPD shows: switched on by an admin, not hidden, and passing the rule.
    Any failure (the column not added yet, the table unreadable) gives an empty list."""
    try:
        rows = (db.table("news_items").select("*").eq("member_visible", True).eq("dismissed", False)
                .order("published_at", desc=True).limit(50).execute().data or [])
    except Exception as e:
        print(f"News for members: {e}")
        return []
    now = now or utcnow()
    keep = [r for r in rows if r.get("member_visible") is True and not r.get("dismissed")
            and not member_block_reason(r, now)]
    return keep[:limit]


def set_member_visible(db, item_id: str, on: bool) -> str:
    """Switch an item on or off for members. Returns "" or the reason it cannot be switched on.
    Raises if the column is not there yet."""
    if on:
        rows = db.table("news_items").select("*").eq("id", item_id).limit(1).execute().data or []
        if not rows:
            return "not found"
        reason = member_block_reason(rows[0])
        if reason:
            return reason
    fields = {"member_visible": on, "member_approved_at": _iso(utcnow()) if on else None}
    db.table("news_items").update(fields).eq("id", item_id).execute()
    return ""
