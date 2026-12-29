"""
Meridian CPD — Stripe Webhook + Course Delivery + Admin Panel + Subscriber Dashboard
Deployed on Railway. Handles:
  - checkout.session.completed → deliver course PDF + log member
  - GET /complete/[token]      → show completion confirmation page
  - POST /complete/[token]     → record completion + issue certificate
  - GET /verify/[cert-number]  → certificate verification page
  - GET /admin                 → admin dashboard (password protected)
  - GET /my-cpd                → subscriber login page
  - GET /my-cpd/dashboard      → subscriber CPD portal (session cookie auth)
"""
import asyncio
import json
import os
import re
import secrets
from contextlib import asynccontextmanager
import uuid
import hmac
import hashlib
import threading
import time
from datetime import datetime, timezone, timedelta
from html import escape as _esc
from urllib.parse import quote, urlencode

import stripe
from fastapi import FastAPI, HTTPException, Request, Response, Depends, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.background import BackgroundTask
import httpx
from supabase import create_client

from email_sender import send_course_email, send_certificate_email, send_reflection_email, send_unsubscribe_goodbye_email, consent_token
import email_sender
from certificate_generator import generate_certificate
from cpd_record import generate_cpd_record
from course_text import COURSE_TEXT
import member_ui
from settings import APP_URL, SITE_URL
import outreach
import news
import followup
import meta_capi


@asynccontextmanager
async def _lifespan(app):
    # The daily outreach batch runs inside this process (outreach.py). Set
    # OUTREACH_SCHEDULER=off on the hosting service to stop it without a deploy.
    # The news checks for the admin sidebar (news.py) run here too; NEWS_SCHEDULER=off stops them.
    tasks = []
    if os.environ.get("OUTREACH_SCHEDULER", "on").strip().lower() != "off":
        tasks.append(asyncio.create_task(outreach.scheduler_loop(lambda: supabase)))
    if os.environ.get("NEWS_SCHEDULER", "on").strip().lower() != "off":
        tasks.append(asyncio.create_task(news.scheduler_loop(lambda: supabase)))
    # Follow-up emails to free-course takers (followup.py). FREE_FOLLOWUP defaults to off;
    # dry_run works out who would get what and sends nothing; on sends.
    if followup.mode() != "off":
        tasks.append(asyncio.create_task(followup.scheduler_loop(lambda: supabase, lambda: COURSES)))
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(lifespan=_lifespan)


class _AnswerHeadRequests:
    """FastAPI answers HEAD with 405 Method Not Allowed. Mail link checkers (Outlook Safe
    Links and others) often check a link with HEAD before letting the reader open it, so
    every link in our emails looked broken to them ("Unable to verify this link").
    Answer HEAD with the GET response, without the body. Links that change something on
    GET (unsubscribe) get an empty 200 instead, so a link checker can never trigger them."""

    _NO_SIDE_EFFECTS_ON_HEAD = ("/unsubscribe",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "HEAD":
            return await self.app(scope, receive, send)
        if scope.get("path", "").startswith(self._NO_SIDE_EFFECTS_ON_HEAD):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/html; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_without_body(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, send_without_body)


# The Meta Pixel and cookie banner go only on app pages whose address carries no token,
# email address or checkout session id: the pixel sends the page address to Meta. /thanks,
# /complete, /my-cpd/login, /unsubscribe, /download, /verify and /admin are left out on purpose.
# The certificate check pages (/verify) are left out too: their address carries the
# certificate number and the page shows the holder's name.
_PIXEL_PAGES = ("/my-cpd", "/my-cpd/dashboard")


def _pixel_page(path: str) -> bool:
    return path in _PIXEL_PAGES


class _MetaPixel:
    """Adds the banner and pixel script (meta_capi.script_tag) before </body> on the pages
    above. Does nothing while META_PIXEL_ID is not set."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") != "http" or scope.get("method") != "GET"
                or not _pixel_page(scope.get("path", "")) or not meta_capi.browser_enabled()):
            return await self.app(scope, receive, send)
        start, chunks = None, []

        async def buffer(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body":
                return await send(message)
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            body = b"".join(chunks)
            headers = [(k, v) for k, v in start.get("headers", [])]
            ctype = dict(headers).get(b"content-type", b"")
            if start.get("status") == 200 and ctype.startswith(b"text/html") and b"</body>" in body:
                tag = meta_capi.script_tag().encode()
                i = body.rfind(b"</body>")
                body = body[:i] + tag + body[i:]
                headers = [(k, v) for k, v in headers if k != b"content-length"]
                headers.append((b"content-length", str(len(body)).encode()))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, buffer)


class _ReferrerPolicy:
    """Referrer-Policy: strict-origin on every response. Some app addresses carry a private
    token, email address or checkout session id (/complete, /thanks, /my-cpd/login, /download,
    /unsubscribe, /verify). Without this header a link from one of those pages to a page that
    runs the Meta Pixel (My CPD, or the public site after Accept) would pass the full address
    on as the referrer. With it, only https://app.meridiancpd.co.uk is ever passed on, and
    nothing at all from https to http."""

    HEADER = (b"referrer-policy", b"strict-origin")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        async def with_policy(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"referrer-policy"]
                headers.append(self.HEADER)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, with_policy)


app.add_middleware(_MetaPixel)
app.add_middleware(_AnswerHeadRequests)
app.add_middleware(_ReferrerPolicy)

# ── Clients ───────────────────────────────────────────────────────────────────
stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
WEBHOOK_SECRET = os.environ["STRIPE_WEBHOOK_SECRET"]

supabase = create_client(
    os.environ["SUPABASE_URL"],
    os.environ["SUPABASE_SERVICE_ROLE_KEY"],
)

# All app routes live on the app domain. See settings.py for why BASE_URL is not
# read directly from the environment any more.
BASE_URL = APP_URL
LOGO_URL = os.environ.get("LOGO_URL", "")  # Set this env var when new logo is ready

# PDF URLs are derived automatically from the Supabase project URL + course ID.
# No per-course env vars needed — new courses just need their PDF uploaded to Storage.
#
# Two files can exist for a course in the `courses` bucket:
#   {id}.pdf        the written course, built from courses/{id}/{id}.md (the republish
#                   workflow rewrites this file whenever the markdown changes)
#   {id}-deck.pdf   the slide deck exported from NotebookLM, uploaded by tools/upload_deck.py
# A course whose catalogue entry says "deliverable": "deck" is delivered as the deck, with
# the written PDF attached as the notes. The deck lives under its own name so a markdown
# republish can never overwrite it.
_SUPABASE_URL = os.environ["SUPABASE_URL"]


# Every address handed out for a course file is a signed one that stops working within
# FILE_LINK_SECONDS, so a copied link is no use to anyone else. This works whether the
# `courses` bucket is public or private, and it is what lets the bucket be private. One
# call signs every course file, and the answers are reused while they have life left.
FILE_LINK_SECONDS = 3600
_FILE_LINK_MIN_LEFT = 900
_file_links: dict = {}        # filename -> (address, expiry as time.time())
_file_links_failed_at = 0.0


def _sign_file_links(filename: str) -> None:
    bucket = supabase.storage.from_("courses")
    now = time.time()
    names = {filename}
    for cid in COURSES:
        if cid != "SUBSCRIPTION":
            names.add(f"{cid}.pdf")
            if _is_deck(cid):
                names.add(f"{cid}-deck.pdf")
    try:
        rows = bucket.create_signed_urls(sorted(names), FILE_LINK_SECONDS)
        for row in rows:
            if row.get("signedURL") and not row.get("error") and row.get("path"):
                _file_links[row["path"]] = (row["signedURL"], now + FILE_LINK_SECONDS)
    except Exception as e:
        print(f"Course files: signing them together failed ({type(e).__name__}); signing {filename} alone")
    if _file_links.get(filename, ("", 0))[1] < now + _FILE_LINK_MIN_LEFT:
        row = bucket.create_signed_url(filename, FILE_LINK_SECONDS)
        _file_links[filename] = (row["signedURL"], now + FILE_LINK_SECONDS)


def _storage_url(filename: str) -> str:
    global _file_links_failed_at
    now = time.time()
    url, expires = _file_links.get(filename, ("", 0))
    if url and expires - now > _FILE_LINK_MIN_LEFT:
        return url
    if now - _file_links_failed_at > 30:
        try:
            _sign_file_links(filename)
            return _file_links[filename][0]
        except Exception as e:
            _file_links_failed_at = now
            print(f"ACTION NEEDED: could not make a signed address for {filename} ({type(e).__name__}: {e})")
    if url and expires > now:
        return url
    return f"{_SUPABASE_URL}/storage/v1/object/public/courses/{filename}"


def _is_deck(course_id: str) -> bool:
    return COURSES.get(course_id, {}).get("deliverable") == "deck"


def _notes_url(course_id: str) -> str:
    """The written PDF built from the course markdown (the course itself, or the notes
    that go with a deck)."""
    return _storage_url(f"{course_id}.pdf")


def _deck_url(course_id: str) -> str:
    return _storage_url(f"{course_id}-deck.pdf")


def _pdf_url(course_id: str) -> str:
    """The file a member is sent and reads to complete the course."""
    return _deck_url(course_id) if _is_deck(course_id) else _notes_url(course_id)

def _logo() -> str:
    """Returns logo HTML — image if LOGO_URL is set, otherwise styled text fallback."""
    if LOGO_URL:
        return f'<img src="{LOGO_URL}" height="50" alt="Meridian CPD" style="margin-bottom:16px;display:block">'
    return '<div style="font-family:\'Bebas Neue\',sans-serif;font-size:32px;font-weight:400;color:#0D1F0E;letter-spacing:0.06em;line-height:1;margin-bottom:18px">MERIDIAN <span style="background:#D4FF00;color:#0D1F0E;padding:0 5px;border-radius:2px">CPD</span></div>'

# ── Course catalogue ───────────────────────────────────────────────────────────
# Each entry: course_id, title, cpd_hours, published (YYYY-MM-DD).
# pdf_url is derived automatically — no env vars needed. See _pdf_url().
# Content engine: add new entry with today's date. Admin shows NEW badge for 14 days.
# To add a course: (1) upload PDF to Supabase Storage as {course_id}.pdf,
#                  (2) add entry here with published date. Redeploy. Done.
# A course that is one part of a Field Work series also carries "series" (a key of
# SERIES below), "part" (1-based) and "deliverable": "deck" (see _pdf_url).
COURSES = {
    "MER-DEA-001": {"course_id": "MER-DEA-001", "title": "RdSAP 10: What's Changed and Why", "cpd_hours": 2.0, "published": "2026-03-01"},
    "MER-DEA-002": {"course_id": "MER-DEA-002", "title": "Measuring Windows in RdSAP 10", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-003": {"course_id": "MER-DEA-003", "title": "Ventilation in RdSAP 10: PIV, MVHR, Natural", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-004": {"course_id": "MER-DEA-004", "title": "Room in Roof: Type 1 and Type 2", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-005": {"course_id": "MER-DEA-005", "title": "Heating Systems Primary: Boilers, Controls and Data Entry in RdSAP 10", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-006": {"course_id": "MER-DEA-006", "title": "Heating Systems Secondary: Storage Heaters, Direct Electric and Room Heaters", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-007": {"course_id": "MER-DEA-007", "title": "Hot Water Systems in RdSAP 10: Cylinders, Combis and Immersions", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-008": {"course_id": "MER-DEA-008", "title": "Insulation in RdSAP 10: Walls, Roofs, Floors and Common Errors", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-010": {"course_id": "MER-DEA-010", "title": "Lighting and Renewables in RdSAP 10", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-011": {"course_id": "MER-DEA-011", "title": "Solar PV, Battery Storage and PV Diverters in RdSAP 10", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-014": {"course_id": "MER-DEA-014", "title": "EPC Audit Preparation: Building an Evidence File That Stands Up", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-DEA-021": {"course_id": "MER-DEA-021", "title": "Airtightness Testing in RdSAP 10", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-001":  {"course_id": "MER-RA-001",  "title": "PAS 2035:2023 Overview for Retrofit Assessors", "cpd_hours": 2.0, "published": "2026-03-01"},
    "MER-RA-002":  {"course_id": "MER-RA-002",  "title": "Moisture and PAS 2035:2023: What the Retrofit Assessor Records and Reports", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-003":  {"course_id": "MER-RA-003",  "title": "Retrofit Assessment: What PAS 2035:2023 Clause 7 Requires You to Record and Report", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-004":  {"course_id": "MER-RA-004",  "title": "Cavity Wall Insulation: Risk Factors and the Retrofit Assessor's Role", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-005":  {"course_id": "MER-RA-005",  "title": "Solid Wall Insulation: IWI vs EWI, Risks, Evidence and Assessment", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-006":  {"course_id": "MER-RA-006",  "title": "EPR Variation: The RdSAP 10 Transition in ECO4 and GBIS Projects", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-007":  {"course_id": "MER-RA-007",  "title": "Heating System Assessment for Retrofit: What the Retrofit Assessor Must Record", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-008":  {"course_id": "MER-RA-008",  "title": "Ventilation Assessment in Retrofit: Background Ventilation to MVHR", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-009":  {"course_id": "MER-RA-009",  "title": "External Wall Insulation: Planning Permission and Fire Risk", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-010":  {"course_id": "MER-RA-010",  "title": "Thermal Bridging in Retrofit Assessment: What Assessors Must Record", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-011":  {"course_id": "MER-RA-011",  "title": "Occupancy Assessment: Vulnerable Occupants and Overheating Under PAS 2035:2023", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-RA-012":  {"course_id": "MER-RA-012",  "title": "TrustMark Lodgement: What the Retrofit Assessment Must Contain and Who Lodges It", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-ALL-001": {"course_id": "MER-ALL-001", "title": "UK Energy Policy 2026: What Assessors Need to Know", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-ALL-004": {"course_id": "MER-ALL-004", "title": "Fire Safety in Retrofit: What Every Assessor Must Know", "cpd_hours": 1.0, "published": "2026-03-01"},
    "MER-ALL-005": {"course_id": "MER-ALL-005", "title": "Future Homes Standard 2026: What Energy Assessors Need to Know", "cpd_hours": 1.0, "published": "2026-04-15"},
    "MER-ALL-008": {"course_id": "MER-ALL-008", "title": "Renters' Rights Act 2025: Impact on EPCs and Energy Assessors", "cpd_hours": 1.0, "published": "2026-07-01"},
    "MER-ALL-009": {"course_id": "MER-ALL-009", "title": "Heat Loss Calculations for Heat Pumps: Where the EPC and the Assessor Fit", "cpd_hours": 1.0, "published": "2026-07-15"},
    "MER-ALL-010": {"course_id": "MER-ALL-010", "title": "Damp and Mould Investigations: Scotland's 2026 Duties and the Assessor's Role", "cpd_hours": 1.0, "published": "2026-08-01"},
    "MER-ALL-011": {"course_id": "MER-ALL-011", "title": "Non-Domestic MEES: The EPC E Minimum in Force and the Proposed EPC B Standard for 2031", "cpd_hours": 1.0, "published": "2026-08-01"},
    "MER-ALL-012": {"course_id": "MER-ALL-012", "title": "Whole Life Carbon for Energy Assessors: What It Means and Where It Stands in 2026", "cpd_hours": 1.0, "published": "2026-08-15"},
    "MER-ALL-013": {"course_id": "MER-ALL-013", "title": "Overheating in Existing Homes: PAS 2035 Roles, Part O and TM59 (2026)", "cpd_hours": 1.0, "published": "2026-08-01"},
    "MER-ALL-014": {"course_id": "MER-ALL-014", "title": "SMETER Technology: Measured Building Performance for Energy Assessors", "cpd_hours": 1.0, "published": "2026-08-15"},
    "MER-ALL-015": {"course_id": "MER-ALL-015", "title": "EPC Reform and the Future Home Buying Process: What Assessors Must Know", "cpd_hours": 1.0, "published": "2026-09-01"},
    "MER-ALL-016": {"course_id": "MER-ALL-016", "title": "Scheme Operating Requirements: How They Work and What Changed in 2026", "cpd_hours": 1.0, "published": "2026-09-15"},
    "MER-ALL-017": {"course_id": "MER-ALL-017", "title": "Awaab's Law Phase 2: What Energy Assessors Must Know", "cpd_hours": 1.0, "published": "2026-10-01"},
    "MER-ALL-018": {"course_id": "MER-ALL-018", "title": "Damp, Condensation and Thermal Bridging: Reading the Moisture", "cpd_hours": 3.0, "published": "2026-10-25", "series": "FW-MOISTURE", "part": 1},
    # Field Work: Insulation (series FW-INSULATION). Delivered as NotebookLM decks with the
    # written course as notes. On sale since the decks went into Storage (30 Oct 2026).
    "MER-ALL-019": {"course_id": "MER-ALL-019", "title": "Insulation Series, Part 1: Principles and Cavity Wall Insulation", "cpd_hours": 2.0, "published": "2026-10-29", "series": "FW-INSULATION", "part": 1, "deliverable": "deck"},
    "MER-ALL-020": {"course_id": "MER-ALL-020", "title": "Insulation Series, Part 2: External Wall Insulation: Spotting the Failures", "cpd_hours": 2.0, "published": "2026-10-29", "series": "FW-INSULATION", "part": 2, "deliverable": "deck"},
    "MER-ALL-021": {"course_id": "MER-ALL-021", "title": "Insulation Series, Part 3: Internal Wall Insulation and Hidden Moisture", "cpd_hours": 2.0, "published": "2026-10-29", "series": "FW-INSULATION", "part": 3, "deliverable": "deck"},
    # Field Work: Heating, Ventilation and Moisture (decks; on sale from 30 Oct 2026).
    "MER-ALL-022": {"course_id": "MER-ALL-022", "title": "Heating Series, Part 1: How Heat Pumps Work, and What the Field Data Shows", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-HEATING", "part": 1, "deliverable": "deck"},
    "MER-ALL-023": {"course_id": "MER-ALL-023", "title": "Heating Series, Part 2: Designing It Right: Heat Loss, Emitters, Hot Water, Noise and Siting", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-HEATING", "part": 2, "deliverable": "deck"},
    "MER-ALL-024": {"course_id": "MER-ALL-024", "title": "Heating Series, Part 3: Cost, Carbon, Grid and the Assessor's View", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-HEATING", "part": 3, "deliverable": "deck"},
    "MER-ALL-025": {"course_id": "MER-ALL-025", "title": "Ventilation Series, Part 1: How Homes Breathe, and What Approved Document F Expects", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-VENTILATION", "part": 1, "deliverable": "deck"},
    "MER-ALL-026": {"course_id": "MER-ALL-026", "title": "Ventilation Series, Part 2: Systems on Site: What You See, How They Fail, and What You Record", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-VENTILATION", "part": 2, "deliverable": "deck"},
    "MER-ALL-027": {"course_id": "MER-ALL-027", "title": "Ventilation Series, Part 3: Commissioning, Measurement and the 2027 Changes", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-VENTILATION", "part": 3, "deliverable": "deck"},
    "MER-ALL-028": {"course_id": "MER-ALL-028", "title": "Moisture and Damp Series, Part 2: Floors: Solid Ground Floors and Suspended Timber Floors", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-MOISTURE", "part": 2, "deliverable": "deck"},
    "MER-ALL-029": {"course_id": "MER-ALL-029", "title": "Moisture and Damp Series, Part 3: Roofs and Lofts: Condensation, Ventilation and Insulation", "cpd_hours": 2.0, "published": "2026-10-30", "series": "FW-MOISTURE", "part": 3, "deliverable": "deck"},
    "MER-SCO-001": {"course_id": "MER-SCO-001", "title": "RdSAP 10 in Scotland: Where It Differs", "cpd_hours": 2.0, "published": "2026-10-28"},
    "MER-SCO-002": {"course_id": "MER-SCO-002", "title": "Scotland's EPC Reform: HEM, Three Ratings and Five Years, from 30 April 2028", "cpd_hours": 1.0, "published": "2026-10-28"},
    # Subscription — welcome email only; library access granted via plan field
    "SUBSCRIPTION": {"course_id": "SUBSCRIPTION", "title": "Annual Subscription — All Courses", "cpd_hours": 0, "published": "2026-03-01"},
}

# ── Series ─────────────────────────────────────────────────────────────────────
# A Field Work series is three courses sold together for one price (SERIES_PRICE_PENCE,
# Stripe price STRIPE_PRICE_SERIES). The buy link carries the series id as
# client_reference_id. One purchase makes three purchase rows, three completion links
# and, in time, three certificates; the price is split across the parts for the books.
#
# Every course id here must be in COURSES and belong to one series only. A series whose
# courses are not all in the catalogue yet is defined but not on sale: it is skipped with
# a warning at start-up, and a series checkout for it is recorded for Matt to sort out
# rather than expanded (see _keys_for_checkout). MER-ALL-018 is Part 1 of FW-MOISTURE and
# is still delivered as the written course until its deck is published.
SERIES = {
    "FW-INSULATION": {"title": "Field Work: Insulation", "courses": ["MER-ALL-019", "MER-ALL-020", "MER-ALL-021"]},
    "FW-HEATING": {"title": "Field Work: Heating", "courses": ["MER-ALL-022", "MER-ALL-023", "MER-ALL-024"]},
    "FW-VENTILATION": {"title": "Field Work: Ventilation", "courses": ["MER-ALL-025", "MER-ALL-026", "MER-ALL-027"]},
    "FW-MOISTURE": {"title": "Field Work: Moisture", "courses": ["MER-ALL-018", "MER-ALL-028", "MER-ALL-029"]},
}
SERIES_PRICE_PENCE = 3999  # £39.99; the three parts are recorded at £13.33 each

# The introduction at the top of each series page in the member area. Moisture's Part 1
# (MER-ALL-018) is written notes only, so its line does not promise slides for every part.
SERIES_INTRO = {
    "FW-INSULATION": ("Three courses on insulation: the principles and cavity wall insulation, external wall "
                      "insulation, and internal wall insulation. Slides for the site visit, written notes for the "
                      "desk. Each part has its own certificate of completion."),
    "FW-HEATING": ("Three courses on heat pumps: how they work and what the field data shows, designing the system "
                   "right, and cost, carbon and the grid from the assessor's view. Slides for the site visit, written "
                   "notes for the desk. Each part has its own certificate of completion."),
    "FW-VENTILATION": ("Three courses on ventilation: how homes breathe and what Approved Document F expects, the "
                       "systems you see on site and how they fail, and commissioning, measurement and the 2027 "
                       "changes. Slides for the site visit, written notes for the desk. Each part has its own "
                       "certificate of completion."),
    "FW-MOISTURE": ("Three courses on moisture: reading damp, condensation and thermal bridging, solid and suspended "
                    "floors, and roofs and lofts. Written notes for every part, and slides for the site visit where "
                    "a part has them. Each part has its own certificate of completion."),
}


def series_courses(series_id: str) -> list[str]:
    """The course ids of a series that is complete in the catalogue, else an empty list."""
    s = SERIES.get(series_id)
    if not s or any(cid not in COURSES for cid in s["courses"]):
        return []
    return list(s["courses"])


def _check_series() -> None:
    """Import-time check of SERIES against COURSES. A definition error (a course in two
    series, a course entry naming the wrong series or part) stops the app from starting;
    a series whose courses are not all published yet only prints a warning."""
    owner: dict[str, str] = {}
    for sid, s in SERIES.items():
        for cid in s["courses"]:
            if cid in owner:
                raise ValueError(f"Series: {cid} is listed in both {owner[cid]} and {sid}")
            owner[cid] = sid
    active: set[str] = set()
    for sid, s in SERIES.items():
        missing = [cid for cid in s["courses"] if cid not in COURSES]
        if missing:
            print(f"Series {sid} is not on sale: {', '.join(missing)} not in the catalogue yet")
            continue
        active.add(sid)
        for part, cid in enumerate(s["courses"], 1):
            entry = COURSES[cid]
            if entry.get("series") != sid or entry.get("part") != part:
                raise ValueError(f"Series: {cid} must carry series={sid!r}, part={part} in COURSES")
    for cid, entry in COURSES.items():
        sid = entry.get("series")
        if sid and (sid not in active or owner.get(cid) != sid):
            raise ValueError(f"Series: {cid} names series {sid!r}, which is not defined, not complete, or does not list it")


_check_series()


def _series_label(course_id: str) -> str:
    """'Part 1 of 3 · Field Work: Insulation', or '' for a course that is not in a series."""
    entry = COURSES.get(course_id, {})
    s = SERIES.get(entry.get("series", ""))
    part = entry.get("part")
    if not s or not part:
        return ""
    return f"Part {part} of {len(s['courses'])} · {s['title']}"


def _split_amount(amount: int, n: int) -> list[int]:
    """Split pence across n rows: equal shares, any remainder on the first."""
    if n <= 0:
        return []
    base, rem = divmod(int(amount), n)
    return [base + rem] + [base] * (n - 1)

# ── Courses withdrawn for revision ─────────────────────────────────────────────
# An accuracy check in October 2026 found that these courses contain statements that
# are wrong, out of date or cannot be traced to a source. They are hidden from the
# library, cannot be downloaded and cannot be completed until a corrected edition has
# been written from the source documents and independently checked. To restore a
# course, publish its corrected PDF and delete its ID from this set (and from the same
# list in landing-page/courses.html). Certificates already issued are not affected.
#
# The same mechanism holds back a course that is catalogued before its files are in
# Storage. A course delivered as a deck is listed here until its deck is uploaded
# (tools/upload_deck.py); delete it here, in landing-page/courses.html and in
# landing-page/under-review.json together.
UNDER_REVIEW: set = set()


def is_available(course_id: str) -> bool:
    """A course a member can download and complete today."""
    return course_id in COURSES and course_id != "SUBSCRIPTION" and course_id not in UNDER_REVIEW


def _under_review_page(course_id: str) -> HTMLResponse:
    title = str(COURSES.get(course_id, {}).get("title", course_id))
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Course being updated — Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family: 'DM Sans', Arial, sans-serif;max-width:600px;margin:60px auto;padding:0 20px;color:#1f2a20">
<h2 style="color:#0D1F0E">This course is being updated</h2>
<p style="line-height:1.6"><strong>{title}</strong> ({course_id}) has been withdrawn while we
revise it against the current standards and guidance. The updated edition will appear in
your library as soon as it has been checked, and you will be able to download and complete
it then.</p>
<p style="line-height:1.6">Certificates you already hold are not affected.</p>
<p><a style="color:#4d7c0f" href="/my-cpd/dashboard">Back to my courses</a> &nbsp;·&nbsp;
<a style="color:#4d7c0f" href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a></p>
</body></html>""")


# The withdrawn list is also published with the website (landing-page/under-review.json),
# and the app follows that copy. Restoring a corrected course, or withdrawing one, then
# only needs the website to be updated: no redeploy of this app. If the file cannot be
# read or looks wrong, the list already in memory stays in force.
UNDER_REVIEW_URL = f"{SITE_URL}/under-review.json"
_COURSE_ID_RE = re.compile(r"^MER-[A-Z]{2,4}-\d{3}$")


def _refresh_under_review() -> None:
    try:
        r = httpx.get(UNDER_REVIEW_URL, timeout=5, follow_redirects=True)
        r.raise_for_status()
        ids = r.json().get("under_review")
        if not isinstance(ids, list) or not all(isinstance(i, str) and _COURSE_ID_RE.match(i) for i in ids):
            raise ValueError("unexpected format")
        if set(ids) != UNDER_REVIEW:
            print(f"Withdrawn-course list updated: {len(ids)} course(s) under review")
        UNDER_REVIEW.clear()
        UNDER_REVIEW.update(ids)
    except Exception as e:
        print(f"Withdrawn-course list not refreshed ({type(e).__name__}); keeping the current list")


# ── Catalogue sync ─────────────────────────────────────────────────────────────
# The content engine publishes a new course on the 1st and 15th. It uploads the PDF
# and records the course in courses/catalogue.json in Supabase Storage. Reading that
# file here means a new course appears in the library without a code change or a
# redeploy. The COURSES dict above stays as the built-in baseline: if the catalogue
# is missing or unreadable, nothing is lost.
CATALOGUE_BUCKET = "courses"
CATALOGUE_FILE = "catalogue.json"
CATALOGUE_TTL_SECONDS = 600
_catalogue_checked_at = 0.0


def _merge_catalogue(data) -> int:
    """Add valid, not-yet-known courses from a catalogue payload. Returns how many were added."""
    added = 0
    entries = data.get("courses", {}) if isinstance(data, dict) else {}
    if not isinstance(entries, dict):
        return 0
    for cid, entry in entries.items():
        if cid in COURSES or not isinstance(entry, dict):
            continue
        if not isinstance(cid, str) or not _COURSE_ID_RE.match(cid):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        try:
            hours = float(entry.get("cpd_hours", 1.0))
        except (TypeError, ValueError):
            hours = 1.0
        if not 0 < hours <= 10:
            hours = 1.0
        course = {
            "course_id": cid,
            "title": title[:200],
            "cpd_hours": hours,
            "published": str(entry.get("published") or "")[:10],
        }
        # Series membership and the deck flag pass through when they make sense.
        sid, part = entry.get("series"), entry.get("part")
        parts = SERIES.get(sid, {}).get("courses", []) if isinstance(sid, str) else []
        if isinstance(part, int) and 1 <= part <= len(parts) and parts[part - 1] == cid:
            course["series"], course["part"] = sid, part
        if entry.get("deliverable") == "deck":
            course["deliverable"] = "deck"
        COURSES[cid] = course
        added += 1
    return added


def refresh_catalogue(force: bool = False) -> None:
    """Pick up newly published courses. Cheap: at most one storage read every 10 minutes."""
    global _catalogue_checked_at
    now = time.time()
    if not force and now - _catalogue_checked_at < CATALOGUE_TTL_SECONDS:
        return
    _catalogue_checked_at = now
    _refresh_under_review()
    try:
        raw = supabase.storage.from_(CATALOGUE_BUCKET).download(CATALOGUE_FILE)
        added = _merge_catalogue(json.loads(raw))
        if added:
            print(f"Catalogue: added {added} newly published course(s)")
    except Exception as e:
        # No catalogue yet, or storage unavailable — the built-in list still applies.
        print(f"Catalogue not loaded ({type(e).__name__}); using built-in course list")


# Stripe price ID → course_id mapping
# Single course payment link maps to MER-DEA-001 (flagship); the buy links on the site
# name the actual course in client_reference_id, which takes precedence.
# "SERIES" is a sentinel: the series price plus a client_reference_id (or metadata
# "series") naming a key of SERIES expands to that series' three courses.
# STRIPE_PRICE_SUBSCRIPTION is the annual price checkout charges today (and the one the
# follow-up emails and the members area read). STRIPE_PRICE_SUBSCRIPTION_FOUNDER, set when
# the £99 price goes live on 1 January 2027, holds the old £79 price id so a checkout on it
# (an old link, a page left open over midnight) is still recognised as a subscription.
# Renewals never depend on either: sync_subscription follows the subscription, whatever
# its price, and nothing in this app changes a subscription's price.
PRICE_TO_COURSE = {price_id: key for price_id, key in (
    (os.environ.get("STRIPE_PRICE_SINGLE", ""), "MER-DEA-001"),
    (os.environ.get("STRIPE_PRICE_SUBSCRIPTION_FOUNDER", "").strip(), "SUBSCRIPTION"),
    (os.environ.get("STRIPE_PRICE_SUBSCRIPTION", ""), "SUBSCRIPTION"),
    (os.environ.get("STRIPE_PRICE_SERIES", ""), "SERIES"),
) if price_id}

# The annual Payment Link the members area offers. The site's links are in landing-page/.
DEFAULT_SUBSCRIPTION_LINK = "https://buy.stripe.com/fZufZgbse3BpcXE7TY73G01"
PRICE_RISE_DAY = datetime(2027, 1, 1, tzinfo=followup.UK)


def subscription_link() -> str:
    return (os.environ.get("STRIPE_LINK_SUBSCRIPTION", "").strip() or DEFAULT_SUBSCRIPTION_LINK)


def upsell_banner(now: datetime | None = None) -> str:
    """The annual offer shown to single-course buyers on My CPD, at the price checkout
    charges (read from Stripe, as the follow-up emails do). If the price cannot be read,
    or is not £79 or £99, no banner: the page never names a price checkout might not charge."""
    now = now or datetime.now(followup.UK)
    annual = followup.annual_price_gbp(now)
    if annual not in followup.ANNUAL_PRICES:
        return ""
    rise = ""
    if annual == 79 and now < PRICE_RISE_DAY:
        rise = """
          <p style="font-size:13px;color:#ffffff;margin-bottom:20px;line-height:1.6">
            £79 a year until 31 December. £99 from 1 January 2027. Subscribe before then and you keep £79 for as long as you stay.
          </p>"""
    return f"""
        <div style="background:linear-gradient(135deg,#0D1F0E,#1a2f1b);border-radius:12px;
                    padding:28px 32px;margin-bottom:28px;color:white;">
          <div style="font-size:11px;font-weight:700;letter-spacing:1px;
                      text-transform:uppercase;color:#D4FF00;margin-bottom:8px">
            Annual access
          </div>
          <div style="font-size:20px;font-weight:800;margin-bottom:8px">
            The whole library for £{annual} a year.
          </div>
          <p style="font-size:14px;color:#D4FF00;margin-bottom:20px;line-height:1.6">
            An annual subscription gives you every course in the library, DEA, Retrofit Assessor
            and cross-strand, plus every new course added during your year.
          </p>{rise}
          <a href="{_esc(subscription_link())}"
             style="display:inline-block;background:#d4ff00;color:#0D1F0E;padding:12px 24px;
                    border-radius:8px;text-decoration:none;font-weight:800;font-size:14px">
            Upgrade to Annual, £{annual} a year →
          </a>
        </div>"""


# ── Helpers ────────────────────────────────────────────────────────────────────

def get_or_create_member(email: str, name: str, stripe_customer_id: str, plan: str):
    result = supabase.table("members").select("*").eq("email", email).execute()
    if result.data:
        member = result.data[0]
        # Update plan if upgrading to subscription — always update by email to be safe
        if plan == "subscription" and member["plan"] != "subscription":
            supabase.table("members").update({
                "plan": "subscription",
                "stripe_customer_id": stripe_customer_id,
            }).eq("email", email).execute()
            # Re-fetch to return the updated record
            updated = supabase.table("members").select("*").eq("email", email).execute()
            return updated.data[0]
        return member
    else:
        new_member = {
            "email": email,
            "name": name,
            "plan": plan,
            "stripe_customer_id": stripe_customer_id,
        }
        result = supabase.table("members").insert(new_member).execute()
        return result.data[0]


def log_purchase(member_id: str, course_id: str, session_id: str, amount: float, series_id: str = ""):
    """One row per course bought. A series purchase makes one row per part, all with the
    same session id, which needs migrations/2026-10-29_series.sql to have been run."""
    row = {
        "member_id": member_id,
        "course_id": course_id,
        "stripe_session_id": session_id,
        "amount_gbp": amount / 100,
    }
    if series_id:
        row["series_id"] = series_id
    supabase.table("purchases").insert(row).execute()


def create_completion_token(member_id: str, course_id: str) -> str:
    token = secrets.token_urlsafe(32)
    supabase.table("completions").insert({
        "member_id": member_id,
        "course_id": course_id,
        "completion_token": token,
    }).execute()
    return token


def ensure_completion_token(member_id: str, course_id: str) -> str | None:
    """The member's unused completion token for this course, made now if there is none.
    Returns None when the course is already completed, so a second purchase or a resend
    can never lead to a second certificate. A subscriber's dashboard makes tokens for
    the whole library, so a purchase must reuse that token rather than add another."""
    rows = supabase.table("completions").select("*").eq("member_id", member_id).eq(
        "course_id", course_id).execute().data or []
    unused = [r for r in rows if not r.get("completed_at") and r.get("completion_token")]
    if unused:
        return unused[0]["completion_token"]
    if rows:
        return None
    return create_completion_token(member_id, course_id)


def next_cert_number() -> str:
    year = datetime.now(timezone.utc).year
    result = supabase.table("certificates").select("cert_number").like(
        "cert_number", f"MER-{year}-%"
    ).order("cert_number", desc=True).limit(1).execute()
    if result.data:
        last = result.data[0]["cert_number"]
        n = int(last.split("-")[-1]) + 1
    else:
        n = 1
    return f"MER-{year}-{n:04d}"


# ── Stripe webhook ─────────────────────────────────────────────────────────────

@app.post("/stripe-webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig, WEBHOOK_SECRET)
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    etype = event["type"]
    obj = event["data"]["object"]
    if etype == "checkout.session.completed":
        try:
            await handle_checkout(obj)
        finally:
            referrals.on_checkout(supabase, obj)  # refer a colleague: see referrals.py
    elif etype in ("customer.subscription.created", "customer.subscription.updated",
                   "customer.subscription.deleted"):
        sync_subscription(obj)
    elif etype in ("invoice.paid", "invoice.payment_succeeded"):
        sub_id = _invoice_subscription_id(obj)
        if sub_id:
            sync_subscription(stripe.Subscription.retrieve(sub_id))
    elif etype == "invoice.payment_failed":
        sub_id = _invoice_subscription_id(obj)
        print(f"ACTION NEEDED: renewal payment failed for customer {_g(obj, 'customer')} "
              f"(subscription {sub_id}, invoice {_g(obj, 'id')}). Stripe will retry; "
              f"access continues until Stripe cancels the subscription.")

    return {"status": "ok"}


# ── Subscription lifecycle ─────────────────────────────────────────────────────
# Access for subscribers follows Stripe: members.subscription_expires_at is set from the
# subscription's current period end (plus a short grace period, in case an event is late)
# and is set to the end date when Stripe ends the subscription. A subscriber with no
# expiry recorded yet keeps access, so a paying customer is never locked out because the
# record has not been synced; use Admin → Members → "Sync from Stripe" to fill it in.

SUB_GRACE_DAYS = 7
_LIVE_STATUSES = {"active", "trialing", "past_due"}


def _g(obj, key, default=None):
    """Read a field from a Stripe object or a plain dict."""
    if obj is None:
        return default
    try:
        v = obj.get(key, default)
    except AttributeError:
        v = getattr(obj, key, default)
    return default if v is None else v


def _period_end(sub):
    """Current period end as a Unix timestamp. Newer Stripe API versions keep it on the
    subscription items rather than the subscription itself."""
    end = _g(sub, "current_period_end")
    if end:
        return end
    items = _g(_g(sub, "items", {}), "data", []) or []
    ends = [_g(i, "current_period_end") for i in items if _g(i, "current_period_end")]
    return max(ends) if ends else None


def _invoice_subscription_id(invoice):
    sub = _g(invoice, "subscription")
    if not sub:  # newer API versions
        sub = _g(_g(_g(invoice, "parent", {}), "subscription_details", {}), "subscription")
    if sub and not isinstance(sub, str):
        sub = _g(sub, "id")
    return sub or None


def subscription_active(member: dict) -> bool:
    """True if this member currently has subscriber access."""
    if (member or {}).get("plan") != "subscription":
        return False
    exp = member.get("subscription_expires_at")
    if not exp:
        return True
    try:
        when = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when > datetime.now(timezone.utc)


def _member_for_customer(customer_id: str):
    if not customer_id:
        return None
    res = supabase.table("members").select("*").eq("stripe_customer_id", customer_id).execute()
    if res.data:
        return res.data[0]
    try:
        email = (_g(stripe.Customer.retrieve(customer_id), "email", "") or "").strip().lower()
    except stripe.error.StripeError as e:
        print(f"Could not look up Stripe customer {customer_id}: {e}")
        return None
    if not email:
        return None
    res = supabase.table("members").select("*").eq("email", email).execute()
    return res.data[0] if res.data else None


def sync_subscription(sub) -> dict | None:
    """Bring one member's subscriber access into line with a Stripe subscription."""
    customer_id = _g(sub, "customer", "")
    if customer_id and not isinstance(customer_id, str):
        customer_id = _g(customer_id, "id", "")
    status = _g(sub, "status", "")
    if status in _LIVE_STATUSES:
        end = _period_end(sub)
        expires = (datetime.fromtimestamp(end, timezone.utc) + timedelta(days=SUB_GRACE_DAYS)) if end else None
    elif status == "incomplete":
        print(f"Subscription {_g(sub, 'id')} for {customer_id} is incomplete (first payment not made); no change.")
        return None
    else:  # canceled, unpaid, incomplete_expired, paused
        ended = _g(sub, "ended_at") or _g(sub, "canceled_at")
        expires = datetime.fromtimestamp(ended, timezone.utc) if ended else datetime.now(timezone.utc)

    member = _member_for_customer(customer_id)
    if not member:
        print(f"ACTION NEEDED: Stripe subscription {_g(sub, 'id')} ({status}) for customer "
              f"{customer_id} matches no member. Check the customer's email in Stripe.")
        return None

    update = {"stripe_customer_id": customer_id,
              "subscription_expires_at": expires.isoformat() if expires else None}
    if status in _LIVE_STATUSES:
        update["plan"] = "subscription"
    elif member.get("plan") != "subscription":
        update.pop("subscription_expires_at")  # a single-course buyer's record is left alone
    supabase.table("members").update(update).eq("id", member["id"]).execute()
    print(f"Subscription {_g(sub, 'id')} for member {member['id']}: {status}, "
          f"access until {update.get('subscription_expires_at') or 'unchanged'}")
    return update


def _series_for_session(session, client_ref: str) -> str:
    """Which series a series-price checkout is for: the buy link's client_reference_id
    (the site's convention) or the session's metadata "series" (a Payment Link can carry
    that instead). '' if neither names a series that is complete in the catalogue."""
    meta = _g(session, "metadata", {}) or {}
    for ref in (client_ref, str(_g(meta, "series", "") or "")):
        if ref and series_courses(ref):
            return ref
    return ""


def _keys_for_checkout(session, line_items, client_ref: str) -> tuple[list[str], str, str]:
    """What a checkout session bought, as catalogue keys: (keys, plan, series_id).
    A series price expands to the series' course ids. A series price whose reference
    cannot be resolved yields the sentinel key "SERIES", so the payment is still recorded
    and flagged for Matt rather than lost."""
    keys: list[str] = []
    plan, series_id = "single", ""
    for item in line_items:
        course_key = PRICE_TO_COURSE.get(item.price.id, "")
        if course_key == "SUBSCRIPTION":
            plan = "subscription"
            keys.append(course_key)
        elif course_key == "SERIES":
            series_id = _series_for_session(session, client_ref)
            keys.extend(series_courses(series_id) or ["SERIES"])
        elif client_ref and client_ref in COURSES:
            # client_reference_id set on the buy link — use it directly
            keys.append(client_ref)
        elif course_key:
            keys.append(course_key)
    return keys, plan, series_id


def _course_email_kwargs(course_id: str, held: list[str] | None = None) -> dict:
    """The file and series details send_course_email needs for one course."""
    entry = COURSES.get(course_id, {})
    s = SERIES.get(entry.get("series", ""))
    return {
        "pdf_url": _pdf_url(course_id),
        "notes_url": _notes_url(course_id) if _is_deck(course_id) else None,
        "series_title": s["title"] if s else None,
        "part": entry.get("part") if s else None,
        "parts_total": len(s["courses"]) if s else None,
        "held_parts": held or None,
    }


def _mark_emailed(session_id: str, course_id: str) -> None:
    """Note on the purchase row that its email has gone, so a repeat delivery of the
    event skips it. Best effort: the email is already sent, and a missing column (the
    series migration not run yet) must not turn one sent email into a failed webhook."""
    try:
        supabase.table("purchases").update({
            "emailed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("stripe_session_id", session_id).eq("course_id", course_id).execute()
    except Exception as e:
        print(f"Could not mark {course_id} as emailed for session {session_id}: {e}")


async def handle_checkout(session):
    customer_details = getattr(session, "customer_details", None) or {}
    email = ((getattr(customer_details, "email", None) or customer_details.get("email", "")) if customer_details else "").strip().lower()
    name = (getattr(customer_details, "name", None) or customer_details.get("name", "")) if customer_details else ""
    name = name or (email.split("@")[0].title() if email else "")
    stripe_customer_id = getattr(session, "customer", "") or ""
    session_id = getattr(session, "id", None) or session["id"]
    amount = getattr(session, "amount_total", 0) or 0

    # Stripe delivers an event again if it did not get a quick 200, and this handler can
    # fail part-way through a series. Each part is recorded before its email goes, and
    # marked once the email has gone, so a repeat delivery picks up exactly the parts that
    # are not yet done; a part is not re-sent once its emailed_at mark is recorded.
    recorded = _order_purchases(session_id)
    on_file = {p.get("course_id") for p in recorded}
    emailed = {p.get("course_id") for p in recorded if p.get("emailed_at")}

    refresh_catalogue()

    # Determine what was purchased
    # client_reference_id carries the course ID set by the buy link (e.g. MER-DEA-001)
    # or, on the series link, the series id (e.g. FW-INSULATION)
    client_ref = getattr(session, "client_reference_id", None) or ""
    line_items = stripe.checkout.Session.list_line_items(session_id, limit=5)
    course_keys, plan, series_id = _keys_for_checkout(session, line_items.data, client_ref)
    print(f"Checkout: email={email}, client_ref={client_ref}, course_keys={course_keys}")

    if not email:
        print(f"No email in session {session_id} — skipping")
        return
    if not course_keys:
        print(f"ACTION NEEDED: session {session_id} paid for a price this app does not know "
              f"(client_reference_id={client_ref!r}, amount {amount}). Check STRIPE_PRICE_* in "
              f"Railway; no course was recorded or sent.")
        if not _g(session, "subscription"):
            # Stop here: creating the member first left an account with nothing in it. A
            # subscription still gets its member, so the subscription events can find it.
            return

    giveaway_order = (_is_free_single_order(amount, plan, course_keys, series_id)
                      and giveaway_open(course_keys[0], _session_time(session)))
    if not recorded and _is_free_single_order(amount, plan, course_keys, series_id) \
            and had_free_course(email, except_session=session_id, course=course_keys[0],
                                when=_session_time(session)):
        # A second free course for the same address: not recorded, not sent. /thanks tells
        # the buyer. Nothing was charged, so there is nothing to refund.
        print(f"FREE COURSE REFUSED: session {session_id} is a second free course "
              f"({course_keys[0]}) for an address that has already had one. Nothing recorded or sent.")
        return

    todo = [k for k in course_keys if k not in emailed]
    if recorded and not todo:
        print(f"Checkout {session_id} is already recorded; ignoring the repeat delivery")
        return
    if recorded:
        print(f"ACTION NEEDED: checkout {session_id} was only partly handled last time "
              f"(done: {sorted(emailed) or 'none'}; recorded but not emailed: {sorted(on_file - emailed) or 'none'}). "
              f"Finishing it now: {todo}. Check the buyer has every email.")

    member = get_or_create_member(email, name, stripe_customer_id, plan)
    member_id = member["id"]

    if any(k in UNDER_REVIEW for k in course_keys):
        # The course may have been restored in the last few minutes: read the list again.
        refresh_catalogue(force=True)

    # A series is one payment for three courses: split it so the books add up.
    if series_id and course_keys == series_courses(series_id):
        amounts = _split_amount(amount, len(course_keys))
        held = [str(COURSES[k]["title"]) for k in course_keys if k in UNDER_REVIEW]
    else:
        amounts = [amount] * len(course_keys)
        held = []

    not_sent: list[str] = []
    for course_key, key_amount in zip(course_keys, amounts):
        if course_key in emailed:
            continue
        if course_key == "SERIES":
            # The series price was paid but no series could be worked out from the link.
            if "SERIES" not in on_file:
                log_purchase(member_id, "SERIES", session_id, key_amount)
            print(f"ACTION NEEDED: series price paid in session {session_id} but the series "
                  f"could not be identified (client_reference_id={client_ref!r}). Nothing was "
                  f"sent. Work out which series from the buyer's receipt, then send each part "
                  f"with Admin → Test purchase (email and course id; it records a £0 test row), "
                  f"or refund in Stripe.")
            continue
        course = COURSES.get(course_key)
        if not course:
            continue
        cid = str(course["course_id"])
        if cid == "SUBSCRIPTION":
            if cid not in on_file:
                log_purchase(member_id, "SUBSCRIPTION", session_id, key_amount)
            # Welcome email for subscription — no specific course PDF yet
            try:
                await send_course_email(
                    to_email=email,
                    to_name=name,
                    course_title="Your Meridian CPD Subscription",
                    course_id="SUBSCRIPTION",
                    pdf_url=None,
                    completion_link=None,
                    is_subscription=True,
                )
            except Exception as e:
                print(f"ACTION NEEDED: welcome email for session {session_id} failed: {e}")
                not_sent.append(cid)
                continue
            _mark_emailed(session_id, cid)
        elif cid in UNDER_REVIEW:
            # Should not happen (withdrawn courses have no buy button), but an old link could
            # still be used. Record the payment and do not send a withdrawn edition. For a
            # series the other parts go out and their emails say this one follows.
            if cid not in on_file:
                log_purchase(member_id, cid, session_id, key_amount, series_id)
            print(f"ACTION NEEDED: {cid} was bought while withdrawn for revision "
                  f"(session {session_id}). Nothing was sent. Contact the buyer or refund.")
        else:
            if cid not in on_file:
                log_purchase(member_id, cid, session_id, key_amount, series_id)
            token = ensure_completion_token(member_id, cid)
            completion_link = f"{BASE_URL}/complete/{token}" if token else None
            try:
                await send_course_email(
                    to_email=email,
                    to_name=name,
                    course_title=str(course["title"]),
                    course_id=cid,
                    completion_link=completion_link,
                    is_subscription=False,
                    offers=_giveaway_offers(email) if giveaway_order else "ask",
                    **_course_email_kwargs(cid, held),
                )
            except Exception as e:
                print(f"ACTION NEEDED: {cid} is recorded for session {session_id} but its email "
                      f"failed: {e}. Stripe will retry this event; if it keeps failing, send it with "
                      f"Admin → Test purchase (email and course id).")
                not_sent.append(cid)
                continue
            _mark_emailed(session_id, cid)

    if plan == "subscription":
        sub_id = _g(session, "subscription")
        if sub_id and not isinstance(sub_id, str):
            sub_id = _g(sub_id, "id")
        if sub_id:
            try:
                sync_subscription(stripe.Subscription.retrieve(sub_id))
            except Exception as e:  # the welcome email has gone; the subscription events will catch up
                print(f"Could not sync subscription {sub_id} at checkout: {e}")

    if not_sent:
        # A non-2xx makes Stripe deliver the event again; the parts already sent are
        # marked and will be skipped, so only these go out on the retry.
        raise RuntimeError(f"checkout {session_id}: email failed for {not_sent}; recorded, will retry")

    print(f"Handled checkout for {email}: {course_keys}")


# ── Correcting the email address on an order ───────────────────────────────────
# Stripe's checkout asks for the email address once, so a typo sends the course to an
# address nobody reads and the buyer is left with nothing. There are two ways back:
#   1. After paying, the payment links send buyers to /thanks (set in Stripe on each
#      payment link: After payment → redirect to
#      https://app.meridiancpd.co.uk/thanks?session_id={CHECKOUT_SESSION_ID}).
#      The page shows the address the course went to and lets the buyer correct it once,
#      within FIX_EMAIL_DAYS of buying. Everything is then sent again to the new address.
#      The checkout session ID in that link is known only to the buyer's browser, which is
#      what shows the order is theirs.
#   2. Admin → Members → Fix email, for anyone who writes in instead.

FIX_EMAIL_DAYS = 7
_EMAIL_RE = re.compile(r"^[^@\s<>\"'(),;:\[\]\\]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_SESSION_RE = re.compile(r"^cs_(live|test)_[A-Za-z0-9]{10,200}$")


def _clean_email(raw) -> str:
    return str(raw or "").strip().lower()


def _valid_email(email: str) -> bool:
    return len(email) <= 254 and ".." not in email and bool(_EMAIL_RE.match(email))


def _member(member_id: str):
    res = supabase.table("members").select("*").eq("id", member_id).execute()
    return res.data[0] if res.data else None


def _member_by_email(email: str):
    res = supabase.table("members").select("*").eq("email", email).execute()
    return res.data[0] if res.data else None


def _member_purchases(member_id: str) -> list:
    return supabase.table("purchases").select("*").eq("member_id", member_id).execute().data or []


def _order_purchases(session_id: str) -> list:
    return supabase.table("purchases").select("*").eq("stripe_session_id", session_id).execute().data or []


def _paid_session(session_id: str):
    """The completed Stripe checkout session with this ID, or None."""
    if not _SESSION_RE.match(session_id or ""):
        return None
    try:
        s = stripe.checkout.Session.retrieve(session_id)
    except stripe.error.StripeError as e:
        print(f"Could not read checkout session {session_id}: {e}")
        return None
    return s if _g(s, "status") == "complete" else None


def _session_email(s) -> str:
    return _clean_email(_g(_g(s, "customer_details", {}), "email", ""))


def _session_customer(s) -> str:
    cus = _g(s, "customer", "")
    if cus and not isinstance(cus, str):
        cus = _g(cus, "id", "")
    return cus or ""


def _within_fix_window(s) -> bool:
    return time.time() - float(_g(s, "created", 0) or 0) <= FIX_EMAIL_DAYS * 86400


def _real_customer(customer_id: str) -> bool:
    return bool(customer_id) and customer_id.startswith("cus_") and customer_id != "cus_test"


def move_orders(member: dict, purchases: list, new_email: str, rename_ok: bool,
                customer_id: str = "") -> dict:
    """Put these purchases (all belonging to `member`) under `new_email` and return the
    member record that now holds them.

    If nobody has the new address yet and rename_ok is true, the member's address is
    simply changed. Otherwise the purchases, any unused completion links for those
    courses and any subscription move to the member with the new address (created if
    needed); the old record keeps whatever else it had. Certificates already issued are
    never moved."""
    target = _member_by_email(new_email)
    if target and target["id"] == member["id"]:
        return member
    if not target and rename_ok:
        supabase.table("members").update({"email": new_email}).eq("id", member["id"]).execute()
        return {**member, "email": new_email}

    has_sub = any(p.get("course_id") == "SUBSCRIPTION" for p in purchases)
    if not target:
        target = supabase.table("members").insert({
            "email": new_email,
            "name": member.get("name") or "",
            "plan": "subscription" if has_sub else "single",
            "stripe_customer_id": customer_id or "",
        }).execute().data[0]

    for p in purchases:
        q = supabase.table("purchases").update({"member_id": target["id"]})
        q = q.eq("id", p["id"]) if p.get("id") else q.eq("stripe_session_id", p.get("stripe_session_id"))
        q.execute()
    for cid in {p.get("course_id") for p in purchases} - {"SUBSCRIPTION", None}:
        supabase.table("completions").update({"member_id": target["id"]}).eq(
            "member_id", member["id"]).eq("course_id", cid).is_("completed_at", "null").execute()

    if has_sub:
        upd = {"plan": "subscription"}
        if customer_id:
            upd["stripe_customer_id"] = customer_id
        if member.get("subscription_expires_at") and not target.get("subscription_expires_at"):
            upd["subscription_expires_at"] = member["subscription_expires_at"]
        supabase.table("members").update(upd).eq("id", target["id"]).execute()
        target = {**target, **upd}
        left = _member_purchases(member["id"])
        if not any(p.get("course_id") == "SUBSCRIPTION" for p in left):
            # This order is what made the old record a subscriber: undo that.
            undo = {"plan": "single", "subscription_expires_at": None}
            if not customer_id or member.get("stripe_customer_id") == customer_id:
                undo["stripe_customer_id"] = None
            supabase.table("members").update(undo).eq("id", member["id"]).execute()
    return target


def _update_stripe_email(customer_id: str, new_email: str) -> None:
    """Receipts, renewal notices and the billing portal follow the Stripe customer's email."""
    if not _real_customer(customer_id):
        return
    try:
        stripe.Customer.modify(customer_id, email=new_email)
    except stripe.error.StripeError as e:
        print(f"ACTION NEEDED: could not change the email on Stripe customer {customer_id}: {e}")


def _resync_customer(customer_id: str) -> None:
    if not _real_customer(customer_id):
        return
    try:
        for sub in stripe.Subscription.list(customer=customer_id, status="all", limit=10).auto_paging_iter():
            sync_subscription(sub)
    except stripe.error.StripeError as e:
        print(f"Could not re-sync subscriptions for {customer_id}: {e}")


async def resend_order_emails(member: dict, purchases: list) -> int:
    """Send the emails for these purchases again, to the member's current address.
    Reuses the unused completion link where there is one; a course already completed is
    sent without a completion link, so it cannot earn a second certificate."""
    refresh_catalogue()
    email = member["email"]
    name = member.get("name") or email.split("@")[0].title()
    sent = 0
    for cid in dict.fromkeys(p.get("course_id") for p in purchases if p.get("course_id")):
        course = COURSES.get(cid)
        if not course or cid in UNDER_REVIEW:
            continue
        if cid == "SUBSCRIPTION":
            await send_course_email(to_email=email, to_name=name, course_title="Your Meridian CPD Subscription",
                                    course_id="SUBSCRIPTION", pdf_url=None, completion_link=None,
                                    is_subscription=True)
        else:
            token = ensure_completion_token(member["id"], cid)
            link = f"{BASE_URL}/complete/{token}" if token else None
            await send_course_email(to_email=email, to_name=name, course_title=str(course["title"]),
                                    course_id=cid, completion_link=link, is_subscription=False,
                                    offers=_giveaway_offers(email) if any(
                                        p.get("course_id") == cid and _is_giveaway_row(p) for p in purchases) else "ask",
                                    **_course_email_kwargs(cid))
        sent += 1
    return sent


def _customer_page(title: str, inner: str, status_code: int = 200, refresh_url: str = "") -> HTMLResponse:
    refresh = f'<meta http-equiv="refresh" content="3;url={_esc(refresh_url)}">' if refresh_url else ""
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="en"><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)} — Meridian CPD</title>{refresh}
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #F5F5F0;
       color: #1f2a20; padding: 40px 16px; line-height: 1.55; }}
.card {{ background: white; border-radius: 14px; padding: 32px 28px; max-width: 520px; margin: 0 auto;
         box-shadow: 0 4px 24px rgba(0,0,0,0.08); }}
h1 {{ font-size: 22px; color: #0D1F0E; margin-bottom: 12px; }}
h2 {{ font-size: 16px; color: #0D1F0E; margin: 28px 0 8px; }}
p {{ font-size: 15px; margin-bottom: 12px; }}
.addr {{ font-size: 18px; font-weight: 700; color: #0D1F0E; background: #f7ffd6; border: 2px solid #8db600;
         border-radius: 8px; padding: 12px 14px; margin: 4px 0 14px; word-break: break-all; }}
.small {{ font-size: 13px; color: #5C6B5D; }}
.ok {{ background: #f0fdf4; border: 1px solid #86efac; color: #15803d; padding: 12px 14px; border-radius: 8px;
       font-size: 14px; margin-bottom: 16px; }}
.err {{ background: #fef2f2; border: 1px solid #fca5a5; color: #b91c1c; padding: 12px 14px; border-radius: 8px;
        font-size: 14px; margin-bottom: 16px; }}
label {{ display: block; font-size: 13px; font-weight: 600; color: #374151; margin: 12px 0 6px; }}
input[type=email] {{ width: 100%; padding: 12px 14px; font-size: 16px; border: 1.5px solid #d1d5db; border-radius: 8px; }}
button {{ margin-top: 16px; width: 100%; padding: 13px; background: #0D1F0E; color: white; font-size: 15px;
          font-weight: 700; border: none; border-radius: 8px; cursor: pointer; }}
button:hover {{ background: #D4FF00; color: #0D1F0E; }}
a {{ color: #4d7c0f; }}
.foot {{ margin-top: 28px; border-top: 1px solid #efefe8; padding-top: 16px; }}
</style></head><body><div class="card">{_logo()}{inner}
<p class="small foot">Your courses and certificates are always in <a href="{BASE_URL}/my-cpd">My CPD</a>.
Questions: <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> ·
<a href="{SITE_URL}">meridiancpd.co.uk</a></p></div></body></html>""", status_code=status_code)


def _order_what(purchases: list) -> str:
    ids = list(dict.fromkeys(p.get("course_id") for p in purchases if p.get("course_id")))
    if "SUBSCRIPTION" in ids:
        return "your subscription details"
    if "SERIES" in ids:
        return "your order"
    # Series wording only for a series order: the rows say so (series_id), or every part
    # of a series is on the order. A course bought on its own that also belongs to a
    # series (MER-ALL-018 today) is just a course.
    bought_as = {p.get("series_id") for p in purchases if p.get("series_id")}
    sid = next(iter(bought_as)) if len(bought_as) == 1 else next(
        (k for k, s in SERIES.items() if set(ids) == set(s["courses"])), "")
    s = SERIES.get(sid)
    if s and len(ids) >= len(s["courses"]):
        return f"the {_n(len(ids), 'course')} in <strong>{_esc(s['title'])}</strong>"
    if s:
        return f"the first {_n(len(ids), 'course')} of <strong>{_esc(s['title'])}</strong> (the rest follow shortly)"
    titles = [str(COURSES.get(c, {}).get("title", c)) for c in ids]
    return ("your course, <strong>" + _esc(titles[0]) + "</strong>,") if len(titles) == 1 else "your courses"


def _thanks_page(s, purchases: list, member: dict, notice: str = "", status_code: int = 200) -> HTMLResponse:
    email = member.get("email") or ""
    corrected = email != _session_email(s)
    note = f'<div class="err">{notice}</div>' if notice else ""
    if corrected:
        fix = ("<p class='small'>The address on this order has already been corrected once. If it is still "
               "not right, email <a href='mailto:hello@meridiancpd.co.uk'>hello@meridiancpd.co.uk</a> and "
               "we will put it right.</p>")
    elif not _within_fix_window(s):
        fix = ("<p class='small'>If that address is wrong, email "
               "<a href='mailto:hello@meridiancpd.co.uk'>hello@meridiancpd.co.uk</a> and we will put it right.</p>")
    else:
        fix = f"""
  <h2>Is that address wrong?</h2>
  <p>If you mistyped it, enter the right address below and we will send everything again to that address
  instead. You can do this once.</p>
  <form method="post" action="/thanks/email">
    <input type="hidden" name="session_id" value="{_esc(_g(s, 'id', ''))}">
    <label for="email">Correct email address</label>
    <input type="email" id="email" name="email" required autocomplete="email">
    <label for="email2">Type it again</label>
    <input type="email" id="email2" name="email2" required autocomplete="off">
    <button type="submit">Send it to this address instead</button>
  </form>"""
    ask = ""
    if member.get("marketing_consent") is None and email:
        # Asked here as well as in the course email. Nothing is recorded until a button is pressed.
        tok = consent_token(email)
        btn = lambda value, label, primary: (
            f'<form method="post" action="/my-cpd/consent/{value}" style="margin:0;flex:1">'
            f'<input type="hidden" name="email" value="{_esc(email)}"><input type="hidden" name="token" value="{_esc(tok)}">'
            f'<button type="submit" style="margin-top:0;{"" if primary else "background:white;color:#0D1F0E;border:2px solid #0D1F0E"}">{label}</button></form>')
        ask = f"""
  <h2>Hear about new courses?</h2>
  <p class="small">Now and then we add courses and tools for assessors. Would you like an email when we do?
  Only if you say yes, and you can change your mind at any time.</p>
  <div style="display:flex;gap:10px">{btn("yes", "Yes, keep me posted", True)}{btn("no", "No thanks", False)}</div>"""
    if email and any(_is_giveaway_row(p) for p in purchases):
        # The claim form has already said we will email them, so do not ask as if we had not.
        ask = "" if _giveaway_offers(email) == "none" else f"""
  <h2>Emails from Meridian</h2>
  <p class="small">We'll email you now and then about Meridian courses and membership. If you'd rather we
  didn't, <a href="{_esc(outreach.unsubscribe_url(email))}">stop these emails</a>.</p>"""
    start = ""
    if _thanks_signin_open(s, purchases, member):
        start = f"""
  <h2>Start now</h2>
  <p>Your courses are in My CPD. Sign in here now; there is no need to open the email first.</p>
  <form method="post" action="/thanks/signin">
    <input type="hidden" name="session_id" value="{_esc(_g(s, 'id', ''))}">
    <button type="submit">Go to My CPD</button>
  </form>"""
    offer = ""
    if any(_is_giveaway_row(p) for p in purchases) and member.get("plan") != "subscription":
        line = ("Annual membership is £79 a year until 31 December. £99 from 1 January 2027. Subscribe before "
                "then and you keep £79 for as long as you stay." if _now_uk() < FOUNDER_PRICE_ENDS else
                "Annual membership gives you every course in the library.")
        offer = f"""
  <h2>The rest of the library</h2>
  <p>{line}</p>
  <p><a href="{SITE_URL}/#offer">See annual membership</a></p>"""
    return _customer_page("Thank you", f"""
  <h1>Thank you for your order</h1>
  {note}
  <p>We have emailed {_order_what(purchases)} to:</p>
  <div class="addr">{_esc(email)}</div>
  <p class="small">It should arrive within a few minutes. If you cannot see it, check your junk or spam folder.</p>
  {start}
  {offer}
  {ask}
  {fix}""", status_code=status_code)


# ── Sign in from the thank-you page ────────────────────────────────────────────
# The checkout session id in the /thanks link is known only to the buyer's browser (Stripe
# puts it there after payment) and is verified with Stripe as a completed session, so it
# can stand in for the emailed sign-in link once: the button mints the same session the
# magic link does, for the member the order belongs to, within FIX_EMAIL_DAYS of buying,
# and marks the order's purchase rows (purchases.thanks_signin_at, see
# migrations/2026-11-07_platform_phase_1.sql) so it cannot be used again.

THANKS_SIGNIN_JOIN_SECONDS = 15 * 60


def _order_made_the_account(s, member: dict, purchases: list) -> bool:
    """True only when this checkout is what created the member's record: every purchase
    the member has is from this session, they hold no certificates, and the record was
    made at the time of the session. The webhook attaches any checkout to the existing
    member with that email, so without this a £0 checkout typed with someone else's
    address would sign the buyer in as that member."""
    sid = _g(s, "id", "")
    if not purchases or not sid:
        return False
    if any(p.get("stripe_session_id") != sid for p in _member_purchases(member["id"])):
        return False
    if supabase.table("certificates").select("id").eq("member_id", member["id"]).execute().data:
        return False
    joined = member.get("joined_at")
    if not joined:
        return False  # no record of when the account was made: fail closed
    try:
        when = datetime.fromisoformat(str(joined).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if abs(when.timestamp() - float(_g(s, "created", 0) or 0)) > THANKS_SIGNIN_JOIN_SECONDS:
        return False
    return True


def _thanks_signin_open(s, purchases: list, member: dict) -> bool:
    return (bool(purchases) and bool(member) and _within_fix_window(s)
            and not any(p.get("thanks_signin_at") for p in purchases)
            and _order_made_the_account(s, member, purchases))


@app.post("/thanks/signin", response_class=HTMLResponse)
async def order_signin(request: Request):
    form = await request.form()
    sid = _session_id_from(form.get("session_id"))
    s = _paid_session(sid)
    purchases = _order_purchases(sid) if s else []
    member = _member(purchases[0]["member_id"]) if purchases else None
    if not s or not member:
        return _customer_page("Order not found", f"""
  <h1>We could not sign you in</h1>
  <p>We could not find this order. Sign in at <a href="{BASE_URL}/my-cpd">My CPD</a> and we will email you a link.</p>""",
            status_code=404)
    if not _thanks_signin_open(s, purchases, member):
        return _customer_page("Sign in", f"""
  <h1>Sign in from My CPD</h1>
  <p>This button works once, in the week after you buy. Sign in at <a href="{BASE_URL}/my-cpd">My CPD</a> with
  <strong>{_esc(member.get('email') or '')}</strong> and we will email you a link.</p>""", status_code=400)
    try:
        marked = supabase.table("purchases").update({
            "thanks_signin_at": datetime.now(timezone.utc).isoformat(),
        }).eq("stripe_session_id", sid).is_("thanks_signin_at", "null").execute().data
        if not marked:
            raise RuntimeError("no purchase row was marked (already used?)")
    except Exception as e:
        # Most likely the migration has not been run: never sign anyone in without the mark.
        print(f"ACTION NEEDED: could not mark order {sid} as used for sign-in (run migrations/2026-11-07_platform_phase_1.sql?): {e}")
        return _customer_page("Sign in", f"""
  <h1>Sign in from My CPD</h1>
  <p>We could not sign you in from this page just now. Sign in at <a href="{BASE_URL}/my-cpd">My CPD</a> with
  <strong>{_esc(member.get('email') or '')}</strong> and we will email you a link.</p>""", status_code=503)
    print(f"Order {sid}: buyer signed in from the thank-you page")
    return _signed_in(member["email"])


def _session_id_from(raw) -> str:
    return str(raw or "").strip()


@app.get("/thanks", response_class=HTMLResponse)
async def order_thanks(request: Request):
    """Where the payment links send buyers after paying."""
    sid = _session_id_from(request.query_params.get("session_id"))
    tries = request.query_params.get("n", "0")
    tries = int(tries) if tries.isdigit() else 0
    s = _paid_session(sid)
    if not s:
        return _customer_page("Thank you", """
  <h1>Thank you</h1>
  <p>We could not find the details of this order. If you have just paid, your course is on its way
  by email.</p>
  <p>If nothing arrives within 15 minutes (check your junk folder too), email
  <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> with your name and the time you
  bought, and we will sort it out.</p>""", status_code=404)

    purchases = _order_purchases(sid)
    if not purchases and _refused_free_order(s):
        ref = str(_g(s, "client_reference_id", "") or "").upper()
        return _free_course_used_page(_session_email(s), ref, ordered=True)
    if not purchases:
        # Stripe sends the buyer here and tells this app about the order separately, usually
        # within seconds. Wait for it rather than show an empty page.
        if tries < 20:
            return _customer_page("Finishing your order", """
  <h1>Finishing your order…</h1>
  <p>Your payment has gone through. We are setting up your course now; this page will update in a moment.</p>""",
                refresh_url=f"/thanks?session_id={sid}&n={tries + 1}")
        print(f"ACTION NEEDED: buyer is waiting on /thanks but order {sid} has not been recorded.")
        return _customer_page("Thank you", """
  <h1>Thank you for your order</h1>
  <p>Your payment has gone through, but setting up your course is taking longer than usual.
  Your email will follow shortly.</p>
  <p>If nothing arrives within 15 minutes, email
  <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> and we will send it straight away.</p>""")

    member = _member(purchases[0]["member_id"]) or {}
    page = _thanks_page(s, purchases, member)
    if meta_capi.server_enabled() and meta_capi.consented(request):
        # Lead (free course) or Purchase, server side only; see meta_capi.py.
        ev = meta_capi.order_event(s, purchases, member.get("email") or _session_email(s), request, _g)
        page.background = BackgroundTask(meta_capi.send, [ev])
    return page


# ── Buy links that name the course (/buy/<course or series id>) ────────────────
# A Payment Link shows the same product name ("£19.99 course") whichever course the buy
# button was for, so a buyer cannot see on Stripe's page what they are paying for. With
# CHECKOUT_SESSIONS=on, /buy/MER-ALL-022 makes a Checkout Session on the same £19.99
# price (STRIPE_PRICE_SINGLE; /buy/FW-HEATING on STRIPE_PRICE_SERIES) with the course or
# series named above the Pay button, and the same client_reference_id the Payment Link
# carries, so the webhook records the sale exactly as before. Off (the default), or if
# Stripe refuses the session, /buy sends the buyer to the Payment Link they get today.
# No price, product or Payment Link is created or changed. The annual subscription is not
# sold here: its buttons stay on its own Payment Link.
PAYMENT_LINK_SINGLE = "https://buy.stripe.com/9B6bJ0bsefk72j02zE73G00"
PAYMENT_LINK_SERIES = "https://buy.stripe.com/7sYaEWfIu8VJ7Dkdei73G02"


def checkout_sessions_on() -> bool:
    return os.environ.get("CHECKOUT_SESSIONS", "off").strip().lower() == "on"


def _buy_item(key: str) -> tuple[str, str]:
    """('course' | 'series' | '', the catalogue key) for a /buy id that is on sale."""
    key = (key or "").strip().upper()
    if key in SERIES and series_courses(key) and not any(k in UNDER_REVIEW for k in series_courses(key)):
        return "series", key
    if key in COURSES and key != "SUBSCRIPTION" and key not in UNDER_REVIEW:
        return "course", key
    return "", key


def buy_message(kind: str, key: str) -> str:
    """The line Stripe shows above the Pay button."""
    if kind == "series":
        s = SERIES[key]
        parts = "; ".join(f"Part {i}: {_short_course_title(COURSES[k]['title'])}"
                          for i, k in enumerate(s["courses"], 1))
        return f"You are buying {s['title']}, all three parts. {parts}."
    return f"You are buying one course: {COURSES[key]['title']} ({key})."


def _short_course_title(title: str) -> str:
    """'Heating Series, Part 1: How Heat Pumps Work' -> 'How Heat Pumps Work'."""
    return re.sub(r"^.*Series, Part \d+:\s*", "", str(title))


def _payment_link_url(kind: str, key: str, code: str = "") -> str:
    params = {"client_reference_id": key}
    if kind == "course" and code:
        params["prefilled_promo_code"] = code
    base = PAYMENT_LINK_SERIES if kind == "series" else PAYMENT_LINK_SINGLE
    return base + "?" + urlencode(params)


def _promotion_code_id(code: str) -> str:
    """The id of an active Stripe promotion code (read only), or '' if there is none."""
    try:
        found = stripe.PromotionCode.list(code=code, active=True, limit=1)
        data = _g(found, "data", []) or []
        return str(_g(data[0], "id", "") or "") if data else ""
    except Exception as e:
        print(f"Could not look up promotion code {code!r}: {e}")
        return ""


def checkout_session_params(kind: str, key: str, code: str = "") -> dict:
    """The Checkout Session for one course or one series, on the existing price."""
    price = os.environ.get("STRIPE_PRICE_SERIES" if kind == "series" else "STRIPE_PRICE_SINGLE", "")
    cancel = (f"{SITE_URL}/courses.html#{key.lower()}" if kind == "series"
              else f"{SITE_URL}/courses.html?open={key}")
    params = {
        "mode": "payment",
        "line_items": [{"price": price, "quantity": 1}],
        "client_reference_id": key,
        "metadata": {"series": key} if kind == "series" else {"course_id": key},
        "custom_text": {"submit": {"message": buy_message(kind, key)}},
        "success_url": f"{APP_URL}/thanks?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": cancel,
        "customer_creation": "always",
        "name_collection": {"individual": {"enabled": True}},
    }
    promo = _promotion_code_id(code) if (kind == "course" and code) else ""
    if promo:
        params["discounts"] = [{"promotion_code": promo}]
    else:
        params["allow_promotion_codes"] = True
    return params


@app.get("/buy/{key}")
async def buy(key: str, code: str = ""):
    kind, key = _buy_item(key)
    if not kind:
        return RedirectResponse(f"{SITE_URL}/courses.html", status_code=302)
    code = re.sub(r"[^A-Za-z0-9_-]", "", code or "")[:40].upper()
    if kind == "course" and code and code == FREE_CODE.upper():
        # The free course is claimed with the email first (/free), once per person.
        return RedirectResponse(f"{APP_URL}/free/{key}", status_code=302)
    price_var = "STRIPE_PRICE_SERIES" if kind == "series" else "STRIPE_PRICE_SINGLE"
    if checkout_sessions_on() and os.environ.get(price_var, ""):
        try:
            s = stripe.checkout.Session.create(**checkout_session_params(kind, key, code))
            url = str(_g(s, "url", "") or "")
            if url:
                return RedirectResponse(url, status_code=303)
        except Exception as e:
            print(f"ACTION NEEDED: could not start a checkout for {key} ({type(e).__name__}: {e}); "
                  f"sent the buyer to the Payment Link instead.")
    return RedirectResponse(_payment_link_url(kind, key, code), status_code=302)


# ── The free course, once per person (board row mer-free-code-reuse) ─────────────
# MERIDIAN10 is a Stripe promotion code for one £19.99 course. Every checkout makes a new
# Stripe customer, so Stripe's own "once per customer" limit never sees a returning buyer,
# and the same address could take free course after free course. Two checks close that:
#   1. /free/<course id> asks for the email first, turns away an address that has already
#      had a free course, and opens the checkout with that address fixed and the discount
#      applied here (no code typed at Stripe on this route).
#   2. The webhook backstop: a £0 single-course order from an address that already has a
#      £0 course from an earlier order is not recorded or sent, and /thanks says why. This
#      also covers the Payment Links, where a code can still be typed at Stripe.
# A different address each time gets past both; that is a limit of any email check.

def _is_free_course_row(p: dict) -> bool:
    """A real (not admin test) £0 purchase of one single course."""
    cid = str(p.get("course_id") or "")
    if not cid or cid in ("SUBSCRIPTION", "SERIES") or p.get("series_id"):
        return False
    if _is_test_purchase(p):
        return False
    try:
        return float(p.get("amount_gbp") or 0) == 0
    except (TypeError, ValueError):
        return False


# ── The giveaway: one named course, free to anyone, between two dates ─────────────
# While it is open, everyone can claim the giveaway course once, whether or not they have
# had their free course already, and claiming it does not use the free course up. It opens
# and closes by the clock; after it closes, /free/<that course> says so. A checkout begun
# before the close still counts if it is completed after it. GIVEAWAY_COURSE="" (or "off")
# in Railway stops it at once.
_UK = followup.UK


def _uk_time(name: str, default: str) -> datetime:
    raw = os.environ.get(name, "").strip() or default
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        print(f"ACTION NEEDED: {name}={raw!r} is not a date and time; using {default}")
        when = datetime.fromisoformat(default)
    return when if when.tzinfo else when.replace(tzinfo=_UK)


GIVEAWAY_COURSE = os.environ.get("GIVEAWAY_COURSE", "MER-ALL-020").strip().upper()
GIVEAWAY_FROM = _uk_time("GIVEAWAY_FROM", "2026-12-23T00:00:00")
GIVEAWAY_UNTIL = _uk_time("GIVEAWAY_UNTIL", "2026-12-29T00:00:00")   # exclusive: last day Mon 28 Dec
FOUNDER_PRICE_ENDS = datetime(2027, 1, 1, tzinfo=_UK)


def _now_uk() -> datetime:
    return datetime.now(_UK)


def giveaway_open(key: str, when: datetime | None = None) -> bool:
    return bool(key) and key == GIVEAWAY_COURSE and GIVEAWAY_FROM <= (when or _now_uk()) < GIVEAWAY_UNTIL


def giveaway_over(key: str) -> bool:
    return bool(key) and key == GIVEAWAY_COURSE and _now_uk() >= GIVEAWAY_UNTIL


def _session_time(s) -> datetime | None:
    """When the checkout was opened, so an order begun before the close is honoured."""
    try:
        created = float(_g(s, "created", 0) or 0)
    except (TypeError, ValueError):
        created = 0
    return datetime.fromtimestamp(created, _UK) if created else None


def _is_giveaway_row(p: dict) -> bool:
    """A £0 claim of the giveaway course made while it was open (a day's grace for a
    checkout finished late)."""
    if str(p.get("course_id") or "") != GIVEAWAY_COURSE or not _is_free_course_row(p):
        return False
    try:
        at = datetime.fromisoformat(str(p.get("purchased_at")).replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return GIVEAWAY_FROM <= at < GIVEAWAY_UNTIL + timedelta(days=1)


def _giveaway_offers(email: str) -> str:
    """What the emails and pages for a giveaway claim say about marketing. The claim form
    has already said we will email them, with a box to refuse. 'notice': say so again, with
    a way to stop. 'none': they have said no (or it cannot be checked), so say nothing."""
    try:
        member = _member_by_email(email) or {}
        said_no = member.get("marketing_consent") is False or outreach.is_suppressed(supabase, email)
    except Exception as e:
        print(f"Giveaway: could not read the email choice ({type(e).__name__})")
        return "none"
    return "none" if said_no else "notice"


GIVEAWAY_REFUSAL = "no emails: giveaway claim form"


def _carry_refusal(old_email: str, new_email: str) -> None:
    """A refusal ticked on the giveaway form follows the person to their corrected address.
    Only that refusal: a mistyped address that bounced says nothing about the right one."""
    rows = supabase.table("outreach_suppressed").select("reason").eq("email", old_email).execute().data or []
    if any(r.get("reason") == GIVEAWAY_REFUSAL for r in rows) and not outreach.is_suppressed(supabase, new_email):
        outreach.suppress(supabase, new_email, GIVEAWAY_REFUSAL)


def had_free_course(email: str, except_session: str = "", course: str = "", when: datetime | None = None) -> bool:
    """True if this address already holds a free course from an order other than
    except_session. For the giveaway course while it is open, only an earlier free copy of
    that same course counts; at any other time a giveaway claim does not count. If the
    database cannot be read, False: a genuine first-timer is never turned away because of
    an outage (the order is logged for checking)."""
    email = _clean_email(email)
    if not email:
        return False
    try:
        member = _member_by_email(email)
        if not member:
            return False
        rows = [p for p in _member_purchases(member["id"])
                if _is_free_course_row(p) and p.get("stripe_session_id") != except_session]
        if giveaway_open(course, when):
            return any(p.get("course_id") == course for p in rows)
        return any(not _is_giveaway_row(p) or p.get("course_id") == course for p in rows)
    except Exception as e:
        print(f"ACTION NEEDED: could not check for an earlier free course for {email}: {e}")
        return False


def _is_free_single_order(amount: int, plan: str, course_keys: list, series_id: str) -> bool:
    return (amount or 0) == 0 and plan == "single" and not series_id and len(course_keys) == 1 \
        and course_keys[0] not in ("SUBSCRIPTION", "SERIES")


def _refused_free_order(s) -> bool:
    """A completed £0 one-course order the webhook turns away (see handle_checkout)."""
    ref = str(_g(s, "client_reference_id", "") or "").upper()
    return (_g(s, "mode") == "payment" and (_g(s, "amount_total", 0) or 0) == 0
            and (not ref or (ref in COURSES and ref != "SUBSCRIPTION"))
            and had_free_course(_session_email(s), except_session=str(_g(s, "id", "") or ""),
                                course=ref, when=_session_time(s)))


def _free_course_used_page(email: str, key: str, ordered: bool = False, status_code: int = 200) -> HTMLResponse:
    course_link = f"{SITE_URL}/courses.html?open={key}" if key in COURSES else f"{SITE_URL}/courses.html"
    extra = ("<p>Nothing was charged for this order, and it has not been sent.</p>" if ordered else "")
    if giveaway_open(key):
        return _customer_page("You already have this course", f"""
  <h1>You already have this course</h1>
  <p>It went to <strong>{_esc(email)}</strong> the first time, and it is in My CPD.</p>
  {extra}
  <p><a href="{BASE_URL}/my-cpd" style="display:block;text-align:center;margin-top:16px;padding:13px;background:#0D1F0E;color:white;font-size:15px;font-weight:700;border-radius:8px;text-decoration:none">Go to My CPD</a></p>""", status_code=status_code)
    return _customer_page("Free course already used", f"""
  <h1>You have already had your free course</h1>
  <p>The free course is one per person, and <strong>{_esc(email)}</strong> has already had one.</p>
  {extra}
  <p>Annual membership gives you every course in the library.</p>
  <p><a href="{SITE_URL}/#offer" style="display:block;text-align:center;margin-top:16px;padding:13px;background:#0D1F0E;color:white;font-size:15px;font-weight:700;border-radius:8px;text-decoration:none">See annual membership</a></p>
  <p class="small">Or <a href="{course_link}">buy this course on its own</a>.</p>""", status_code=status_code)


def _free_form(key: str, email: str = "", problem: str = "", status_code: int = 200) -> HTMLResponse:
    title = str(COURSES[key]["title"])
    note = f'<div class="err">{_esc(problem)}</div>' if problem else ""
    if giveaway_open(key):
        last = GIVEAWAY_UNTIL - timedelta(seconds=1)
        terms = f"Free until {last:%A} {last.day} {last:%B}, one per person."
        offers = f"""<p class="small" style="margin-top:16px">We'll also email you now and then about Meridian courses and
    membership. You can stop them at any time. <a href="{SITE_URL}/privacy.html">Privacy</a></p>
    <label for="no_offers" style="display:flex;gap:10px;align-items:flex-start;font-weight:400"><input type="checkbox"
    id="no_offers" name="no_offers" value="1" style="width:20px;height:20px;margin:2px 0 0;flex:none">No emails about courses and membership, please</label>"""
    else:
        terms = "The free course is one per person."
        offers = ""
    return _customer_page("Your free course", f"""
  <h1>Your free course</h1>
  <p><strong>{_esc(title)}</strong></p>
  {note}
  <p>Enter your email and we will send the course there. There is nothing to pay. {terms}</p>
  <form method="post" action="/free/{_esc(key)}">
    <label for="email">Email address</label>
    <input type="email" id="email" name="email" required autocomplete="email" value="{_esc(email)}">
    {offers}
    <button type="submit">Continue</button>
  </form>""", status_code=status_code)


def _giveaway_over_page(key: str) -> HTMLResponse:
    return _customer_page("This giveaway has closed", f"""
  <h1>This giveaway has closed</h1>
  <p><strong>{_esc(str(COURSES[key]["title"]))}</strong> is no longer free.</p>
  <p><a href="{SITE_URL}/courses.html?open={key}" style="display:block;text-align:center;margin-top:16px;padding:13px;background:#0D1F0E;color:white;font-size:15px;font-weight:700;border-radius:8px;text-decoration:none">See the course</a></p>
  <p class="small">New to Meridian? <a href="{SITE_URL}/courses.html?open=MER-DEA-001">Your first course is free</a>.</p>""")


def free_session_params(key: str, email: str, promo_id: str) -> dict:
    """The free Checkout Session: the course on the existing price, the address fixed, the
    free-course discount applied here, no codes typed at Stripe."""
    params = checkout_session_params("course", key)
    params.pop("allow_promotion_codes", None)
    params["discounts"] = [{"promotion_code": promo_id}]
    params["customer_email"] = email
    params["metadata"] = {"course_id": key, "free_course": "yes"}
    return params


@app.get("/free/{key}", response_class=HTMLResponse)
async def free_course_form(key: str):
    kind, key = _buy_item(key)
    if kind != "course":
        return RedirectResponse(f"{SITE_URL}/courses.html", status_code=302)
    if giveaway_over(key):
        return _giveaway_over_page(key)
    return _free_form(key)


@app.post("/free/{key}", response_class=HTMLResponse)
async def free_course_claim(key: str, request: Request):
    kind, key = _buy_item(key)
    if kind != "course":
        return RedirectResponse(f"{SITE_URL}/courses.html", status_code=303)
    if giveaway_over(key):
        return _giveaway_over_page(key)
    form = await request.form()
    email = _clean_email(form.get("email"))
    if not _valid_email(email):
        return _free_form(key, email, "That does not look like an email address. Please check it and try again.",
                          status_code=400)
    if giveaway_open(key) and form.get("no_offers"):
        try:
            if not outreach.is_suppressed(supabase, email):
                outreach.suppress(supabase, email, GIVEAWAY_REFUSAL)
        except Exception as e:
            print(f"ACTION NEEDED: {email} asked for no marketing emails on the giveaway form and it was not saved: {e}")
            return _free_form(key, email, "We could not save your email choice just now. Please try again in a minute.",
                              status_code=503)
    if had_free_course(email, course=key):
        print(f"Free course: turned away a second claim for {key}")
        return _free_course_used_page(email, key)
    if checkout_sessions_on() and os.environ.get("STRIPE_PRICE_SINGLE", ""):
        promo = _promotion_code_id(FREE_CODE)
        if promo:
            try:
                s = stripe.checkout.Session.create(**free_session_params(key, email, promo))
                url = str(_g(s, "url", "") or "")
                if url:
                    return RedirectResponse(url, status_code=303)
            except Exception as e:
                print(f"ACTION NEEDED: could not start a free checkout for {key} ({type(e).__name__}: {e}); "
                      f"sent the buyer to the Payment Link instead.")
    # Checkout Sessions off or unavailable: the Payment Link with the address and code filled
    # in. The address can still be changed there; the webhook backstop covers that.
    url = _payment_link_url("course", key, FREE_CODE) + "&" + urlencode({"prefilled_email": email})
    return RedirectResponse(url, status_code=303)


@app.post("/thanks/email", response_class=HTMLResponse)
async def order_fix_email(request: Request):
    """The buyer corrects the email address they typed at checkout."""
    form = await request.form()
    sid = _session_id_from(form.get("session_id"))
    new_email, again = _clean_email(form.get("email")), _clean_email(form.get("email2"))
    s = _paid_session(sid)
    purchases = _order_purchases(sid) if s else []
    member = _member(purchases[0]["member_id"]) if purchases else None
    if not s or not member:
        return _customer_page("Order not found", """
  <h1>We could not change the address</h1>
  <p>We could not find this order. Please email
  <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> with the right address, your name and
  the time you bought, and we will send your course there.</p>""", status_code=404)

    old_email = member.get("email") or ""
    problem = ""
    if old_email != _session_email(s):
        problem = "The address on this order has already been corrected once."
    elif not _within_fix_window(s):
        problem = (f"Addresses can only be changed here for {FIX_EMAIL_DAYS} days after buying. "
                   "Email hello@meridiancpd.co.uk and we will put it right.")
    elif not _valid_email(new_email):
        problem = "That does not look like an email address. Please check it and try again."
    elif new_email != again:
        problem = "The two addresses do not match. Please type the same address in both boxes."
    elif new_email == old_email:
        problem = "That is the address we have already used. If it is right, your email is on its way."
    if problem:
        return _thanks_page(s, purchases, member, notice=_esc(problem), status_code=400)

    others = [p for p in _member_purchases(member["id"]) if p.get("stripe_session_id") != sid]
    certs = supabase.table("certificates").select("id").eq("member_id", member["id"]).execute().data or []
    try:
        _carry_refusal(old_email, new_email)
    except Exception as e:
        print(f"ACTION NEEDED: could not carry the email choice for order {sid} to the corrected address: {e}")
        return _thanks_page(s, purchases, member, status_code=503,
                            notice="We could not change the address just now. Please try again in a minute.")
    customer_id = _session_customer(s)
    holder = move_orders(member, purchases, new_email, rename_ok=not others and not certs,
                         customer_id=customer_id)
    _update_stripe_email(customer_id, new_email)
    if any(p.get("course_id") == "SUBSCRIPTION" for p in purchases):
        _resync_customer(customer_id)
    print(f"Order {sid}: buyer corrected the email from {old_email} to {new_email}")

    try:
        await resend_order_emails(holder, purchases)
    except Exception as e:
        print(f"ACTION NEEDED: email corrected on order {sid} but resending to {new_email} failed: {e}")
        return _customer_page("Address changed", f"""
  <h1>Address changed</h1>
  <p>Your order is now under <strong>{_esc(new_email)}</strong>, but we could not send the email just now.
  Please email <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> and we will send it straight away.</p>""")

    return _customer_page("Address changed", f"""
  <h1>Done: sent to the right address</h1>
  <div class="ok">We have sent {_order_what(purchases)} to <strong>{_esc(new_email)}</strong>.</div>
  <p class="small">It should arrive within a few minutes. If you cannot see it, check your junk or spam folder.
  Nothing more about this order will go to the old address.</p>""")


# ── Download gate — marks course as downloaded before serving PDF ──────────────

@app.get("/download/{course_id}")
async def download_course(course_id: str, request: Request):
    """Records that subscriber has downloaded the PDF, then redirects to it.
    Requires active session. Sets downloaded_at on the completion record."""
    session_token = request.cookies.get("session_token")
    email = _verify_session_token(session_token) if session_token else None
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)

    refresh_catalogue()
    if course_id not in COURSES:
        raise HTTPException(status_code=404, detail="Course not found")
    if course_id in UNDER_REVIEW:
        return _under_review_page(course_id)

    _mark_opened(email, course_id)
    return RedirectResponse(_pdf_url(course_id), status_code=302)


def _mark_opened(email: str, course_id: str) -> None:
    """Mark downloaded_at on the completion record if not already set: this is what
    unlocks the Confirm completion button. A database hiccup here must never stop a
    member getting their PDF."""
    try:
        member_res = supabase.table("members").select("id").eq("email", email).execute()
        if member_res.data:
            member_id = member_res.data[0]["id"]
            supabase.table("completions").update({
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
            }).eq("member_id", member_id).eq("course_id", course_id).is_(
                "downloaded_at", "null"
            ).execute()
            print(f"Download recorded: {email} → {course_id}")
    except Exception as e:
        print(f"ERROR recording download for {email} → {course_id}: {e}")


@app.get("/download/{course_id}/notes")
async def download_notes(course_id: str, request: Request):
    """The written PDF that goes with a deck course (for a course delivered as a PDF, that
    same file). Opening the notes counts as opening the course material, the same as the
    deck, so the completion button unlocks either way."""
    session_token = request.cookies.get("session_token")
    email = _verify_session_token(session_token) if session_token else None
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)

    refresh_catalogue()
    if course_id not in COURSES or course_id == "SUBSCRIPTION":
        raise HTTPException(status_code=404, detail="Course not found")
    if course_id in UNDER_REVIEW:
        return _under_review_page(course_id)
    _mark_opened(email, course_id)
    return RedirectResponse(_notes_url(course_id), status_code=302)


# ── Completion flow ────────────────────────────────────────────────────────────

@app.get("/complete/{token}", response_class=HTMLResponse)
async def completion_page(token: str):
    result = supabase.table("completions").select(
        "*, members(name, email)"
    ).eq("completion_token", token).is_("completed_at", "null").execute()

    if not result.data:
        return HTMLResponse("""
        <html><body style="font-family:Arial;max-width:600px;margin:60px auto;text-align:center">
        <h2>Link not found</h2>
        <p>This completion link has already been used or is invalid.</p>
        <p>If you need help, email <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a></p>
        </body></html>
        """, status_code=404)

    refresh_catalogue()
    row = result.data[0]
    course_id = row["course_id"]
    if course_id in UNDER_REVIEW:
        return _under_review_page(course_id)
    name = row["members"]["name"] or "there"
    has_downloaded = bool(row.get("downloaded_at"))

    # Gate: subscriber must have downloaded the PDF first
    if not has_downloaded:
        course = COURSES.get(course_id, {})
        course_title = course.get("title", course_id)
        if _is_deck(course_id):
            download_btn = (f'<a class="btn" href="/download/{course_id}">Download the slides →</a> '
                            f'<a class="btn btn-alt" href="/download/{course_id}/notes">Notes PDF</a>')
        else:
            download_btn = f'<a class="btn" href="/download/{course_id}">Download course PDF →</a>'
        return HTMLResponse(f"""
        <html>
        <head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
          <title>Read Course First — Meridian CPD</title>
          <style>
            body {{ font-family: 'DM Sans', Arial, sans-serif; max-width: 600px; margin: 60px auto; padding: 0 20px; }}
            h1 {{ color: #0D1F0E; }}
            .box {{ background: #fff8e1; border: 1px solid #f59e0b; border-radius: 8px;
                    padding: 24px; margin: 24px 0; }}
            .btn {{ display: inline-block; background: #D4FF00; color: #0D1F0E; padding: 14px 28px;
                    border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 16px;
                    margin-top: 16px; }}
            .btn-alt {{ background: white; border: 2px solid #0D1F0E; padding: 12px 26px; }}
            .small {{ color: #666; font-size: 13px; margin-top: 20px; }}
          </style>
        </head>
        <body>
          {_logo()}
          <h1>Please read the course first</h1>
          <div class="box">
            <p>Hi {name}, before you can claim your certificate for <strong>{course_title}</strong>,
            you need to download and read the course material.</p>
            <p style="margin-top:12px">This makes sure your CPD record reflects the learning you have completed.
            Check your own scheme's CPD rules for what it asks to see.</p>
            {download_btn}
          </div>
          <p class="small">Once you've read the course, return to your
          <a href="{BASE_URL}/my-cpd/dashboard">CPD dashboard</a> and click Mark Complete.</p>
        </body>
        </html>
        """)

    return HTMLResponse(f"""
    <html>
    <head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
      <title>Complete Your CPD — Meridian CPD</title>
      <style>
        body {{ font-family: 'DM Sans', Arial, sans-serif; max-width: 600px; margin: 60px auto; padding: 0 20px; }}
        h1 {{ color: #0D1F0E; }}
        .btn {{ background: #D4FF00; color: #0D1F0E; padding: 16px 32px; border: none;
                font-size: 18px; border-radius: 6px; cursor: pointer; width: 100%; margin-top: 24px; }}
        .name-box {{ background: #fff8e1; border: 1px solid #f59e0b; border-radius: 6px;
                     padding: 16px 20px; margin: 24px 0; }}
        .name-box p {{ margin: 0 0 12px 0; font-size: 14px; color: #444; }}
        .name-box strong {{ color: #0D1F0E; }}
        .name-box input {{ width: 100%; padding: 10px 12px; font-size: 16px; border: 1px solid #ccc;
                           border-radius: 4px; box-sizing: border-box; margin-top: 4px; }}
        .small {{ color: #666; font-size: 13px; margin-top: 20px; }}
      </style>
    </head>
    <body>
      {_logo()}
      <h1>Complete Your CPD</h1>
      <p>Hi {name}, you&apos;re one step away from your certificate for <strong>Course {course_id}</strong>.</p>
      <form method="POST" action="/complete/{token}" onsubmit="this.querySelector('button[type=submit]').disabled=true">
        <div class="name-box">
          <p><strong>Your name for this certificate</strong></p>
          <p>This is the name that will appear on your certificate of completion. Use the name
          you are registered under as an assessor, spelled <strong>exactly</strong> the same way.
          Check your own scheme's CPD rules.</p>
          <input type="text" name="cert_name" value="{name}" required
                 placeholder="Your full name as registered as an assessor">
        </div>
        <label style="display:flex;align-items:center;gap:10px;margin:20px 0">
          <input type="checkbox" name="confirm" required style="width:20px;height:20px;flex-shrink:0">
          <span>I confirm I have read and understood the course material.</span>
        </label>
        <button type="submit" class="btn">Confirm Completion &amp; Get Certificate</button>
      </form>
      <p class="small">Your certificate of completion will be sent to your registered email address.
      Check your own scheme's CPD rules.</p>
    </body>
    </html>
    """)


CERT_NAME_MAX = 80
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_cert_name(raw) -> str:
    """The name typed for the certificate: control characters out, spaces tidied, at most
    CERT_NAME_MAX characters."""
    name = " ".join(_CONTROL_RE.sub("", re.sub(r"[\t\n\r]", " ", str(raw or ""))).split())
    return name[:CERT_NAME_MAX].strip()


async def _issue_certificate(row: dict, member_email: str, fallback_name: str, cert_name: str) -> dict:
    """Marks `row` (an unused completion record, with downloaded_at set) complete and
    issues the certificate: numbering (MER-YYYY-NNNN), the PDF, the certificates row and
    the email copy. The emailed link (/complete/{token}) and the in-app button
    (/my-cpd/course/{id}/complete) both come through here, so the two are identical.

    One certificate per member per course. A second unused link for the same course (an
    old email, a resend, a subscriber's dashboard token plus a purchase) must not earn a
    second one: that link is retired and the certificate they hold is returned instead."""
    member_id, course_id = row["member_id"], row["course_id"]
    member_name = _clean_cert_name(cert_name) or _clean_cert_name(fallback_name) or "Assessor"
    held = supabase.table("certificates").select("cert_number").eq(
        "member_id", member_id).eq("course_id", course_id).execute().data or []
    if held:
        supabase.table("completions").update({
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", row["id"]).execute()
        cert_number = str(held[0].get("cert_number") or "")
        print(f"Completion link for {course_id} used by member {member_id} who already holds {cert_number}; no new certificate")
        return {"cert_number": cert_number, "already_held": True, "email_sent": False, "member_name": member_name}

    # Mark completion. Conditional on the row still being open: a double submit (two
    # clicks, two tabs) gets here twice, and only the request that marks the row issues.
    marked = supabase.table("completions").update({
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", row["id"]).is_("completed_at", "null").execute().data
    if not marked:
        held = supabase.table("certificates").select("cert_number").eq(
            "member_id", member_id).eq("course_id", course_id).execute().data or []
        cert_number = str(held[0].get("cert_number") or "") if held else ""
        print(f"Completion of {course_id} for member {member_id} was already in progress; no second certificate")
        return {"cert_number": cert_number, "already_held": True, "email_sent": False, "member_name": member_name}

    # Find course details
    course = next(
        (c for c in COURSES.values() if c["course_id"] == course_id),
        {"title": course_id, "cpd_hours": 1.0}
    )

    # Generate certificate
    cert_number = next_cert_number()
    cert_pdf_bytes = generate_certificate(
        cert_number=cert_number,
        member_name=member_name,
        course_id=course_id,
        course_title=course["title"],
        cpd_hours=course["cpd_hours"],
        issued_date=datetime.now(timezone.utc).strftime("%-d %B %Y"),
    )

    # Log certificate
    supabase.table("certificates").insert({
        "cert_number": cert_number,
        "member_id": member_id,
        "member_name": member_name,
        "course_id": course_id,
        "course_title": course["title"],
        "cpd_hours": course["cpd_hours"],
        "issued_for_month": datetime.now(timezone.utc).strftime("%Y-%m"),
    }).execute()

    # Email a copy — catch errors so the page always loads, log failure clearly
    email_sent = False
    try:
        await send_certificate_email(
            to_email=member_email,
            to_name=member_name,
            cert_number=cert_number,
            course_title=course["title"],
            cpd_hours=course["cpd_hours"],
            cert_pdf_bytes=cert_pdf_bytes,
        )
        email_sent = True
        print(f"Certificate email sent: {cert_number} → {member_email}")
    except Exception as e:
        print(f"ERROR sending certificate email {cert_number} to {member_email}: {e}")
    return {"cert_number": cert_number, "already_held": False, "email_sent": email_sent, "member_name": member_name}


@app.post("/complete/{token}", response_class=HTMLResponse)
async def confirm_completion(token: str, request: Request):
    form = await request.form()
    if not form.get("confirm"):
        raise HTTPException(status_code=400, detail="Please confirm completion")

    result = supabase.table("completions").select(
        "*, members(name, email)"
    ).eq("completion_token", token).is_("completed_at", "null").execute()

    if not result.data:
        return HTMLResponse("<p>This link has already been used.</p>", status_code=400)

    refresh_catalogue()
    row = result.data[0]
    course_id = row["course_id"]
    if course_id in UNDER_REVIEW:
        # No new certificates for an edition that has been withdrawn.
        return _under_review_page(course_id)
    member_email = row["members"]["email"]
    issued = await _issue_certificate(row, member_email, row["members"]["name"] or "", _clean_cert_name(form.get("cert_name")))
    cert_number, member_name = issued["cert_number"], issued["member_name"]
    if issued["already_held"]:
        return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Certificate already issued | Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family: 'DM Sans', Arial, sans-serif;max-width:600px;margin:60px auto;padding:0 20px;color:#1f2a20">
{_logo()}
<h1 style="color:#0D1F0E">You already hold this certificate</h1>
<p style="line-height:1.6">Your certificate for <strong>{_esc(str(COURSES.get(course_id, {}).get("title", course_id)))}</strong>
{"is <strong>" + _esc(cert_number) + "</strong>." if cert_number else "is being issued and will be in My certificates in a moment."} No new one has been issued.</p>
<p>{f'<a style="color:#4d7c0f" href="{BASE_URL}/verify/{_esc(cert_number)}">View the certificate record</a> &nbsp;·&nbsp;' if cert_number else ""}
<a style="color:#4d7c0f" href="{BASE_URL}/my-cpd/dashboard">My CPD dashboard</a></p>
</body></html>""")

    st = _step_state(row["member_id"], course_id)
    step = _step_form(f"/complete/{token}/feedback", f"{BASE_URL}/my-cpd/dashboard",
                      ask_feedback=not st["feedback_given"], ask_reflection=not st["reflection"]) if st["live"] else ""
    email_note = (
        f"Your certificate has been emailed to <strong>{member_email}</strong>."
        if issued["email_sent"] else
        f"""<span style="color:#dc2626">We couldn't send the certificate email automatically —
        please contact <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a>
        quoting your certificate number above and we'll send it straight away.</span>"""
    )

    return HTMLResponse(f"""
    <html>
    <head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
      <title>Certificate Issued — Meridian CPD</title>
      <style>
        body {{ font-family: 'DM Sans', Arial, sans-serif; max-width: 600px; margin: 60px auto; padding: 0 20px; }}
        h1 {{ color: #0D1F0E; }}
        .cert-num {{ background: #f7ffd6; border: 2px solid #8db600; padding: 16px;
                     border-radius: 6px; font-size: 20px; font-weight: bold;
                     text-align: center; color: #4d7c0f; margin: 24px 0; }}
      </style>
    </head>
    <body>
      {_logo()}
      <h1>CPD Completed</h1>
      <p>Well done, {member_name}. {email_note}</p>
      <div class="cert-num">{cert_number}</div>
      <p>Keep this certificate number. Anyone can verify it at
         <a href="{BASE_URL}/verify/{cert_number}">{BASE_URL.split("://", 1)[-1]}/verify/{cert_number}</a>
      </p>
      <p><a href="{BASE_URL}/my-cpd/dashboard">Back to my CPD dashboard →</a></p>
      {step}
    </body>
    </html>
    """)


# ── The optional step after completion: feedback for Meridian, the learner's reflection ──
# Shown once the certificate has been issued (the declaration tick has been accepted), on
# the emailed link's confirmation page and on the course page inside My CPD. Both parts
# are optional and nothing about the certificate depends on them.
#   Part A (feedback for Meridian) goes to course_feedback: one row per member per course.
#     Read for the Friday review; never shown on a page.
#   Part B (the learner's reflection) goes on the completion record (completions.
#     reflection_learned / reflection_change / reflected_at), is shown under the course in
#     My CPD and My certificates, and a copy is emailed to the learner.
# Needs migrations/2026-11-09_completion_feedback.sql. Until it has run the step is not
# shown at all, so nobody types an answer that cannot be kept.

FEEDBACK_TEXT_MAX = 2000
FEEDBACK_SCALE = ("yes", "partly", "no")
_FEEDBACK_SCALE_LABEL = {"yes": "Yes", "partly": "Partly", "no": "No"}
_feedback_ready_cache = {"ok": False, "checked": 0.0}


def _feedback_ready() -> bool:
    """True once the course_feedback table and the reflection columns exist. A yes is kept
    for good; a no is checked again after five minutes."""
    if _feedback_ready_cache["ok"]:
        return True
    if time.time() - _feedback_ready_cache["checked"] < 300:
        return False
    _feedback_ready_cache["checked"] = time.time()
    try:
        supabase.table("course_feedback").select("id").limit(1).execute()
        supabase.table("completions").select("reflection_learned, reflection_change, reflected_at").limit(1).execute()
    except Exception as e:
        print(f"Completion feedback step off: run migrations/2026-11-09_completion_feedback.sql ({type(e).__name__})")
        return False
    _feedback_ready_cache["ok"] = True
    return True


def _clean_answer(raw, limit: int = FEEDBACK_TEXT_MAX) -> str:
    """Free text from the step: control characters out (line breaks kept), at most `limit`
    characters."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(ch for ch in text if ch == "\n" or not _CONTROL_RE.match(ch))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit].strip()


def _step_state(member_id: str, course_id: str) -> dict:
    """What this member has already given for this course: the reflection (if any) and
    whether feedback is on file. Empty when the step is not live or the read fails."""
    if not _feedback_ready():
        return {"live": False, "reflection": None, "feedback_given": False}
    try:
        rows = supabase.table("completions").select(
            "id, completed_at, reflection_learned, reflection_change, reflected_at").eq(
            "member_id", member_id).eq("course_id", course_id).execute().data or []
        reflection = next((r for r in rows if r.get("reflected_at")), None)
        given = supabase.table("course_feedback").select("id").eq(
            "member_id", member_id).eq("course_id", course_id).execute().data or []
        return {"live": True, "reflection": reflection, "feedback_given": bool(given)}
    except Exception as e:
        print(f"Completion feedback: could not read the step state for {course_id} ({type(e).__name__}: {e})")
        return {"live": False, "reflection": None, "feedback_given": False}


def _reflections_by_course(member_id: str) -> dict:
    """course_id → the completion row holding the member's reflection, for the member pages."""
    if not _feedback_ready():
        return {}
    try:
        rows = supabase.table("completions").select(
            "course_id, reflection_learned, reflection_change, reflected_at").eq("member_id", member_id).execute().data or []
    except Exception as e:
        print(f"Completion feedback: could not read reflections ({type(e).__name__}: {e})")
        return {}
    return {r["course_id"]: r for r in rows if r.get("reflected_at")}


_STEP_CSS = """<style>
.fb { margin: 28px 0 0; padding: 22px; border: 1px solid rgba(127,140,127,.45); border-radius: 10px; text-align: left; }
.fb h2 { font-size: 20px; margin: 0 0 4px; }
.fb h3 { font-size: 16px; margin: 20px 0 8px; }
.fb .q { margin: 12px 0 6px; font-weight: 600; font-size: 14.5px; }
.fb .opts { display: flex; gap: 16px; flex-wrap: wrap; font-size: 14.5px; }
.fb .opts label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.fb textarea { width: 100%; box-sizing: border-box; min-height: 84px; padding: 10px 12px; font: inherit; font-size: 15px;
               border: 1px solid rgba(127,140,127,.6); border-radius: 6px; background: #fff; color: #0D1F0E; }
.fb .hint { font-size: 13px; opacity: .8; margin: 2px 0 0; }
.fb .acts { display: flex; gap: 16px; align-items: center; margin-top: 18px; flex-wrap: wrap; }
.fb .save { background: #D4FF00; color: #0D1F0E; border: none; border-radius: 6px; padding: 12px 28px;
            font: inherit; font-weight: 700; font-size: 15px; cursor: pointer; }
.fb .skip { color: inherit; font-size: 14px; }
.refl { margin: 8px 0 0; font-size: 14px; }
.refl b { display: block; margin-top: 8px; }
.refl p { margin: 2px 0 0; white-space: pre-wrap; }
</style>"""


def _step_form(action: str, skip_href: str, ask_feedback: bool, ask_reflection: bool) -> str:
    """The optional step. Empty when there is nothing left to ask."""
    if not (ask_feedback or ask_reflection):
        return ""

    def scale(name: str) -> str:
        return "".join(f'<label><input type="radio" name="{name}" value="{v}"> {_FEEDBACK_SCALE_LABEL[v]}</label>'
                       for v in FEEDBACK_SCALE)

    part_a = f"""<h3>For Meridian</h3>
  <div class="q">Was the course clear?</div><div class="opts">{scale("clear")}</div>
  <div class="q">Was it useful for your work?</div><div class="opts">{scale("useful")}</div>
  <div class="q"><label for="fb_comment">Anything wrong, missing or out of date?</label></div>
  <textarea id="fb_comment" name="comment" maxlength="{FEEDBACK_TEXT_MAX}"></textarea>""" if ask_feedback else ""
    part_b = f"""<h3>For your CPD record</h3>
  <p class="hint">Saved with this course in My CPD and emailed to you.</p>
  <div class="q"><label for="fb_learned">What have you learned?</label></div>
  <textarea id="fb_learned" name="learned" maxlength="{FEEDBACK_TEXT_MAX}"></textarea>
  <div class="q"><label for="fb_change">What will you do differently in your practice?</label></div>
  <textarea id="fb_change" name="change" maxlength="{FEEDBACK_TEXT_MAX}"></textarea>""" if ask_reflection else ""
    return f"""{_STEP_CSS}<form class="fb" method="post" action="{_esc(action)}" onsubmit="this.querySelector('button[type=submit]').disabled=true">
  <h2>Optional</h2>
  <p class="hint">Your certificate is already issued. Answer any of these, or skip.</p>
  {part_a}
  {part_b}
  <div class="acts"><button type="submit" class="save">Save</button><a class="skip" href="{_esc(skip_href)}">Skip</a></div>
</form>"""


def _reflection_html(row: dict | None) -> str:
    if not row:
        return ""
    out = ""
    if row.get("reflection_learned"):
        out += f'<b>What I learned</b><p>{_esc(str(row["reflection_learned"]))}</p>'
    if row.get("reflection_change"):
        out += f'<b>What I will do differently</b><p>{_esc(str(row["reflection_change"]))}</p>'
    return f'<div class="refl">{out}</div>' if out else ""


async def _save_step(completion: dict, member: dict, form) -> dict:
    """Saves what was given in the step for one completed course. Feedback once per member
    per course; the reflection once per member per course. Returns what was saved. Never
    raises: a failure here must not touch the certificate."""
    member_id, course_id = completion["member_id"], completion["course_id"]
    clear = str(form.get("clear") or "").strip().lower()
    useful = str(form.get("useful") or "").strip().lower()
    clear = clear if clear in FEEDBACK_SCALE else ""
    useful = useful if useful in FEEDBACK_SCALE else ""
    comment = _clean_answer(form.get("comment"))
    learned = _clean_answer(form.get("learned"))
    change = _clean_answer(form.get("change"))
    saved = {"feedback": False, "reflection": False, "email_sent": False}
    state = _step_state(member_id, course_id)
    if not state["live"]:
        return saved

    if (clear or useful or comment) and not state["feedback_given"]:
        try:
            supabase.table("course_feedback").insert({
                "course_id": course_id,
                "member_id": member_id,
                "completion_id": completion["id"],
                "clear": clear or None,
                "useful": useful or None,
                "comment": comment or None,
            }).execute()
            saved["feedback"] = True
        except Exception as e:
            print(f"Completion feedback: could not save feedback for {course_id} ({type(e).__name__}: {e})")

    if (learned or change) and not state["reflection"]:
        try:
            done = supabase.table("completions").update({
                "reflection_learned": learned or None,
                "reflection_change": change or None,
                "reflected_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", completion["id"]).is_("reflected_at", "null").execute().data
            saved["reflection"] = bool(done)
        except Exception as e:
            print(f"Completion feedback: could not save the reflection for {course_id} ({type(e).__name__}: {e})")
        if saved["reflection"]:
            cert = supabase.table("certificates").select("cert_number").eq(
                "member_id", member_id).eq("course_id", course_id).execute().data or []
            try:
                await send_reflection_email(
                    to_email=member.get("email") or "",
                    to_name=member.get("name") or "there",
                    course_title=str(COURSES.get(course_id, {}).get("title", course_id)),
                    cert_number=str(cert[0].get("cert_number") or "") if cert else "",
                    learned=learned,
                    change=change,
                )
                saved["email_sent"] = True
            except Exception as e:
                print(f"Completion feedback: reflection saved but the email copy failed for {course_id} ({type(e).__name__}: {e})")
    return saved


def _step_thanks_page(saved: dict) -> HTMLResponse:
    line = "Thank you. Your answers are saved." if (saved["feedback"] or saved["reflection"]) else "Nothing was saved."
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Thank you | Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family: 'DM Sans', Arial, sans-serif;max-width:600px;margin:60px auto;padding:0 20px;color:#1f2a20">
{_logo()}
<p style="font-size:18px">{line}</p>
<p><a style="color:#4d7c0f" href="{BASE_URL}/my-cpd/dashboard">My CPD dashboard</a></p>
</body></html>""")


@app.post("/complete/{token}/feedback", response_class=HTMLResponse)
async def completion_feedback(token: str, request: Request):
    """The step after the emailed completion link. The token is the one just used to
    complete, so it only finds a completed record."""
    form = await request.form()
    res = supabase.table("completions").select("*, members(name, email)").eq(
        "completion_token", token).not_.is_("completed_at", "null").execute()
    if not res.data:
        return HTMLResponse("<p>This link is not valid.</p>", status_code=404)
    row = res.data[0]
    saved = await _save_step(row, row.get("members") or {}, form)
    if not (saved["feedback"] or saved["reflection"]):
        return RedirectResponse(f"{BASE_URL}/my-cpd/dashboard", status_code=303)
    return _step_thanks_page(saved)


# ── Certificate verification ───────────────────────────────────────────────────

@app.get("/verify", response_class=HTMLResponse)
async def verify_landing():
    return HTMLResponse("""
    <html>
    <head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
      <title>Verify a Certificate — Meridian CPD</title>
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <style>
        body { font-family: 'DM Sans', Arial, sans-serif; background: #F5F5F0; margin: 0; padding: 0; }
        .wrap { max-width: 520px; margin: 80px auto; padding: 0 24px; }
        .logo { color: #0D1F0E; font-family: 'Bebas Neue', sans-serif; font-size: 30px; font-weight: 400; letter-spacing: 0.06em;
                margin-bottom: 40px; display: block; text-decoration: none; }
        .logo span { background: #D4FF00; color: #0D1F0E; padding: 0 5px; border-radius: 2px; }
        h1 { color: #0D1F0E; font-size: 26px; margin: 0 0 8px; }
        p { color: #6b7280; font-size: 15px; margin: 0 0 28px; line-height: 1.5; }
        label { display: block; font-size: 13px; font-weight: bold; color: #374151; margin-bottom: 6px; }
        input { width: 100%; box-sizing: border-box; padding: 12px 14px; font-size: 15px;
                border: 1.5px solid #d1d5db; border-radius: 8px; outline: none;
                font-family: monospace; letter-spacing: 1px; }
        input:focus { border-color: #8db600; box-shadow: 0 0 0 3px rgba(141,182,0,0.15); }
        button { margin-top: 14px; width: 100%; padding: 13px; background: #0D1F0E;
                 color: white; font-size: 15px; font-weight: bold; border: none;
                 border-radius: 8px; cursor: pointer; transition: background 0.15s; }
        button:hover { background: #D4FF00; color: #0D1F0E; }
        .hint { margin-top: 14px; font-size: 13px; color: #9ca3af; text-align: center; }
        .hint strong { color: #6b7280; }
      </style>
    </head>
    <body>
      <div class="wrap">
        <a class="logo" href="https://meridiancpd.co.uk">MERIDIAN <span>CPD</span></a>
        <h1>Verify a Certificate</h1>
        <p>Enter a Meridian CPD certificate number below to confirm it is genuine and view the details.</p>
        <form method="get" action="" onsubmit="redirect(event)">
          <label for="cert">Certificate Number</label>
          <input id="cert" name="cert" type="text" placeholder="e.g. MER-2026-0001"
                 autocomplete="off" autocorrect="off" autocapitalize="characters" spellcheck="false" />
          <button type="submit">Verify Certificate</button>
        </form>
        <p class="hint">Format: <strong>MER-YYYY-NNNN</strong> — found on the certificate PDF</p>
      </div>
      <script>
        function redirect(e) {
          e.preventDefault();
          var val = document.getElementById('cert').value.trim().toUpperCase();
          if (!val) return;
          window.location.href = '/verify/' + encodeURIComponent(val);
        }
      </script>
    </body>
    </html>
    """)


@app.get("/verify/{cert_number}", response_class=HTMLResponse)
async def verify_certificate(cert_number: str):
    result = supabase.table("certificates").select(
        "*, members(name, email)"
    ).eq("cert_number", cert_number).execute()

    if not result.data:
        return HTMLResponse(f"""
        <html><body style="font-family:Arial;max-width:600px;margin:60px auto;padding:0 20px">
        <h2 style="color:#dc2626">Certificate Not Found</h2>
        <p>No certificate with number <strong>{cert_number}</strong> exists in our records.</p>
        <p>If you believe this is an error, contact
           <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a></p>
        </body></html>
        """, status_code=404)

    cert = result.data[0]
    issued_date = cert["issued_at"][:10]

    return HTMLResponse(f"""
    <html>
    <head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
      <title>Certificate Verified — Meridian CPD</title>
      <style>
        body {{ font-family: 'DM Sans', Arial, sans-serif; max-width: 600px; margin: 60px auto; padding: 0 20px; }}
        h1 {{ color: #0D1F0E; }}
        .verified {{ background: #f0fdf4; border: 2px solid #22c55e; border-radius: 8px;
                     padding: 24px; margin: 24px 0; }}
        .row {{ display: flex; justify-content: space-between; padding: 8px 0;
                border-bottom: 1px solid #e5e7eb; }}
        .label {{ color: #6b7280; font-size: 14px; }}
        .value {{ font-weight: bold; }}
        .badge {{ background: #22c55e; color: white; padding: 4px 12px; border-radius: 20px;
                  font-size: 14px; display: inline-block; margin-bottom: 16px; }}
      </style>
    </head>
    <body>
      {_logo()}
      <h1>Certificate Verification</h1>
      <div class="verified">
        <span class="badge">✓ Verified</span>
        <div class="row"><span class="label">Certificate Number</span>
             <span class="value">{cert["cert_number"]}</span></div>
        <div class="row"><span class="label">Issued To</span>
             <span class="value">{cert.get("member_name") or cert["members"]["name"]}</span></div>
        <div class="row"><span class="label">Course</span>
             <span class="value">{cert["course_title"]} ({cert["course_id"]})</span></div>
        <div class="row"><span class="label">CPD Hours</span>
             <span class="value">{cert["cpd_hours"]} hours</span></div>
        <div class="row"><span class="label">Date Issued</span>
             <span class="value">{issued_date}</span></div>
        <div class="row"><span class="label">Issued By</span>
             <span class="value">Meridian CPD (meridiancpd.co.uk)</span></div>
      </div>
      <p style="color:#6b7280;font-size:13px">
        Meridian CPD is an independent CPD provider. This is a certificate of completion.
        Check your own scheme's CPD rules.
      </p>
    </body>
    </html>
    """)


@app.get("/", include_in_schema=False)
async def root_redirect():
    """The app has no home page of its own; a bare app.meridiancpd.co.uk link goes to the member area."""
    return RedirectResponse("/my-cpd", status_code=302)


# ── Meta Conversions API: browser beacons ─────────────────────────────────────

@app.post("/meta/event")
async def meta_event(request: Request):
    """consent.js posts each browser pixel event here with its eventID, and this sends the
    same event from the server so Meta still counts it when the browser blocks the pixel.
    Sends nothing without META_PIXEL_ID and META_CAPI_TOKEN, without the visitor's Accept
    (mcpd_consent=yes), or for a request that is not from one of our pages. Always 204."""
    done = Response(status_code=204)
    if not meta_capi.server_enabled() or not meta_capi.consented(request) \
            or not meta_capi.from_our_pages(request):
        return done
    ev = meta_capi.beacon_event(await request.body(), request)
    if ev:
        done.background = BackgroundTask(meta_capi.send, [ev])
    return done


# ── Free-course code watch ─────────────────────────────────────────────────────
# The free course depends on one Stripe promotion code. If Stripe stops accepting it
# (expired, deactivated, redemption limit reached), checkout just says "This code is
# invalid" and nobody tells us: in November 2026 that went unseen for five days. /health
# reports the code's state and the daily health report email flags it.
FREE_CODE = os.environ.get("FREE_COURSE_CODE", "MERIDIAN10").strip()
FREE_CODE_CHECK_SECONDS = 600
_free_code_cache: dict = {"at": 0.0, "state": "unknown"}


def _promo_code_state(code: str, now: float | None = None) -> str:
    """'ok' if Stripe would accept this promotion code today, 'invalid' if not (with the
    reason), 'unknown' if Stripe could not be asked."""
    now = time.time() if now is None else now
    try:
        # No retries (free_code_state runs this in the background and waits at most a few
        # seconds, because /health is Railway's healthcheck). The coupon (promotion.coupon
        # on this API version) is expanded: otherwise Stripe sends only its id and the
        # coupon's own expiry or limit is unseen.
        found = stripe.PromotionCode.list(
            code=code, limit=10, expand=["data.promotion.coupon"],
            max_network_retries=0,
        ).data
    except Exception as e:
        print(f"Could not check promotion code {code}: {e}")
        return "unknown"
    if not found:
        return "invalid: no such code"
    reasons = []
    for pc in found:
        if not _g(pc, "active", False):
            reasons.append("inactive")
            continue
        if _g(pc, "expires_at") and _g(pc, "expires_at") <= now:
            reasons.append("expired")
            continue
        if _g(pc, "max_redemptions") and _g(pc, "times_redeemed", 0) >= _g(pc, "max_redemptions"):
            reasons.append("redemption limit reached")
            continue
        coupon = _g(pc, "coupon") or _g(_g(pc, "promotion", {}), "coupon")
        if coupon and not isinstance(coupon, str) and not _g(coupon, "valid", True):
            reasons.append("coupon no longer valid")
            continue
        return "ok"
    return "invalid: " + ", ".join(sorted(set(reasons)))


def _refresh_free_code() -> None:
    try:
        state = _promo_code_state(FREE_CODE)
        _free_code_cache.update(state=state, at=time.time())
        if state.startswith("invalid"):
            print(f"ACTION NEEDED: the free-course code {FREE_CODE} is not accepted by Stripe "
                  f"({state}). Fix it in Stripe > Product catalogue > Coupons.")
    finally:
        _free_code_lock.release()


_free_code_lock = threading.Lock()


def free_code_state(wait: float = 3.0) -> str:
    """The cached state, refreshed in the background when older than ten minutes. Waits
    up to `wait` seconds for a refresh, so /health is never held up by a slow Stripe."""
    if time.time() - _free_code_cache["at"] >= FREE_CODE_CHECK_SECONDS and _free_code_lock.acquire(blocking=False):
        try:
            t = threading.Thread(target=_refresh_free_code, daemon=True)
            t.start()
        except Exception as e:
            _free_code_lock.release()
            print(f"Could not start the free-code check: {e}")
        else:
            t.join(wait)
    return _free_code_cache["state"]


@app.get("/health")
def health():
    # Re-read the catalogue and the withdrawn list on the same ten-minute cycle as the
    # member routes, so the counts here reflect what members can actually download.
    refresh_catalogue()
    listed = [k for k in COURSES if k != "SUBSCRIPTION"]
    return {
        "status": "ok",
        "courses": len(listed),
        "available": len([k for k in listed if is_available(k)]),
        "under_review": len([k for k in listed if k in UNDER_REVIEW]),
        "free_code": free_code_state(),
        # Whether the Field Work series can be bought; the daily report flags "missing".
        "series_price": "set" if os.environ.get("STRIPE_PRICE_SERIES", "").strip() else "missing",
    }


# ── Unsubscribe ────────────────────────────────────────────────────────────────

UNSUBSCRIBE_SECRET = os.environ.get("UNSUBSCRIBE_SECRET", "")

def _verify_unsubscribe_token(email: str, token: str) -> bool:
    if not UNSUBSCRIBE_SECRET:
        return False
    expected = hmac.new(
        UNSUBSCRIBE_SECRET.encode(),
        email.encode(),
        hashlib.sha256,
    ).hexdigest()[:16]
    return hmac.compare_digest(expected, token)


@app.post("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_one_click(email: str = "", token: str = ""):
    """Mail providers (Gmail, Yahoo, Outlook) offer an Unsubscribe button that POSTs to the
    List-Unsubscribe URL in the email's headers (RFC 8058). Same link, same check."""
    return await unsubscribe(email=email, token=token)


@app.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(email: str = "", token: str = ""):
    if not email or not token or not _verify_unsubscribe_token(email, token):
        return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Unsubscribe — Meridian CPD</title>
<style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
h2{{color:#dc2626}}p{{color:#5C6B5D;line-height:1.6}}</style></head>
<body>
  <h2>Invalid link</h2>
  <p>This unsubscribe link is invalid or has already been used.<br>
  If you want to stop receiving emails, contact
  <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> and we will remove you immediately.</p>
</body></html>""", status_code=400)

    # Mark suppressed in both tables
    supabase.table("outreach_contacts").update({
        "suppressed": True,
        "suppressed_reason": "unsubscribed",
    }).eq("email", email).execute()

    supabase.table("outreach_suppressed").upsert({
        "email": email,
        "reason": "unsubscribed",
    }).execute()

    print(f"Unsubscribed: {email}")

    try:
        await send_unsubscribe_goodbye_email(email)
    except Exception as e:
        print(f"Goodbye email failed for {email}: {e}")

    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Unsubscribed — Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
.logo{{font-family:'Bebas Neue',sans-serif;font-size:30px;font-weight:400;letter-spacing:0.06em;color:#0D1F0E;margin-bottom:40px;display:block;text-decoration:none}}
.logo span{{background:#D4FF00;color:#0D1F0E;padding:0 5px;border-radius:2px}}
h2{{color:#0D1F0E;font-size:22px;margin-bottom:12px}}
p{{color:#5C6B5D;line-height:1.6;font-size:15px}}
</style></head>
<body>
  <a class="logo" href="https://meridiancpd.co.uk">MERIDIAN <span>CPD</span></a>
  <h2>You have been unsubscribed.</h2>
  <p>We have removed <strong>{email}</strong> from all future Meridian CPD marketing emails.<br>
  We will still send your certificates and login links.</p>
  <p style="margin-top:24px;font-size:13px;color:#8A9E8B">
  Changed your mind? Email <a href="mailto:hello@meridiancpd.co.uk" style="color:#4d7c0f">hello@meridiancpd.co.uk</a>
  and we will reinstate you.</p>
</body></html>""")


# ── Marketing consent ─────────────────────────────────────────────────────────

def _save_marketing_consent(email: str, consent: bool) -> bool:
    """Record the choice. Returns False (and logs) if it could not be saved.
    Requires members.marketing_consent — see migrations/2026-10-12_marketing_consent.sql."""
    try:
        supabase.table("members").update({"marketing_consent": consent}).eq(
            "email", email.strip().lower()
        ).execute()
        return True
    except Exception as e:
        print(f"ERROR saving marketing consent ({consent}) for {email}: {e}")
        return False


def _consent_not_saved_page() -> HTMLResponse:
    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Meridian CPD</title>
    <style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
    h2{{color:#0D1F0E}}p{{color:#5C6B5D;line-height:1.6}}
    .btn{{display:inline-block;margin-top:24px;background:#0D1F0E;color:white;padding:12px 24px;
          border-radius:8px;text-decoration:none;font-weight:bold}}</style></head>
    <body>
      <h2>Sorry — we couldn't save that just now.</h2>
      <p>Your subscription and course access are unaffected.<br>
      Reply to any Meridian CPD email, or write to
      <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a>, and we'll set your preference for you.</p>
      <a class="btn" href="{BASE_URL}/my-cpd/dashboard">Back to my dashboard →</a>
    </body></html>""", status_code=200)


def _consent_question_page(email: str, token: str, choice: str) -> HTMLResponse:
    """Mail link checkers open links in emails by themselves, so opening a consent link
    must never record a choice: the reader confirms with a button (a POST) instead."""
    if not email or not hmac.compare_digest(consent_token(email), token or ""):
        return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Meridian CPD</title><meta name="viewport" content="width=device-width,initial-scale=1">
    <style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
    h2{{color:#0D1F0E}}p{{color:#5C6B5D;line-height:1.6}}</style></head>
    <body>
      <h2>This link has expired</h2>
      <p>To tell us whether you would like to hear about new courses and tools, reply to any
      Meridian CPD email or write to <a href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a>.
      Your subscription and course access are unaffected.</p>
    </body></html>""", status_code=400)
    yes_first = choice != "no"
    btn = lambda value, label, primary: (
        f'<form method="post" action="/my-cpd/consent/{value}" style="margin:12px 0">'
        f'<input type="hidden" name="email" value="{_esc(email)}"><input type="hidden" name="token" value="{_esc(token)}">'
        f'<button type="submit" style="width:100%;padding:13px;border-radius:8px;font-size:15px;font-weight:bold;'
        f'cursor:pointer;border:2px solid #0D1F0E;background:{"#0D1F0E" if primary else "white"};'
        f'color:{"white" if primary else "#0D1F0E"}">{label}</button></form>')
    buttons = (btn("yes", "Yes, keep me in the loop", yes_first) + btn("no", "No thanks, CPD only", not yes_first))
    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Meridian CPD</title><meta name="viewport" content="width=device-width,initial-scale=1">
    <style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
    h2{{color:#0D1F0E}}p{{color:#5C6B5D;line-height:1.6}}</style></head>
    <body>
      <h2>Hear about new courses and tools?</h2>
      <p>Now and then we develop new tools and resources for energy assessors and retrofit professionals.
      Would you like us to email <strong>{_esc(email)}</strong> about them? You can change your mind at any time.</p>
      {buttons}
    </body></html>""")


@app.get("/my-cpd/consent/yes", response_class=HTMLResponse)
async def consent_yes_page(email: str = "", token: str = ""):
    return _consent_question_page(email, token, "yes")


@app.get("/my-cpd/consent/no", response_class=HTMLResponse)
async def consent_no_page(email: str = "", token: str = ""):
    return _consent_question_page(email, token, "no")


async def _consent_form(request: Request):
    form = await request.form()
    email, token = str(form.get("email", "")), str(form.get("token", ""))
    ok = bool(email) and hmac.compare_digest(consent_token(email), token)
    return email, ok


@app.post("/my-cpd/consent/yes", response_class=HTMLResponse)
async def consent_yes(request: Request):
    email, ok = await _consent_form(request)
    if not ok:
        return _consent_question_page("", "", "yes")
    if not _save_marketing_consent(email, True):
        return _consent_not_saved_page()
    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Meridian CPD</title>
    <style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
    h2{{color:#0D1F0E}}p{{color:#5C6B5D;line-height:1.6}}
    .btn{{display:inline-block;margin-top:24px;background:#0D1F0E;color:white;padding:12px 24px;
          border-radius:8px;text-decoration:none;font-weight:bold}}</style></head>
    <body>
      <h2>Thanks — you're in the loop.</h2>
      <p>We'll only reach out when there's something genuinely useful for you.<br>
      No spam, no hard sell — ever.</p>
      <a class="btn" href="{BASE_URL}/my-cpd/dashboard">Back to my dashboard →</a>
    </body></html>""")


@app.post("/my-cpd/consent/no", response_class=HTMLResponse)
async def consent_no(request: Request):
    email, ok = await _consent_form(request)
    if not ok:
        return _consent_question_page("", "", "no")
    if not _save_marketing_consent(email, False):
        return _consent_not_saved_page()
    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Meridian CPD</title>
    <style>body{{font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:80px auto;padding:0 24px;text-align:center}}
    h2{{color:#0D1F0E}}p{{color:#5C6B5D;line-height:1.6}}
    .btn{{display:inline-block;margin-top:24px;background:#0D1F0E;color:white;padding:12px 24px;
          border-radius:8px;text-decoration:none;font-weight:bold}}</style></head>
    <body>
      <h2>No problem at all.</h2>
      <p>CPD only — we respect that. Your preference has been saved.<br>
      Your subscription and course access are completely unaffected.</p>
      <a class="btn" href="{BASE_URL}/my-cpd/dashboard">Back to my dashboard →</a>
    </body></html>""")


# ── Subscriber dashboard ──────────────────────────────────────────────────────

DASHBOARD_SECRET = os.environ.get("DASHBOARD_SECRET", secrets.token_hex(32))

@app.get("/my-cpd", response_class=HTMLResponse)
async def dashboard_login_page(request: Request):
    # If already logged in, redirect to dashboard
    token = request.cookies.get("session_token")
    if token and _verify_session_token(token):
        return RedirectResponse("/my-cpd/dashboard", status_code=302)
    msg = request.query_params.get("msg", "")
    msg_html = ""
    if msg == "sent":
        msg_html = '<div class="msg-ok">Check your inbox — we\'ve sent you a login link.</div>'
    elif msg == "invalid":
        msg_html = '<div class="msg-err">That link has expired or is invalid. Please request a new one.</div>'
    elif msg == "notfound":
        msg_html = '<div class="msg-err">No account found for that email. Have you purchased a course?</div>'
    elif msg == "sendfail":
        msg_html = '<div class="msg-err">We couldn\'t send the email just now. Please try again in a minute, or email hello@meridiancpd.co.uk.</div>'
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
<title>My CPD — Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #F5F5F0; display: flex; align-items: center;
       justify-content: center; min-height: 100vh; padding: 24px; }}
.card {{ background: white; border-radius: 14px; padding: 40px 36px; width: 100%;
         max-width: 420px; box-shadow: 0 4px 24px rgba(0,0,0,0.08); }}
.brand {{ font-family: 'Bebas Neue', sans-serif; font-size: 30px; font-weight: 400; color: #0D1F0E; letter-spacing: 0.06em;
          margin-bottom: 8px; }}
.brand span {{ background: #D4FF00; color: #0D1F0E; padding: 0 5px; border-radius: 2px; }}
.sub {{ color: #5C6B5D; font-size: 14px; margin-bottom: 32px; line-height: 1.5; }}
label {{ display: block; font-size: 13px; font-weight: 600; color: #374151; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px 14px; font-size: 15px; border: 1.5px solid #d1d5db;
         border-radius: 8px; outline: none; }}
input:focus {{ border-color: #8db600; box-shadow: 0 0 0 3px rgba(141,182,0,0.12); }}
.btn {{ margin-top: 18px; width: 100%; padding: 13px; background: #0D1F0E; color: white;
        font-size: 15px; font-weight: 700; border: none; border-radius: 8px; cursor: pointer; }}
.btn:hover {{ background: #D4FF00; color: #0D1F0E; }}
.hint {{ margin-top: 16px; font-size: 12px; color: #9ca3af; text-align: center; line-height: 1.5; }}
.msg-ok {{ background: #f0fdf4; border: 1px solid #86efac; color: #15803d; padding: 12px 16px;
           border-radius: 8px; font-size: 14px; margin-bottom: 20px; }}
.msg-err {{ background: #fef2f2; border: 1px solid #fca5a5; color: #dc2626; padding: 12px 16px;
            border-radius: 8px; font-size: 14px; margin-bottom: 20px; }}
</style>
</head><body>
<div class="card">
  <div class="brand">MERIDIAN <span>CPD</span></div>
  <p class="sub">Sign in to view your courses, track your CPD hours, and download your certificates.</p>
  {msg_html}
  <form method="POST" action="/my-cpd/send-link">
    <label for="email">Your email address</label>
    <input type="email" id="email" name="email" required placeholder="you@example.com" autocomplete="email">
    <button class="btn" type="submit">Send me a login link</button>
  </form>
  <p class="hint">We'll email you a secure one-click link. No password needed.</p>
</div>
</body></html>""")


@app.post("/my-cpd/send-link")
async def dashboard_send_link(request: Request):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()
    if not email:
        return RedirectResponse("/my-cpd?msg=invalid", status_code=302)

    # Check member exists
    result = supabase.table("members").select("id, name").eq("email", email).execute()
    if not result.data:
        return RedirectResponse("/my-cpd?msg=notfound", status_code=302)

    # Short-lived sign-in link (1 hour). It carries the member's record ID, not their email
    # address, so the link is short and does not expose the address to anything that
    # handles the URL. Opening it twice is fine: mail link checkers open links too.
    login_url = f"{BASE_URL}/my-cpd/login/{_login_token(result.data[0]['id'])}"

    # Send magic link email. Only say "sent" when Resend has accepted it.
    try:
        r = await email_sender.post_to_resend({
                "from": "Meridian CPD <hello@meridiancpd.co.uk>",
                "to": [email],
                "subject": "Your Meridian CPD login link",
                "text": (f"Your Meridian CPD login link\n\nOpen this link to sign in to My CPD. "
                         f"It works for 1 hour.\n\n{login_url}\n\nIf you didn't ask for this, ignore this "
                         f"email.\n\nMeridian CPD · meridiancpd.co.uk"),
                "html": f"""
                <div style="font-family: 'DM Sans', Arial, sans-serif;max-width:520px;margin:0 auto;padding:32px 24px">
                  <div style="font-size:20px;font-weight:900;color:#0D1F0E;margin-bottom:8px">
                    MERIDIAN <span style="background:#D4FF00;color:#0D1F0E;padding:0 5px;border-radius:2px">CPD</span>
                  </div>
                  <h2 style="color:#0D1F0E;font-size:18px;margin:24px 0 8px">Your login link</h2>
                  <p style="color:#5C6B5D;font-size:14px;line-height:1.6;margin-bottom:24px">
                    Click the button below to access your CPD dashboard. This link expires in 1 hour.
                  </p>
                  <a href="{login_url}"
                     style="display:inline-block;background:#0D1F0E;color:white;padding:14px 28px;
                            border-radius:8px;text-decoration:none;font-weight:700;font-size:15px">
                    Sign in to My CPD →
                  </a>
                  <p style="color:#5C6B5D;font-size:12px;margin-top:20px;line-height:1.5">
                    If the button doesn't work, copy this link into your browser:<br>
                    <a href="{login_url}" style="color:#4d7c0f;word-break:break-all">{login_url}</a>
                  </p>
                  <p style="color:#8A9E8B;font-size:12px;margin-top:32px;line-height:1.5">
                    If you didn't request this, ignore this email.<br>
                    Meridian CPD · meridiancpd.co.uk
                  </p>
                </div>""",
            })
        refused = f"{r.status_code} {(r.text or '')[:300]}" if r.status_code >= 400 else ""
    except Exception as e:
        refused = str(e)
    if refused:
        print(f"ERROR sending login link to {email}: {refused}")
        return RedirectResponse("/my-cpd?msg=sendfail", status_code=302)

    return RedirectResponse("/my-cpd?msg=sent", status_code=302)


@app.get("/my-cpd/login/{encoded_token}", response_class=HTMLResponse)
async def dashboard_magic_login(encoded_token: str):
    if "." in encoded_token:  # current format: member-id.expiry.signature
        member_id = _check_login_token(encoded_token)
        member = _login_member(member_id) if member_id else None
        if not member:
            return RedirectResponse("/my-cpd?msg=invalid", status_code=302)
        return _signed_in(member["email"])
    # Older links (sent before the change) carry the email address itself.
    try:
        import base64
        magic_token = base64.urlsafe_b64decode(encoded_token.encode()).decode()
        parts = magic_token.rsplit(":", 2)
        if len(parts) != 3:
            raise ValueError
        email, exp_str, sig = parts
        exp = int(exp_str)
        if time.time() > exp:
            return RedirectResponse("/my-cpd?msg=invalid", status_code=302)
        payload = f"{email}:{exp_str}"
        expected = hmac.new(DASHBOARD_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return RedirectResponse("/my-cpd?msg=invalid", status_code=302)
    except Exception:
        return RedirectResponse("/my-cpd?msg=invalid", status_code=302)
    return _signed_in(email)


_LOGIN_LINK_SECONDS = 3600


def _login_sig(member_id: str, exp: int) -> str:
    return hmac.new(DASHBOARD_SECRET.encode(), f"login:{member_id}:{exp}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def _login_token(member_id: str) -> str:
    exp = int(time.time()) + _LOGIN_LINK_SECONDS
    return f"{member_id}.{exp}.{_login_sig(member_id, exp)}"


def _check_login_token(token: str):
    """The member ID in a valid, unexpired sign-in token, else None."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1].isdigit():
        return None
    member_id, exp = parts[0], int(parts[1])
    if time.time() > exp or not hmac.compare_digest(parts[2], _login_sig(member_id, exp)):
        return None
    return member_id


def _login_member(member_id: str):
    try:
        res = supabase.table("members").select("id, email").eq("id", member_id).execute()
    except Exception as e:
        print(f"Sign-in lookup failed for member {member_id}: {e}")
        return None
    return res.data[0] if res.data else None


def _record_signin(email: str) -> None:
    """One row in member_signins per sign-in, for the daily report's "My CPD sign-ins".
    Never stops a sign-in: before migrations/2026-11-10_member_signins.sql is run the
    insert fails and is only logged."""
    try:
        found = supabase.table("members").select("id").eq("email", email).execute().data or []
        if found:
            supabase.table("member_signins").insert({"member_id": found[0]["id"]}).execute()
    except Exception as e:
        print(f"Sign-in not counted: {type(e).__name__}: {str(e)[:120]}")


def _signed_in(email: str) -> RedirectResponse:
    # Stay signed in on this device: a SESSION_DAYS cookie, signed, HTTP-only, secure.
    _record_signin(email)
    session_token = _make_session_token(email)
    response = RedirectResponse("/my-cpd/dashboard", status_code=302)
    response.set_cookie("session_token", session_token, max_age=86400 * SESSION_DAYS,
                        httponly=True, samesite="lax", secure=True)
    return response


def _billing_help_page() -> HTMLResponse:
    return HTMLResponse("""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Manage your subscription — Meridian CPD</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family: 'DM Sans', Arial, sans-serif;max-width:600px;margin:60px auto;padding:0 20px;color:#1f2a20">
<h2 style="color:#0D1F0E">Manage your subscription</h2>
<p style="line-height:1.6">We could not open the subscription page just now. To cancel or change
your subscription, email <a style="color:#4d7c0f" href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a>
from the address you subscribed with and we will action it.</p>
<p><a style="color:#4d7c0f" href="/my-cpd/dashboard">Back to my courses</a></p>
</body></html>""")


@app.get("/my-cpd/billing")
async def billing_portal(request: Request):
    """Sends a signed-in member to Stripe's customer portal to cancel or manage their subscription."""
    session_token = request.cookies.get("session_token")
    email = _verify_session_token(session_token) if session_token else None
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)
    res = supabase.table("members").select("*").eq("email", email).execute()
    member = res.data[0] if res.data else None
    customer_id = (member or {}).get("stripe_customer_id") or ""
    try:
        if not customer_id:
            found = stripe.Customer.list(email=email, limit=1)
            data = _g(found, "data", []) or []
            customer_id = _g(data[0], "id", "") if data else ""
        if not customer_id:
            return _billing_help_page()
        portal = stripe.billing_portal.Session.create(
            customer=customer_id, return_url=f"{BASE_URL}/my-cpd/dashboard")
        return RedirectResponse(_g(portal, "url"), status_code=303)
    except stripe.error.StripeError as e:
        print(f"ACTION NEEDED: customer portal failed for {email}: {e}")
        return _billing_help_page()


@app.get("/my-cpd/logout")
async def dashboard_logout():
    response = RedirectResponse("/my-cpd", status_code=302)
    response.delete_cookie("session_token")
    return response


# ── Member area ────────────────────────────────────────────────────────────────
# The dark green streaming layout approved on 6 November 2026 (member_ui.py holds the
# look and the poster template). Pages:
#   /my-cpd/dashboard                     home: continue, hours this year, your series, the library
#   /my-cpd/series                        the Field Work series
#   /my-cpd/series/{series_id}            one series: cover, introduction, three parts, progress
#   /my-cpd/course/{course_id}            one course: the material, objectives, the completion panel
#   /my-cpd/course/{course_id}/complete   POST: completion inside the app (same code path as /complete)
#   /my-cpd/certificates                  every certificate earned, hours by calendar year
#   /my-cpd/certificates/{number}.pdf     the member's own certificate as a PDF
#   /my-cpd/certificates/record.pdf       the member's CPD record for one year (?year=YYYY)
#   /my-cpd/marks/add, /my-cpd/marks/remove  POST: favourites and read later
# The emailed completion link (/complete/{token}) still works for anyone who does not sign in.

SESSION_DAYS = 90  # stay signed in on the member's device


def _make_session_token(email: str) -> str:
    exp = int(time.time()) + 86400 * SESSION_DAYS
    payload = f"{email}:{exp}"
    sig = hmac.new(DASHBOARD_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"

def _verify_session_token(token: str):
    """Returns email if valid, None if invalid/expired."""
    try:
        parts = token.rsplit(":", 2)
        if len(parts) != 3:
            return None
        email, exp_str, sig = parts
        exp = int(exp_str)
        if time.time() > exp:
            return None
        payload = f"{email}:{exp_str}"
        expected = hmac.new(DASHBOARD_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        return email
    except Exception:
        return None


def _signed_in_email(request: Request):
    token = request.cookies.get("session_token")
    return _verify_session_token(token) if token else None


def _get_dashboard_member(session_token: str = Cookie(default=None)):
    if not session_token:
        return None
    return _verify_session_token(session_token)


def _course_text(course_id: str) -> dict:
    return COURSE_TEXT.get(course_id, {})


def _where_label(course_id: str) -> str:
    return member_ui.WHERE_LABEL.get(_course_text(course_id).get("where", ""), "")


def _series_of(course_id: str) -> tuple[str, dict | None]:
    sid = COURSES.get(course_id, {}).get("series", "")
    return (sid, SERIES[sid]) if sid in SERIES else ("", None)


def _poster(course_id: str) -> str:
    sid, s = _series_of(course_id)
    return member_ui.course_poster(COURSES.get(course_id, {"title": course_id}), _course_text(course_id),
                                   len(s["courses"]) if s else 0)


def _short(course_id: str) -> str:
    return member_ui.short_title(str(COURSES.get(course_id, {}).get("title", course_id)))


def one_per_course(certs: list) -> list:
    """The member's certificates with one per course: where a course has more than one
    (issued before the database enforced one per member per course), the earliest stands
    and the others are left out of My certificates, the hours tally and the CPD record so
    hours are never counted twice. Nothing is deleted and /verify still answers for every
    number. Order of the input is kept."""
    first: dict = {}
    for c in certs:
        key = c.get("course_id")
        held = first.get(key)
        if held is None or str(c.get("issued_at") or "") < str(held.get("issued_at") or ""):
            first[key] = c
    keep = {id(c) for c in first.values()}
    return [c for c in certs if id(c) in keep]


def _member_state(email: str) -> dict | None:
    """Everything the member pages need about one signed-in member, read once."""
    member_res = supabase.table("members").select("*").eq("email", email).execute()
    if not member_res.data:
        return None
    member = member_res.data[0]
    member_id = member["id"]
    is_sub = subscription_active(member)
    sub_ended = member.get("plan") == "subscription" and not is_sub
    refresh_catalogue()

    purchases = supabase.table("purchases").select("course_id, purchased_at").eq("member_id", member_id).execute().data or []
    purchased_ids = {p["course_id"] for p in purchases}
    completions = supabase.table("completions").select(
        "course_id, completed_at, completion_token, downloaded_at").eq("member_id", member_id).execute().data or []
    completed = {c["course_id"]: c for c in completions if c.get("completed_at")}
    pending = {c["course_id"]: c["completion_token"] for c in completions if not c.get("completed_at")}
    opened = {c["course_id"]: c["downloaded_at"] for c in completions if c.get("downloaded_at")}
    certs = one_per_course(supabase.table("certificates").select("*").eq(
        "member_id", member_id).order("issued_at", desc=True).execute().data or [])
    cert_by_course = {}
    for cert in certs:
        cert_by_course.setdefault(cert.get("course_id"), cert)

    # Which courses the member holds: subscribers the whole library, single buyers their
    # purchases, and a lapsed subscriber keeps what they downloaded or completed.
    if is_sub:
        library = {k: v for k, v in COURSES.items() if k != "SUBSCRIPTION"}
    else:
        keep = set(purchased_ids)
        if sub_ended:
            keep |= {c["course_id"] for c in completions if c.get("completed_at") or c.get("downloaded_at")}
        library = {k: COURSES[k] for k in COURSES if k in keep and k != "SUBSCRIPTION"}

    return {
        "marks": _member_marks(member_id),
        "member": member, "member_id": member_id, "email": email,
        "name": member.get("name") or email.split("@")[0].title(),
        "is_sub": is_sub, "sub_ended": sub_ended, "purchased": purchased_ids,
        "completions": completions, "completed": completed, "pending": pending, "opened": opened,
        "certs": certs, "cert_by_course": cert_by_course, "library": library,
    }


# ── Favourites and read later ──────────────────────────────────────────────────
# One row per member, course and kind in member_marks (migrations/2026-11-08_platform_phase_2.sql).
# Until that table exists the reads fail quietly and the buttons are not shown.
MARK_KINDS = {"favourite": "Favourites", "read_later": "Read later"}


def _member_marks(member_id: str) -> dict | None:
    """{kind: [course ids, newest first]} for one member, or None if the table is not there."""
    try:
        rows = supabase.table("member_marks").select("course_id, kind, created_at").eq(
            "member_id", member_id).order("created_at", desc=True).execute().data or []
    except Exception as e:
        print(f"member_marks not readable (run migrations/2026-11-08_platform_phase_2.sql?): {e}")
        return None
    marks = {k: [] for k in MARK_KINDS}
    for r in rows:
        if r.get("kind") in marks and r.get("course_id") not in marks[r["kind"]]:
            marks[r["kind"]].append(r.get("course_id"))
    return marks


@app.post("/my-cpd/marks/{action}")
async def member_mark(action: str, request: Request):
    """Add or remove a favourite or read-later mark for the signed-in member. The member
    is always the one in the session; a member id in the form is ignored. Answers JSON to
    the page's script and a redirect back to the dashboard without it."""
    wants_json = "application/json" in request.headers.get("accept", "")
    def answer(status: int, ok: bool, on: bool = False):
        if wants_json:
            return JSONResponse({"ok": ok, "on": on}, status_code=status)
        if status in (401,):
            return RedirectResponse("/my-cpd", status_code=302)
        if not ok:
            raise HTTPException(status_code=status, detail="Could not save that")
        return RedirectResponse("/my-cpd/dashboard", status_code=303)
    email = _signed_in_email(request)
    member = _member_by_email(email) if email else None
    if not member:
        return answer(401, False)
    form = await request.form()
    course_id, kind = str(form.get("course_id") or ""), str(form.get("kind") or "")
    if action not in ("add", "remove") or kind not in MARK_KINDS:
        return answer(400, False)
    if course_id not in COURSES or course_id == "SUBSCRIPTION":
        return answer(404, False)
    try:
        table = supabase.table("member_marks")
        if action == "add":
            have = table.select("id").eq("member_id", member["id"]).eq("course_id", course_id).eq("kind", kind).execute().data
            if not have:
                try:
                    supabase.table("member_marks").insert({"member_id": member["id"], "course_id": course_id, "kind": kind}).execute()
                except Exception as e:
                    # A second request for the same mark (a double click) lost the race to the
                    # unique index: the mark is there, which is what was asked for.
                    if "23505" not in str(e) and "duplicate key" not in str(e).lower():
                        raise
        else:
            table.delete().eq("member_id", member["id"]).eq("course_id", course_id).eq("kind", kind).execute()
    except Exception as e:
        print(f"member_marks not writable (run migrations/2026-11-08_platform_phase_2.sql?): {e}")
        return answer(503, False)
    return answer(200, True, action == "add")


def _course_status(st: dict, course_id: str) -> str:
    """done | held | prog | none, for the pills."""
    if course_id in st["cert_by_course"] or course_id in st["completed"]:
        return "done"
    if course_id in UNDER_REVIEW:
        return "held"
    if course_id in st["opened"]:
        return "prog"
    return "none"


_STATUS_PILL = {
    "done": '<span class="status done">Certificate issued</span>',
    "held": '<span class="status held">Being updated</span>',
    "prog": '<span class="status prog">In progress</span>',
    "none": '<span class="status none">No certificate yet</span>',
}


def _download_links(course_id: str) -> str:
    """The direct file links (the same /download routes the emails use), which also record
    that the material was opened."""
    if _is_deck(course_id):
        return (f'<a href="/download/{course_id}">Download slides</a>'
                f'<a href="/download/{course_id}/notes">Notes PDF</a>')
    return f'<a href="/download/{course_id}">Download PDF</a>'


def _tags(course_id: str) -> list[str]:
    return member_ui.course_tags(COURSES.get(course_id, {}), _course_text(course_id))


def _search_text(*parts) -> str:
    return _esc(" ".join(str(p or "") for p in parts).lower())


def _mark_buttons(st: dict, course_id: str) -> str:
    """Add to favourites and Read later, as small forms the page's script sends with fetch.
    Nothing is shown when the marks table is not there."""
    marks = st.get("marks")
    if marks is None:
        return ""
    out = ""
    for kind, icon, off_label, on_label in (("favourite", "heart", "Add to favourites", "In favourites"),
                                            ("read_later", "later", "Read later", "In read later")):
        on = course_id in marks.get(kind, [])
        label = on_label if on else off_label
        out += (f'<form class="mark" method="post" action="/my-cpd/marks/{"remove" if on else "add"}" data-course="{course_id}" data-kind="{kind}">'
                f'<input type="hidden" name="course_id" value="{course_id}"><input type="hidden" name="kind" value="{kind}">'
                f'<button type="submit" class="icon-btn{" on" if on else ""}" aria-pressed="{"true" if on else "false"}" '
                f'aria-label="{label}" title="{label}" data-off="{off_label}" data-on="{on_label}">{member_ui.ICON[icon]}</button></form>')
    return out


def _course_card(st: dict, course_id: str) -> str:
    """One poster card: cover, title, one-line statement, hours and where, certificate
    status, the primary action (Watch now for a deck, Read now for notes), Info, Add to
    favourites, Read later, and the Download links."""
    course = COURSES.get(course_id, {})
    text = _course_text(course_id)
    status = _course_status(st, course_id)
    held = course_id in st["library"]
    sid, s = _series_of(course_id)
    meta = [member_ui.hours_label(course.get("cpd_hours", 0))]
    if _where_label(course_id):
        meta.append(_where_label(course_id))
    if s:
        meta.append(_series_label(course_id))
    pills = _STATUS_PILL[status] if held or status == "done" else '<span class="status none">Not in your library</span>'
    if status != "held" and course_id in UNDER_REVIEW:
        pills += " " + _STATUS_PILL["held"]
    files = ""
    if course_id in UNDER_REVIEW:
        primary = ""
        info = f"/my-cpd/course/{course_id}" if held else f"{SITE_URL}/courses.html?open={quote(course_id)}"
    elif held:
        primary = (f'<a class="btn btn-p btn-sm" href="/download/{course_id}" target="_blank" rel="noopener">'
                   f'{"Watch now" if _is_deck(course_id) else "Read now"}</a>')
        info = f"/my-cpd/course/{course_id}"
        files = _download_links(course_id)
        if status == "done":
            files += f'<a href="/my-cpd/course/{course_id}">Certificate</a>'
    else:
        primary = f'<a class="btn btn-s btn-sm main" href="{SITE_URL}/courses.html?open={quote(course_id)}">See the course</a>'
        info = f"{SITE_URL}/courses.html?open={quote(course_id)}"
    return f"""<div class="card" data-course="{course_id}" data-tags="{' '.join(_tags(course_id))}" data-q="{_search_text(course.get('title'), text.get('desc'), course_id, _where_label(course_id), s['title'] if s else '')}">
  <div class="cover">{_poster(course_id)}</div>
  <div class="body">
    <div class="title">{_esc(str(course.get('title', course_id)))}</div>
    <div class="stmt">{_esc(member_ui.statement(text.get('desc', '')))}</div>
    <div class="meta">{'<span class="dot"></span>'.join(_esc(m) for m in meta)}</div>
    <div class="meta">{pills}</div>
    <div class="acts">{primary}<a class="btn btn-s btn-sm" href="{info}">Info</a>{_mark_buttons(st, course_id)}</div>
    {f'<div class="files">{files}</div>' if files else ''}
  </div></div>"""


def _series_progress(st: dict, series_id: str) -> tuple[int, int]:
    """(parts with a certificate, parts in the member's library)."""
    parts = SERIES[series_id]["courses"]
    done = sum(1 for cid in parts if _course_status(st, cid) == "done")
    held = sum(1 for cid in parts if cid in st["library"])
    return done, held


def _series_card(st: dict, series_id: str) -> str:
    s = SERIES[series_id]
    parts = s["courses"]
    done, held = _series_progress(st, series_id)
    n = len(parts)
    items = "".join(
        f'<li class="{ {"done": "done", "prog": "prog"}.get(_course_status(st, cid), "") }">Part {COURSES.get(cid, {}).get("part", i + 1)}: {_esc(_short(cid))}</li>'
        for i, cid in enumerate(parts))
    hours = sum(float(COURSES.get(cid, {}).get("cpd_hours", 0)) for cid in parts)
    where = _where_label(parts[0])
    if not held:
        bottom = (f'<div class="meta"><span class="status none">Not in your library</span></div>'
                  f'<div class="acts"><a class="btn btn-p btn-sm" href="{SITE_URL}/courses.html#seriesGrid">Buy the series, £39.99</a>'
                  f'<a class="btn btn-s btn-sm" href="/my-cpd/series/{series_id}">See the parts</a></div>')
    else:
        label = "View series" if done == n else ("Continue series" if done or any(cid in st["opened"] for cid in parts) else "Start series")
        bottom = (f'<div class="progress" style="margin-top:2px"><div class="bar"><div class="fill" style="width:{done / n * 100:.0f}%"></div></div>'
                  f'<div class="lbl">{done} of {n} parts complete · {_n(done, "certificate")}</div></div>'
                  f'<div class="acts"><a class="btn {"btn-s" if done == n else "btn-p"} btn-sm" href="/my-cpd/series/{series_id}">{label}</a></div>')
    return f"""<div class="card series">
  <div class="cover">{member_ui.series_poster(s['title'])}</div>
  <div class="body">
    <div class="title">{_esc(s['title'])}</div>
    <div class="stmt">{_esc(member_ui.statement(SERIES_INTRO.get(series_id, '')))}</div>
    <ul class="series-parts">{items}</ul>
    <div class="meta">{_esc(member_ui.hours_label(hours))}<span class="dot"></span>{_esc(where)}<span class="dot"></span>A certificate for each part</div>
    {bottom}
  </div></div>"""


def _row(title: str, cards: list[str], more: str = "", href: str = "") -> str:
    if not cards:
        return ""
    link = f'<a href="{href}">{_esc(more)}</a>' if more else ""
    return f'<section class="row"><div class="row-head"><h2>{_esc(title)}</h2>{link}</div><div class="rail">{"".join(cards)}</div></section>'


def _year_tally(certs: list, year: int) -> tuple[float, int]:
    """(CPD hours, certificates) issued in one calendar year."""
    mine = [c for c in certs if str(c.get("issued_at") or "")[:4] == str(year)]
    return sum(float(c.get("cpd_hours") or 0) for c in mine), len(mine)


def _series_order(st: dict) -> list[str]:
    """Series in progress first, then partly done, then not started, then finished."""
    def score(sid):
        parts = SERIES[sid]["courses"]
        done, held = _series_progress(st, sid)
        if not held:
            return 4
        if any(_course_status(st, cid) == "prog" for cid in parts):
            return 0
        if done == len(parts):
            return 3
        return 1 if done else 2
    return sorted(SERIES, key=score)


def _series_hero(st: dict, sid: str) -> str:
    """The dashboard hero for one series, with the member's progress through it; '' for no series."""
    if sid not in SERIES:
        return ""
    s = SERIES[sid]
    parts = s["courses"]
    n = len(parts)
    done, held = _series_progress(st, sid)
    hours = sum(float(COURSES[cid].get("cpd_hours", 0)) for cid in parts)
    items = "".join(f"<li>Part {COURSES[cid].get('part', i + 1)}: {_esc(_short(cid))}</li>" for i, cid in enumerate(parts))
    if held:
        nxt = next((cid for cid in parts if cid in st["library"] and _course_status(st, cid) != "done"), "")
        if nxt:
            label = f"{'Continue' if nxt in st['opened'] else 'Start'} Part {COURSES[nxt].get('part')}"
            first = f'<a class="btn btn-p" href="/my-cpd/course/{nxt}">{label}</a>'
        else:
            first = f'<a class="btn btn-p" href="/my-cpd/series/{sid}">View series</a>'
        progress = (f'<div class="progress"><div class="bar"><div class="fill" style="width:{done / n * 100:.0f}%"></div></div>'
                    f'<div class="lbl">{done} of {n} parts complete · {_n(done, "certificate")} issued</div></div>')
    else:
        first = f'<a class="btn btn-p" href="{SITE_URL}/courses.html#seriesGrid">Buy the series, £39.99</a>'
        progress = ""
    hero = f"""<section class="hero series-hero"><div>
    <div class="kicker">New series</div>
    <h1>{_esc(s['title'])}</h1>
    <div class="sub">{_esc(member_ui.hours_label(hours))} · {_esc(_where_label(parts[0]))} · A certificate for each part</div>
    <ul class="parts">{items}</ul>{progress}
    <div class="actions">{first}<a class="btn btn-s" href="/my-cpd/series/{sid}">Series info</a></div>
  </div><div class="poster">{member_ui.series_poster(s['title'])}</div></section>"""
    return hero


def _newest_series() -> str:
    """The series whose parts were published last (ties go to the one defined last), or ''
    when no series is complete in the catalogue."""
    def key(item):
        i, sid = item
        pubs = [str(COURSES[cid].get("published") or "") for cid in SERIES[sid]["courses"] if cid in COURSES]
        return (max(pubs or [""]), min(pubs or [""]), i)
    return max(enumerate(x for x in SERIES if series_courses(x)), key=key, default=(0, ""))[1]


@app.get("/my-cpd/dashboard", response_class=HTMLResponse)
async def subscriber_dashboard(request: Request):
    email = _signed_in_email(request)
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)
    st = _member_state(email)
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    member, member_id, member_name, is_sub, sub_ended = st["member"], st["member_id"], st["name"], st["is_sub"], st["sub_ended"]
    purchased_ids = st["purchased"]

    # For subscribers: ensure every course has a completion token so completing works.
    # Tokens are created lazily on first dashboard load — no email needed, just DB record.
    if is_sub:
        for cid in [k for k in COURSES if is_available(k)]:
            if cid not in st["completed"] and cid not in st["pending"]:
                st["pending"][cid] = create_completion_token(member_id, cid)

    year = datetime.now(timezone.utc).year
    hours_year, certs_year = _year_tally(st["certs"], year)

    # Hero: the newest Field Work series, with the member's own progress through it.
    hero = _series_hero(st, _newest_series())

    # Rows, built from the member's own data and the course tags. A course can sit in more
    # than one row; the search and the topic chips work over one flat list of every course.
    catalogue = [cid for cid in COURSES if cid != "SUBSCRIPTION" and (cid in st["library"] or is_available(cid))]
    tags = {cid: _tags(cid) for cid in catalogue}
    held_first = lambda ids: sorted(ids, key=lambda cid: cid not in st["library"])
    cont_ids = sorted((cid for cid in catalogue if cid in st["library"] and _course_status(st, cid) == "prog"),
                      key=lambda cid: str(st["opened"].get(cid) or ""), reverse=True)
    done_ids = sorted((cid for cid in catalogue if _course_status(st, cid) == "done"),
                      key=lambda cid: str((st["cert_by_course"].get(cid) or {}).get("issued_at")
                                          or st["completed"].get(cid, {}).get("completed_at") or ""), reverse=True)
    marks = st.get("marks") or {}
    series_ids = [x for x in _series_order(st) if is_sub or _series_progress(st, x)[1]]
    other_series = [x for x in SERIES if x not in series_ids and series_courses(x)]
    new_ids = sorted((cid for cid in catalogue if "new" in tags[cid]), key=lambda cid: str(COURSES[cid].get("published")), reverse=True)
    card = lambda cid: _course_card(st, cid)
    rows = [
        _row("Continue where you left off", [card(cid) for cid in cont_ids]),
        _row("Your series", [_series_card(st, x) for x in series_ids], "All series", "/my-cpd/series"),
        _row("Favourites", [card(cid) for cid in marks.get("favourite", []) if cid in tags]),
        _row("Read later", [card(cid) for cid in marks.get("read_later", []) if cid in tags]),
        _row("New", [card(cid) for cid in held_first(new_ids)]),
    ]
    for tag, label in member_ui.TOPICS:
        extra = [_series_card(st, x) for x in other_series] if tag == "field-work" else []
        rows.append(_row(label, extra + [card(cid) for cid in held_first([c for c in catalogue if tag in tags[c]])]))
    rows.append(_row("Completed", [card(cid) for cid in done_ids], "My certificates", "/my-cpd/certificates"))
    chips = '<button type="button" class="chip on" data-tag="">All</button>' + "".join(
        f'<button type="button" class="chip" data-tag="{tag}">{_esc(label)}</button>'
        for tag, label in member_ui.TOPICS if any(tag in t for t in tags.values()))
    finder = f"""<div class="finder">
    <label class="search">{member_ui.ICON['search']}<input id="q" type="search" placeholder="Search courses" aria-label="Search courses" autocomplete="off"></label>
    <div class="chips" role="group" aria-label="Topics">{chips}</div></div>"""
    results = (f'<section class="results" aria-live="polite"><div class="row-head"><h2>Results</h2></div>'
               f'<div class="rail">{"".join(card(cid) for cid in held_first(catalogue))}</div>'
               f'<p class="empty" id="noMatch" hidden>Nothing matches that search.</p></section>')

    # Upsell banner — shown only to single-course buyers
    upsell_html = "" if is_sub else upsell_banner()

    plan_badge = ("Annual Subscription" if is_sub else
                  "Subscription ended" if sub_ended else "Pay Per Course")
    manage_link = (' &nbsp;·&nbsp; <a href="/my-cpd/billing" style="text-decoration:underline">'
                   'Manage or cancel subscription</a>') if member.get("plan") == "subscription" else ""

    body = member_ui.topbar(member_name, "Home") + hero + f"""
<main class="wrap">
  <p class="muted" style="font-size:13px;margin-bottom:18px">{_esc(email)} &nbsp;·&nbsp; {plan_badge}{manage_link} &nbsp;·&nbsp;
    <a href="{SITE_URL}/courses.html" style="text-decoration:underline">Browse all courses</a></p>
  <div class="tally">
    <div><div class="num">{hours_year:g}</div><div class="lab">CPD hours with Meridian in {year}</div></div>
    <div><div class="num">{certs_year}</div><div class="lab">certificates of completion</div></div>
    <div class="note">This counts what you completed here. Check your own scheme's CPD rules for what you need in a year.</div>
    <a class="btn btn-s btn-sm" href="/my-cpd/certificates">My certificates</a>
    <a class="btn btn-s btn-sm record-btn" href="/my-cpd/certificates/record.pdf?year={year}">Download CPD record (PDF)</a>
  </div>
  {upsell_html}
  {finder}
  <div class="rows" id="rows">{"".join(rows)}{results}</div>
  {_member_news_panel()}
</main>""" + member_ui.LIBRARY_JS
    return HTMLResponse(member_ui.page("My CPD", body))


def _member_news_panel() -> str:
    """The News panel on My CPD: only items an admin has switched on that also pass
    news.member_block_reason. Title (linked to the source), source and date; none of the admin
    actions. Nothing to show (or the column not added yet): no panel at all."""
    items = news.member_items(supabase)
    if not items:
        return ""
    lis = "".join(
        f'<li class="news-m"><a class="news-m-title" href="{_esc(i["url"])}" target="_blank" rel="noopener">{_esc(i.get("title") or "")}</a>'
        f'<div class="news-m-meta">{_esc(i.get("source") or "")} · {_esc(member_ui.fmt_date(i.get("published_at")))}</div></li>'
        for i in items)
    return (f'<section class="row news-panel" aria-labelledby="newsHead"><div class="row-head"><h2 id="newsHead">News</h2></div>'
            f'<ul class="news-list">{lis}</ul></section>')


@app.get("/my-cpd/series", response_class=HTMLResponse)
async def member_series_index(request: Request):
    email = _signed_in_email(request)
    st = _member_state(email) if email else None
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    cards = "".join(_series_card(st, sid) for sid in _series_order(st))
    body = member_ui.topbar(st["name"], "Series") + f"""
<main class="wrap">
  <div class="kicker">Field Work</div>
  <h1 class="h-display" style="font-size:54px;margin:6px 0 10px">The Field Work series</h1>
  <p class="muted" style="max-width:640px;margin-bottom:24px">Three courses on one subject. Each part has its own certificate of completion as you finish it.</p>
  <div class="rail" style="flex-wrap:wrap">{cards}</div>
</main>"""
    return HTMLResponse(member_ui.page("Series", body, provider_line=False))


@app.get("/my-cpd/series/{series_id}", response_class=HTMLResponse)
async def member_series_page(series_id: str, request: Request):
    email = _signed_in_email(request)
    st = _member_state(email) if email else None
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    s = SERIES.get(series_id)
    if not s:
        raise HTTPException(status_code=404, detail="Series not found")
    parts = s["courses"]
    n = len(parts)
    done, held = _series_progress(st, series_id)
    hours = sum(float(COURSES.get(cid, {}).get("cpd_hours", 0)) for cid in parts)
    intro = SERIES_INTRO.get(series_id, "")

    rows = ""
    next_action = ""
    for i, cid in enumerate(parts, 1):
        c = COURSES.get(cid, {"title": cid, "cpd_hours": 0, "part": i})
        part_no = c.get("part", i)
        status = _course_status(st, cid)
        cert = st["cert_by_course"].get(cid)
        if cid not in st["library"]:
            side = (f'<span class="status none">Not in your library</span>'
                    f'<a class="btn btn-s btn-sm" href="{SITE_URL}/courses.html#seriesGrid">Buy the series, £39.99</a>')
        elif cid in UNDER_REVIEW:
            side = (_STATUS_PILL["done"] if status == "done" else "") + _STATUS_PILL["held"]
        elif status == "done" and cert:
            side = (f'<span class="status done">Certificate issued {_esc(member_ui.fmt_date(cert.get("issued_at")))}</span>'
                    f'<span class="certno">{_esc(str(cert.get("cert_number") or ""))}</span>'
                    f'<a class="btn btn-s btn-sm" href="/my-cpd/certificates/{_esc(str(cert.get("cert_number") or ""))}.pdf">Download PDF</a>'
                    f'<a class="btn btn-s btn-sm" href="/my-cpd/course/{cid}">Open again</a>')
        elif status == "done":
            side = _STATUS_PILL["done"] + f'<a class="btn btn-s btn-sm" href="/my-cpd/course/{cid}">Open again</a>'
        elif status == "prog":
            side = _STATUS_PILL["prog"] + f'<a class="btn btn-p btn-sm" href="/my-cpd/course/{cid}">Continue Part {part_no}</a>'
            next_action = next_action or f'<a class="btn btn-p" href="/my-cpd/course/{cid}">Continue Part {part_no}</a>'
        else:
            side = _STATUS_PILL["none"] + f'<a class="btn btn-p btn-sm" href="/my-cpd/course/{cid}">Open Part {part_no}</a>'
            next_action = next_action or f'<a class="btn btn-p" href="/my-cpd/course/{cid}">Open Part {part_no}</a>'
        rows += f"""<div class="part"><div class="cover">{_poster(cid)}</div>
  <div><div class="kicker">Part {part_no} of {n} · {_esc(member_ui.hours_label(c.get('cpd_hours', 0)))}</div>
    <h3>{_esc(_short(cid))}</h3><p>{_esc(_course_text(cid).get('desc', ''))}</p></div>
  <div class="side">{side}</div></div>"""
    if not held:
        next_action = f'<a class="btn btn-p" href="{SITE_URL}/courses.html#seriesGrid">Buy the series, £39.99</a>'
    elif not next_action:
        next_action = '<a class="btn btn-s" href="/my-cpd/certificates">View certificates</a>'

    body = member_ui.topbar(st["name"], "Series") + f"""
<section class="page-head">
  <div class="poster">{member_ui.series_poster(s['title'])}</div>
  <div>
    <div class="crumb"><a href="/my-cpd/series">Series</a> › Field Work</div>
    <div class="kicker">Field Work series</div>
    <h1>{_esc(s['title'])}</h1>
    <p class="intro">{_esc(intro)}</p>
    <div class="facts"><span class="fact">{_esc(member_ui.hours_label(hours))}</span><span class="fact">Three parts</span>
      <span class="fact">A certificate for each part</span><span class="fact">{_esc(_where_label(parts[0]))}</span></div>
    <div class="progress"><div class="bar"><div class="fill" style="width:{done / n * 100:.0f}%"></div></div>
      <div class="lbl">{done} of {n} parts complete · {_n(done, 'certificate')} issued</div></div>
    <div style="display:flex;gap:12px;margin-top:18px;flex-wrap:wrap">{next_action}</div>
  </div>
</section>
<main class="wrap">
  <h2 class="section-title">The three parts</h2>
  {rows}
  <h2 class="section-title" style="margin-top:28px">Certificates from this series</h2>
  <div class="panel" style="display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap">
    <div><b>{done} of {n} issued.</b> <span class="muted">Each certificate is listed in My certificates with its number, a PDF and a verify link.</span></div>
    <a class="btn btn-s btn-sm" href="/my-cpd/certificates">Open My certificates</a>
  </div>
</main>"""
    return HTMLResponse(member_ui.page(s["title"], body, provider_line=False))


def _not_in_library_page(course_id: str, name: str) -> HTMLResponse:
    body = member_ui.topbar(name, "Home") + f"""
<main class="wrap"><div class="kicker">Not in your library</div>
  <h1 class="h-display" style="font-size:44px;margin:6px 0 12px">This course is not in your library</h1>
  <p class="muted" style="max-width:560px">Buy it on the courses page and it appears here, ready to open.</p>
  <div style="display:flex;gap:12px;margin-top:18px"><a class="btn btn-p" href="{SITE_URL}/courses.html?open={quote(course_id)}">See the course</a>
  <a class="btn btn-s" href="/my-cpd/dashboard">Back to My CPD</a></div></main>"""
    return HTMLResponse(member_ui.page("Not in your library", body, provider_line=False), status_code=404)


def _course_page(st: dict, course_id: str, notice: str = "", email_failed: bool = False, status_code: int = 200) -> HTMLResponse:
    c = COURSES[course_id]
    text = _course_text(course_id)
    sid, s = _series_of(course_id)
    n = len(s["courses"]) if s else 0
    part_no = c.get("part")
    cert = st["cert_by_course"].get(course_id)
    opened = course_id in st["opened"]
    deck = _is_deck(course_id)
    step_html = ""

    if deck:
        materials = (f'<a class="material" href="/download/{course_id}">{member_ui.ICON["deck"]}<div><b>Open the slide deck</b><span>For the site visit</span></div></a>'
                     f'<a class="material" href="/download/{course_id}/notes">{member_ui.ICON["notes"]}<div><b>Open the written notes</b><span>The written course, for the desk</span></div></a>')
        step1 = "Open the slide deck or the notes and work through the course."
        locked_note = "Open the slide deck or the notes first. Then you can confirm."
    else:
        materials = f'<a class="material" href="/download/{course_id}">{member_ui.ICON["notes"]}<div><b>Open the written notes</b><span>The written course, as a PDF</span></div></a>'
        step1 = "Open the written notes and work through the course."
        locked_note = "Open the written notes first. Then you can confirm."
    objectives = "".join(f"<li>{_esc(o)}</li>" for o in text.get("objectives", []))

    if cert:
        number = str(cert.get("cert_number") or "")
        next_btn = ""
        if s and part_no and part_no < n:
            nxt = s["courses"][part_no]
            next_btn = f'<a class="btn btn-p" style="margin-top:12px" href="/my-cpd/course/{nxt}">Next: Part {part_no + 1}, {_esc(_short(nxt))}</a>'
        elif s:
            next_btn = f'<a class="btn btn-p" style="margin-top:12px" href="/my-cpd/series/{sid}">Back to the series</a>'
        copy_note = ('<p class="small">We could not send the email copy just now. Download the PDF here, or email '
                     '<a class="u" href="mailto:hello@meridiancpd.co.uk">hello@meridiancpd.co.uk</a> quoting the certificate number.</p>'
                     if email_failed else
                     '<p class="small">Saved in <a class="u" href="/my-cpd/certificates">My certificates</a>. A copy is on its way to your email.</p>')
        panel = f"""<aside class="complete">
  <div class="kicker" style="color:#4d7c0f">Certificate of completion</div>
  <h2>Certificate issued</h2>
  <div class="step ok"><b class="n">1</b><span>{step1}</span></div>
  <div class="step ok"><b class="n">2</b><span>Tick the declaration below.</span></div>
  <div class="step ok"><b class="n">3</b><span>Your certificate is issued here straight away. We email you a copy.</span></div>
  <div class="issued">
    <div style="font-size:13px;color:#5C6B5D">Certificate number</div>
    <div class="certno">{_esc(number)}</div>
    <div style="font-size:13px;margin-top:6px">{_esc(str(cert.get('course_title') or c['title']))}<br>{_esc(member_ui.hours_label(cert.get('cpd_hours') or c['cpd_hours']))} · completed {_esc(member_ui.fmt_date(cert.get('issued_at')))} · issued to {_esc(str(cert.get('member_name') or st['name']))}</div>
    <div class="acts"><a class="btn btn-dark btn-sm" href="/my-cpd/certificates/{_esc(number)}.pdf">Download PDF</a><a class="btn btn-line btn-sm" href="/verify/{_esc(number)}">Verify</a></div>
    {copy_note}
    {next_btn}
  </div></aside>"""
        fact_status = "Certificate issued"
        step_st = _step_state(st["member_id"], course_id)
        if step_st["live"]:
            step_html = _step_form(f"/my-cpd/course/{course_id}/feedback", f"/my-cpd/course/{course_id}",
                                   ask_feedback=not step_st["feedback_given"], ask_reflection=not step_st["reflection"])
            mine = _reflection_html(step_st["reflection"])
            if mine:
                step_html = f'{_STEP_CSS}<div class="panel" style="margin-top:28px"><h2>Your reflection</h2>{mine}</div>' + step_html
    elif course_id in UNDER_REVIEW:
        panel = ('<aside class="complete"><div class="kicker" style="color:#4d7c0f">Certificate of completion</div><h2>Course being updated</h2>'
                 '<p class="small">This course is being updated. It opens again when the new edition is published.</p></aside>')
        fact_status = "Being updated"
    else:
        err = f'<div class="err">{_esc(notice)}</div>' if notice else ""
        lock = "" if opened else f'<div class="locked">{locked_note}</div>'
        panel = f"""<aside class="complete">
  <div class="kicker" style="color:#4d7c0f">Certificate of completion</div>
  <h2>Get your certificate</h2>
  <div class="step {'ok' if opened else ''}"><b class="n">1</b><span>{step1}</span></div>
  <div class="step"><b class="n">2</b><span>Tick the declaration below.</span></div>
  <div class="step"><b class="n">3</b><span>Your certificate is issued here straight away. We email you a copy.</span></div>
  <form method="post" action="/my-cpd/course/{course_id}/complete" onsubmit="this.querySelector('button[type=submit]').disabled=true">
    <label class="name" for="cert_name">Name on your certificate</label>
    <input type="text" id="cert_name" name="cert_name" value="{_esc(st['name'])}" required {'' if opened else 'disabled'}>
    <div class="hint">Use your name as your scheme holds it.</div>
    <label class="declare"><input type="checkbox" name="confirm" required {'' if opened else 'disabled'}><span>I confirm I have read and understood the course material.</span></label>
    <button type="submit" class="btn btn-p" {'' if opened else 'disabled'}>Confirm completion and get my certificate</button>
    {lock}{err}
  </form>
  <p class="small">Your certificate of completion appears in My certificates as soon as you confirm. Check your own scheme's CPD rules for how to log it.</p>
</aside>"""
        fact_status = "In progress" if opened else "No certificate yet"

    if s:
        crumb = f'<a href="/my-cpd/series">Series</a> › <a href="/my-cpd/series/{sid}">{_esc(s["title"])}</a> › Part {part_no} of {n}'
        kicker = _esc(s["title"])
        part_fact = f'<span class="fact">Part {part_no} of {n}</span>'
    else:
        crumb = '<a href="/my-cpd/dashboard">My CPD</a> › Course'
        kicker = _esc({"DEA": "For DEAs", "RA": "Retrofit", "ALL": "All assessors"}.get(text.get("strand", ""), "Course"))
        part_fact = f'<span class="fact">{_esc(course_id)}</span>'
    top = f'<div class="notice">{_esc(notice)}</div>' if notice and cert else ""
    body = member_ui.topbar(st["name"], "Series" if s else "Home") + f"""
<section class="page-head">
  <div class="poster">{_poster(course_id)}</div>
  <div>
    <div class="crumb">{crumb}</div>
    <div class="kicker">{kicker}</div>
    <h1>{_esc(_short(course_id))}</h1>
    <p class="intro">{_esc(text.get('desc', ''))}</p>
    <div class="facts"><span class="fact">{_esc(member_ui.hours_label(c['cpd_hours']))}</span><span class="fact">{_esc(_where_label(course_id))}</span>{part_fact}<span class="fact">{fact_status}</span></div>
  </div>
</section>
<main class="wrap">{top}<div class="two-col">
  <div>
    <h2 class="section-title">Course material</h2>
    <div class="materials">{materials}</div>
    <div class="panel"><h2>What you will be able to do</h2><ul>{objectives}</ul></div>
  </div>
  {panel}
</div>{step_html}</main>"""
    return HTMLResponse(member_ui.page(str(c["title"]), body, provider_line=False), status_code=status_code)


@app.get("/my-cpd/course/{course_id}", response_class=HTMLResponse)
async def member_course_page(course_id: str, request: Request):
    email = _signed_in_email(request)
    st = _member_state(email) if email else None
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    if course_id not in COURSES or course_id == "SUBSCRIPTION":
        raise HTTPException(status_code=404, detail="Course not found")
    if course_id not in st["library"]:
        return _not_in_library_page(course_id, st["name"])
    if course_id in UNDER_REVIEW:
        return _under_review_page(course_id)
    # The completion record is what /download marks as opened, so make sure there is one.
    if course_id not in st["completed"] and course_id not in st["pending"]:
        token = ensure_completion_token(st["member_id"], course_id)
        if token:
            st["pending"][course_id] = token
    q = request.query_params
    notice = ("Your certificate has been issued." if q.get("issued") == "1" else
              "Thank you. Your answers are saved." if q.get("saved") == "1" else "")
    return _course_page(st, course_id, notice=notice, email_failed=q.get("sent") == "0")


@app.post("/my-cpd/course/{course_id}/complete", response_class=HTMLResponse)
async def member_course_complete(course_id: str, request: Request):
    """Completion inside the app: the same certificate path as the emailed link, so the
    numbering, the PDF and the email copy are identical."""
    email = _signed_in_email(request)
    st = _member_state(email) if email else None
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    if course_id not in COURSES or course_id == "SUBSCRIPTION":
        raise HTTPException(status_code=404, detail="Course not found")
    if course_id not in st["library"]:
        return _not_in_library_page(course_id, st["name"])
    if course_id in UNDER_REVIEW:
        return _under_review_page(course_id)
    if course_id in st["cert_by_course"]:
        return RedirectResponse(f"/my-cpd/course/{course_id}", status_code=303)
    form = await request.form()
    if not form.get("confirm"):
        return _course_page(st, course_id, notice="Tick the declaration to confirm you have read the course.", status_code=400)
    rows = supabase.table("completions").select("*").eq("member_id", st["member_id"]).eq(
        "course_id", course_id).is_("completed_at", "null").execute().data or []
    row = next((r for r in rows if r.get("downloaded_at")), None)
    if not row:
        if not rows:
            ensure_completion_token(st["member_id"], course_id)
        return _course_page(st, course_id, notice="Open the course material first, then confirm.", status_code=400)
    result = await _issue_certificate(row, email, st["name"], _clean_cert_name(form.get("cert_name")))
    print(f"In-app completion: {result['cert_number']} for member {st['member_id']} ({course_id})"
          + (" (already held)" if result["already_held"] else ""))
    return RedirectResponse(f"/my-cpd/course/{course_id}?issued=1&sent={1 if result['email_sent'] or result['already_held'] else 0}",
                            status_code=303)



@app.post("/my-cpd/course/{course_id}/feedback")
async def member_course_feedback(course_id: str, request: Request):
    """The optional step inside the app, for a course the member has completed."""
    email = _signed_in_email(request)
    member = _member_by_email(email) if email else None
    if not member:
        return RedirectResponse("/my-cpd", status_code=302)
    if course_id not in COURSES or course_id == "SUBSCRIPTION":
        raise HTTPException(status_code=404, detail="Course not found")
    rows = supabase.table("completions").select("*").eq("member_id", member["id"]).eq(
        "course_id", course_id).not_.is_("completed_at", "null").execute().data or []
    if not rows:
        return RedirectResponse(f"/my-cpd/course/{course_id}", status_code=303)
    rows.sort(key=lambda r: str(r.get("completed_at") or ""))
    saved = await _save_step(rows[0], member, await request.form())
    ok = saved["feedback"] or saved["reflection"]
    return RedirectResponse(f"/my-cpd/course/{course_id}" + ("?saved=1" if ok else ""), status_code=303)

@app.get("/my-cpd/certificates", response_class=HTMLResponse)
async def member_certificates(request: Request):
    email = _signed_in_email(request)
    st = _member_state(email) if email else None
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    certs = st["certs"]
    years = sorted({str(c.get("issued_at") or "")[:4] for c in certs if c.get("issued_at")}, reverse=True)
    this_year = str(datetime.now(timezone.utc).year)
    chosen = request.query_params.get("year", "")
    if chosen != "all" and chosen not in years:
        chosen = this_year if (this_year in years or not years) else years[0]
    shown = certs if chosen == "all" else [c for c in certs if str(c.get("issued_at") or "")[:4] == chosen]
    hours = sum(float(c.get("cpd_hours") or 0) for c in shown)

    reflections = _reflections_by_course(st["member_id"])
    rows = ""
    for cert in shown:
        cid = str(cert.get("course_id") or "")
        number = str(cert.get("cert_number") or "")
        sid, s = _series_of(cid)
        part = f' · {_esc(s["title"])}, Part {COURSES[cid].get("part")}' if s else ""
        mine = _reflection_html(reflections.get(cid))
        refl = f'<details style="margin-top:6px"><summary class="muted" style="font-size:12px;cursor:pointer">Your reflection</summary>{mine}</details>' if mine else ""
        rows += f"""<tr>
  <td><div class="t"><div class="thumb">{_poster(cid)}</div><div><b style="font-size:14px">{_esc(str(cert.get('course_title') or ''))}</b>
    <div class="muted" style="font-size:12px">{_esc(cid)}{part}</div>{refl}</div></div></td>
  <td style="white-space:nowrap">{_esc(member_ui.fmt_date(cert.get('issued_at')))}</td>
  <td style="white-space:nowrap">{_esc(member_ui.hours_label(cert.get('cpd_hours') or 0))}</td>
  <td><span class="certno">{_esc(number)}</span></td>
  <td class="acts"><a class="lnk" href="/my-cpd/certificates/{_esc(number)}.pdf">Download PDF</a>
      <a class="lnk" href="/verify/{_esc(number)}">Verify</a></td></tr>"""
    if not rows:
        rows = '<tr><td colspan="5" class="empty" style="text-align:center">No certificates yet. Complete a course and it appears here.</td></tr>'
    options = "".join(f'<option value="{y}" {"selected" if y == chosen else ""}>{y}</option>' for y in years)
    options += f'<option value="all" {"selected" if chosen == "all" else ""}>All years</option>'
    label_year = "all years" if chosen == "all" else chosen
    body = member_ui.topbar(st["name"], "My certificates") + f"""
<main class="wrap">
  <div class="kicker">My certificates</div>
  <h1 class="h-display" style="font-size:54px;margin:6px 0 18px">Every certificate you have earned</h1>
  <div class="tally">
    <div><div class="num">{hours:g}</div><div class="lab">CPD hours in {_esc(label_year)}</div></div>
    <div><div class="num">{len(shown)}</div><div class="lab">certificates of completion</div></div>
    <div class="note">Each certificate carries its own number and a verify link. Check your own scheme's CPD rules for what it accepts and how to log it.</div>
  </div>
  <form class="toolbar" method="get" action="/my-cpd/certificates">
    <label class="muted" style="font-size:13px">Year <select class="select" name="year" onchange="this.form.submit()">{options}</select></label>
    <noscript><button class="btn btn-s btn-sm" type="submit">Show</button></noscript>
    <a class="btn btn-p btn-sm record-btn" href="/my-cpd/certificates/record.pdf?year={this_year if chosen == "all" else chosen}">Download CPD record (PDF)</a>
  </form>
  <table class="cert-table"><thead><tr><th>Course</th><th>Completed</th><th>CPD hours</th><th>Certificate number</th><th></th></tr></thead>
  <tbody>{rows}</tbody></table>
</main>{_STEP_CSS if reflections else ""}"""
    return HTMLResponse(member_ui.page("My certificates", body, provider_line=False))


@app.get("/my-cpd/certificates/record.pdf")
async def member_cpd_record(request: Request):
    """The signed-in member's CPD record for one calendar year (?year=YYYY, default this
    year) as a PDF: only their own certificates, read by the member id from the session.
    Declared before /my-cpd/certificates/{number}.pdf so 'record' is never read as a number."""
    email = _signed_in_email(request)
    member = _member_by_email(email) if email else None
    if not member:
        return RedirectResponse("/my-cpd", status_code=302)
    this_year = datetime.now(timezone.utc).year
    try:
        year = int(request.query_params.get("year") or this_year)
        if not 2000 <= year <= this_year + 1:
            raise ValueError
    except ValueError:
        year = this_year
    certs = supabase.table("certificates").select("*").eq("member_id", member["id"]).execute().data or []
    certs = [c for c in one_per_course(certs)
             if c.get("member_id") == member["id"] and str(c.get("issued_at") or "")[:4] == str(year)]
    # The learner's own reflection goes into the record under the course it belongs to.
    reflections = _reflections_by_course(member["id"]) if certs else {}
    certs = [{**c, "reflection_learned": reflections[c.get("course_id")].get("reflection_learned"),
              "reflection_change": reflections[c.get("course_id")].get("reflection_change")}
             if c.get("course_id") in reflections else c for c in certs]
    latest = max(certs, key=lambda c: str(c.get("issued_at") or ""), default={})
    name = str(latest.get("member_name") or member.get("name") or email.split("@")[0].title())
    pdf = generate_cpd_record(name, year, certs)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="Meridian-CPD-record-{year}.pdf"'})


@app.get("/my-cpd/certificates/{cert_number}.pdf")
async def member_certificate_pdf(cert_number: str, request: Request):
    """The member's own certificate, drawn again from its record. Another member's number
    is a 404, not a 403: it gives nothing away."""
    email = _signed_in_email(request)
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)
    member = _member_by_email(email)
    if not member:
        return RedirectResponse("/my-cpd", status_code=302)
    res = supabase.table("certificates").select("*").eq("cert_number", cert_number).eq("member_id", member["id"]).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Certificate not found")
    cert = res.data[0]
    issued = str(cert.get("issued_at") or "")[:10]
    try:
        issued_date = datetime.strptime(issued, "%Y-%m-%d").strftime("%-d %B %Y")
    except ValueError:
        issued_date = issued
    pdf = generate_certificate(
        cert_number=str(cert["cert_number"]),
        member_name=str(cert.get("member_name") or member.get("name") or "Assessor"),
        course_id=str(cert.get("course_id") or ""),
        course_title=str(cert.get("course_title") or ""),
        cpd_hours=float(cert.get("cpd_hours") or 0),
        issued_date=issued_date,
    )
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="Meridian-CPD-Certificate-{cert["cert_number"]}.pdf"'})


# ── Admin panel ────────────────────────────────────────────────────────────────

# No built-in fallback: this repository is public, so a default password in the code
# would be known to anyone. If ADMIN_PASSWORD is not set, the admin area stays shut.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
security = HTTPBasic()

_ADMIN_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #efefe8; color: #1f2a20; font-size: 14px; }
.topbar { background: #0D1F0E; color: white; padding: 14px 28px;
          display: flex; align-items: center; gap: 16px; }
.topbar h1 { font-family: 'Bebas Neue', sans-serif; font-size: 26px; font-weight: 400; letter-spacing: 0.06em; }
.topbar span { background: #D4FF00; color: #0D1F0E; padding: 2px 10px; border-radius: 20px;
               font-size: 11px; font-weight: 600; letter-spacing: 0.5px; }
.nav { background: #162818; display: flex; gap: 2px; padding: 0 24px; }
.nav a { color: #8A9E8B; text-decoration: none; padding: 10px 16px;
         font-size: 13px; font-weight: 500; border-bottom: 2px solid transparent; }
.nav a:hover, .nav a.active { color: white; border-bottom-color: #D4FF00; }
.main { padding: 28px; max-width: 1200px; }
.stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 28px; }
.stat { background: white; border-radius: 10px; padding: 20px 24px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.08); border-top: 3px solid #8db600; }
.stat .val { font-size: 32px; font-weight: 800; color: #0D1F0E; line-height: 1.1; }
.stat .lbl { color: #5C6B5D; font-size: 12px; font-weight: 600;
             text-transform: uppercase; letter-spacing: 0.5px; margin-top: 4px; }
.stat .sub { color: #8A9E8B; font-size: 11px; margin-top: 2px; }
.card { background: white; border-radius: 10px; padding: 20px 24px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.08); margin-bottom: 24px; }
.card h2 { font-size: 14px; font-weight: 700; color: #0D1F0E; margin-bottom: 16px;
           text-transform: uppercase; letter-spacing: 0.5px; }
table { width: 100%; border-collapse: collapse; }
th { text-align: left; font-size: 11px; font-weight: 700; color: #5C6B5D;
     text-transform: uppercase; letter-spacing: 0.5px; padding: 8px 12px;
     border-bottom: 2px solid #e3e5dc; }
td { padding: 10px 12px; border-bottom: 1px solid #efefe8; vertical-align: middle; }
tr:last-child td { border-bottom: none; }
tr:hover td { background: #F5F5F0; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 10px;
         font-size: 11px; font-weight: 600; white-space: nowrap; }
button { background: #0D1F0E; color: white; border: none; border-radius: 6px; padding: 7px 14px;
         font-size: 12px; font-weight: 600; cursor: pointer; }
button:hover { background: #D4FF00; color: #0D1F0E; }
.badge-sub { background: #dcfce7; color: #15803d; }
.badge-single { background: #dbeafe; color: #1d4ed8; }
.badge-ok { background: #dcfce7; color: #15803d; }
.badge-warn { background: #fef9c3; color: #854d0e; }
.badge-off { background: #fee2e2; color: #dc2626; }
.empty { color: #8A9E8B; text-align: center; padding: 32px; font-size: 13px; }
.section { margin-bottom: 32px; }
.course-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px; }
.course-card { border: 1px solid #e3e5dc; border-radius: 8px; padding: 14px 16px; }
.layout { display: flex; align-items: flex-start; }
.layout .main { flex: 1; min-width: 0; }
.newsbar { width: 320px; flex-shrink: 0; padding: 28px 24px 28px 0; position: sticky; top: 0;
           max-height: 100vh; overflow-y: auto; }
.newsbar h3 { font-size: 12px; font-weight: 700; color: #0D1F0E; text-transform: uppercase;
              letter-spacing: 0.5px; display: flex; justify-content: space-between; align-items: baseline;
              margin-bottom: 10px; }
.newsbar h3 a { font-size: 11px; color: #4d7c0f; text-decoration: none; text-transform: none; letter-spacing: 0; }
.news-item { background: white; border-radius: 8px; padding: 10px 12px; margin-bottom: 8px;
             box-shadow: 0 1px 2px rgba(0,0,0,0.06); border-left: 3px solid #8db600; }
.news-item.read { border-left-color: #e3e5dc; }
.news-item.read .news-title { font-weight: 500; color: #4a574b; }
.news-title { display: block; font-size: 13px; font-weight: 700; color: #0D1F0E; text-decoration: none;
              line-height: 1.35; }
.news-title:hover { color: #4d7c0f; }
.news-meta { font-size: 11px; color: #8A9E8B; margin-top: 4px; }
.news-tags { margin-top: 5px; display: flex; gap: 4px; flex-wrap: wrap; }
.news-tag { font-size: 10px; font-weight: 600; background: #f1fbc8; color: #3f6212; padding: 1px 6px; border-radius: 8px; }
.news-actions { margin-top: 6px; display: flex; gap: 10px; }
.news-actions a { font-size: 11px; color: #5C6B5D; text-decoration: none; cursor: pointer; }
.news-actions a:hover { color: #4d7c0f; }
.news-brief { margin-top: 8px; padding: 10px 12px; background: #f7ffd6; border-radius: 6px; }
.news-brief ul { margin: 0 0 0 16px; padding: 0; }
.news-brief li { font-size: 12.5px; color: #1f2a20; line-height: 1.45; margin-bottom: 5px; }
.news-brief .why { font-size: 12px; color: #0D1F0E; font-weight: 600; margin-top: 6px; }
.news-brief .how { font-size: 10.5px; color: #8A9E8B; margin-top: 6px; }
.news-share { margin-top: 6px; font-size: 11px; color: #8A9E8B; }
.news-share a { color: #4d7c0f; font-weight: 600; cursor: pointer; margin-left: 6px; }
.news-share.on { color: #15803d; font-weight: 600; }
.news-share.off { color: #a16207; }
.news-summary { font-size: 12px; color: #4a574b; margin-top: 4px; line-height: 1.4; }
@media (max-width: 1100px) { .layout { flex-direction: column; } .newsbar { width: auto; padding: 0 28px 28px; position: static; max-height: none; } }
.course-card .cid { font-size: 11px; color: #4d7c0f; font-weight: 700;
                    letter-spacing: 0.5px; margin-bottom: 4px; }
.course-card .ctitle { font-size: 13px; font-weight: 600; color: #1f2a20; margin-bottom: 6px; }
.course-card .cmeta { font-size: 11px; color: #5C6B5D; }
.revenue { color: #15803d; font-weight: 700; }
.badge-test { background: #efefe8; color: #5C6B5D; }
.badge-free { background: #ede9fe; color: #6d28d9; }
.badge-end { background: #efefe8; color: #4a574b; }
.filters { display: flex; flex-wrap: wrap; gap: 6px; margin: -4px 0 16px; }
.filters a { font-size: 12px; padding: 4px 10px; border-radius: 14px; background: #efefe8;
             color: #334155; text-decoration: none; }
.filters a.on { background: #0D1F0E; color: white; }
.note { color: #5C6B5D; font-size: 12px; margin: -6px 0 14px; line-height: 1.5; }
@media (max-width: 900px) { .stats { grid-template-columns: repeat(2, 1fr); } .main { padding: 16px; } }
a.vlink { color: #4d7c0f; text-decoration: none; font-size: 12px; }
a.vlink:hover { text-decoration: underline; }
"""


def _check_admin(credentials: HTTPBasicCredentials = Depends(security)):
    if not ADMIN_PASSWORD:
        raise HTTPException(
            status_code=503,
            detail="Admin is switched off: set the ADMIN_PASSWORD variable on the hosting service.",
        )
    if not secrets.compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode()):
        raise HTTPException(
            status_code=401,
            detail="Incorrect password",
            headers={"WWW-Authenticate": "Basic realm='Meridian CPD Admin'"},
        )
    return credentials


# ── Test purchase endpoint (admin only) ────────────────────────────────────────

@app.get("/test-purchase", response_class=HTMLResponse)
async def test_purchase_form(credentials=Depends(_check_admin)):
    course_options = "".join(
        f'<option value="{cid}">{cid} — {c["title"]}</option>'
        for cid, c in COURSES.items() if cid != "SUBSCRIPTION"
    )
    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Test Purchase — Meridian CPD Admin</title>
    <style>body{{font-family:Arial;max-width:500px;margin:60px auto;padding:0 20px}}
    h2{{color:#0D1F0E}}label{{display:block;margin-top:16px;font-weight:bold;font-size:13px}}
    input,select{{width:100%;box-sizing:border-box;padding:10px;margin-top:6px;border:1px solid #d1d5db;border-radius:6px;font-size:14px}}
    button{{margin-top:24px;width:100%;padding:12px;background:#0D1F0E;color:white;font-size:15px;font-weight:bold;border:none;border-radius:6px;cursor:pointer}}
    button:hover{{background:#D4FF00;color:#0D1F0E}}
    .warn{{background:#fef9c3;border:1px solid #d97706;padding:12px;border-radius:6px;font-size:13px;margin-bottom:20px}}</style>
    </head><body>
    <h2>Test Purchase</h2>
    <div class="warn">Fires a real email and logs a test record to Supabase. Use your own email.</div>
    <form method="POST" action="/test-purchase">
      <label>Email address (receives the course email)</label>
      <input type="email" name="email" required placeholder="hello@meridiancpd.co.uk">
      <label>Name</label>
      <input type="text" name="name" placeholder="Matt Test">
      <label>Course</label>
      <select name="course_id">{course_options}</select>
      <button type="submit">Fire Test Purchase</button>
    </form>
    <p style="margin-top:20px"><a style="color:#4d7c0f" href="/admin">← Back to admin</a></p>
    </body></html>
    """)


@app.post("/test-purchase", response_class=HTMLResponse)
async def test_purchase(request: Request, credentials=Depends(_check_admin)):
    form = await request.form()
    email = str(form.get("email", "")).strip()
    name = str(form.get("name", "")).strip() or email.split("@")[0].title()
    course_id = str(form.get("course_id", "MER-DEA-001")).strip()

    if not email:
        return HTMLResponse("<p>email is required</p>", status_code=400)

    course = COURSES.get(course_id)
    if not course:
        return HTMLResponse(f"<p>Unknown course_id: {course_id}</p>", status_code=400)
    if course_id in UNDER_REVIEW:
        return HTMLResponse(f"<p>{course_id} is withdrawn for revision and cannot be sent.</p>", status_code=400)

    fake_session_id = f"cs_test_{secrets.token_hex(8)}"
    member = get_or_create_member(email, name, "cus_test", "single")
    member_id = member["id"]
    log_purchase(member_id, course_id, fake_session_id, 0)  # tests are never revenue
    token = create_completion_token(member_id, course_id)
    completion_link = f"{BASE_URL}/complete/{token}"

    await send_course_email(
        to_email=email, to_name=name, course_title=str(course["title"]),
        course_id=course_id, completion_link=completion_link, is_subscription=False,
        **_course_email_kwargs(course_id),
    )

    return HTMLResponse(f"""
    <html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet"><title>Test Purchase Fired — Meridian CPD</title>
    <style>body{{font-family:Arial;max-width:600px;margin:60px auto;padding:0 20px}}
    .ok{{background:#f0fdf4;border:2px solid #22c55e;border-radius:8px;padding:20px;margin:20px 0}}
    code{{background:#efefe8;padding:2px 6px;border-radius:4px}}a{{color:#4d7c0f}}</style></head>
    <body><h2 style="color:#0D1F0E">Test Purchase Fired</h2>
    <div class="ok">
      <p><strong>Email sent to:</strong> {email}</p>
      <p><strong>Course:</strong> {course['title']} ({course_id})</p>
      <p><strong>Completion link:</strong> <a href="{completion_link}">{completion_link}</a></p>
    </div>
    <p>Check {email} — PDF should arrive within 30 seconds. Click the completion link to test certificate generation.</p>
    <p><a href="/admin">← Back to admin</a></p>
    </body></html>
    """)


def _nav(active: str) -> str:
    tabs = [
        ("dashboard", "Dashboard"),
        ("members", "Members"),
        ("contacts", "Contacts"),
        ("outreach", "Outreach"),
        ("followup", "Follow-up"),
        ("news", "News"),
        ("courses", "Courses"),
        ("certificates", "Certificates"),
        ("system", "System"),
    ]
    links = "".join(
        f'<a href="/admin/{t}" class="{"active" if t == active else ""}">{label}</a>'
        for t, label in tabs
    )
    return f"""
    <div class="topbar">
      <h1>MERIDIAN CPD</h1><span>ADMIN</span>
    </div>
    <nav class="nav">{links}</nav>
    """


def _page(title: str, nav_active: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&display=swap" rel="stylesheet">
<title>{title} — Meridian CPD Admin</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{_ADMIN_CSS}</style>
</head>
<body>
{_nav(nav_active)}
<div class="layout"><div class="main">{body}</div>{_news_sidebar() if nav_active != "news" else ""}</div>
<script>{_NEWS_JS}</script>
</body></html>""")


# ── News sidebar (news.py) ─────────────────────────────────────────────────────

_NEWS_JS = """
function newsAct(id, action, el) {
  fetch('/admin/news/' + id + '/' + action, {method: 'POST'}).then(function () {
    var card = el.closest('.news-item');
    if (action === 'dismiss') { card.remove(); } else { card.classList.add('read'); }
  });
  return false;
}
function newsOpen(id, el) {
  var card = el.closest('.news-item');
  var box = card.querySelector('.news-brief');
  if (!box.hidden) { box.hidden = true; return false; }
  box.hidden = false;
  card.classList.add('read');
  if (box.getAttribute('data-loaded')) { return false; }
  box.innerHTML = '<div class="news-meta">Preparing a brief…</div>';
  fetch('/admin/news/' + id + '/brief').then(function (r) { return r.json(); }).then(function (d) {
    box.innerHTML = d.html; box.setAttribute('data-loaded', '1');
  }).catch(function () { box.innerHTML = '<div class="news-meta">Could not prepare a brief. Use the source link.</div>'; });
  return false;
}
function newsShare(id, on, el) {
  fetch('/admin/news/' + id + '/' + (on ? 'members' : 'withdraw'), {method: 'POST'})
    .then(function (r) { return r.json().then(function (d) { return [r.ok, d]; }); })
    .then(function (x) {
      if (!x[0]) { alert(x[1].error || 'Could not change this item.'); return; }
      var box = el.closest('.news-share');
      box.outerHTML = x[1].html;
    });
  return false;
}
function newsCopy(btn) {
  var t = btn.getAttribute('data-post');
  if (navigator.clipboard) { navigator.clipboard.writeText(t); }
  btn.textContent = 'Copied';
  setTimeout(function () { btn.textContent = 'Copy as post'; }, 1500);
  return false;
}
"""


def _news_card(item: dict, with_summary: bool = False) -> str:
    url = str(item.get("url") or "")
    if not url.startswith(("http://", "https://")):
        return ""
    iid = _esc(str(item.get("id") or ""))
    title = _esc(item.get("title") or "")
    when = str(item.get("published_at") or "")[:10]
    tags = "".join(f'<span class="news-tag">{_esc(t)}</span>' for t in (item.get("tags") or []))
    post = f"{item.get('title') or ''} ({item.get('source') or ''}) {url}"
    summary = (f'<div class="news-summary">{_esc(item.get("summary") or "")}</div>'
               if with_summary and item.get("summary") else "")
    return f"""
    <div class="news-item{' read' if item.get('read_at') else ''}">
      <a class="news-title" href="{_esc(url)}" onclick="return newsOpen('{iid}', this)">{title}</a>
      <div class="news-meta">{_esc(item.get('source') or '')} · {_esc(when)}</div>
      {summary}
      {f'<div class="news-tags">{tags}</div>' if tags else ''}
      <div class="news-brief" hidden></div>
      <div class="news-actions">
        <a href="{_esc(url)}" target="_blank" rel="noopener" onclick="newsAct('{iid}', 'read', this)">Source ↗</a>
        <a onclick="return newsAct('{iid}', 'read', this)">Mark read</a>
        <a onclick="return newsAct('{iid}', 'dismiss', this)">Hide</a>
        <a data-post="{_esc(post)}" onclick="return newsCopy(this)">Copy as post</a>
      </div>
      {_news_share(item)}
    </div>"""


def _news_share(item: dict) -> str:
    """Admin only: the per-item switch for My CPD. Off by default; an item the member rule
    keeps out says why and has no switch."""
    iid = _esc(str(item.get("id") or ""))
    reason = news.member_block_reason(item)
    if reason:
        return f'<div class="news-share off">Kept from members: {_esc(reason)}</div>'
    if item.get("member_visible") is True:
        return (f'<div class="news-share on">Shown to members '
                f'<a onclick="return newsShare(\'{iid}\', false, this)">Withdraw</a></div>')
    return (f'<div class="news-share">Not shown to members '
            f'<a onclick="return newsShare(\'{iid}\', true, this)">Show to members</a></div>')


def _news_sidebar() -> str:
    try:
        items = news.latest(supabase, limit=12)
    except Exception as e:
        print(f"News sidebar: {e}")
        return ""
    cards = "".join(_news_card(i) for i in items) or (
        '<div class="news-meta">Nothing yet. The first check runs a couple of minutes after the app starts, '
        'then every few hours.</div>')
    return f'<aside class="newsbar"><h3>News &amp; insights <a href="/admin/news">All news →</a></h3>{cards}</aside>'


# ── Back-office classification ─────────────────────────────────────────────────
# Test purchases (Admin → Test Purchase) use session ids starting "cs_test_" and the
# customer id "cus_test". Addresses on our own domain or example domains, and any listed
# in ADMIN_TEST_EMAILS (comma-separated, set in Railway), are also treated as tests.
# Tests are left out of every count and total, and can be shown with the Tests filter.
_TEST_DOMAINS = {"meridiancpd.co.uk", "example.com", "example.org"}

_MEMBER_STATUS = {  # key: (label, badge class, what it means)
    "subscriber":  ("Subscriber", "badge-sub", "Active subscription confirmed by Stripe"),
    "unconfirmed": ("Subscriber, unconfirmed", "badge-warn",
                    "Marked as a subscriber here but not yet matched to a Stripe subscription. "
                    "Run Sync from Stripe; any still listed have no subscription in Stripe"),
    "ended":       ("Subscription ended", "badge-end", "Stripe subscription has ended"),
    "buyer":       ("Course buyer", "badge-single", "Paid for one or more single courses"),
    "free":        ("Free course", "badge-free", "Took a free course (promo code), paid nothing"),
    "none":        ("No purchase", "badge-end", "Signed up but no purchase recorded"),
    "test":        ("Test", "badge-test", "Test account or test purchase"),
}


def _test_emails() -> set:
    return {e.strip().lower() for e in os.environ.get("ADMIN_TEST_EMAILS", "").split(",") if e.strip()}


def _is_test_purchase(p: dict) -> bool:
    return str(p.get("stripe_session_id") or "").startswith("cs_test_")


def _purchases_by_member() -> dict:
    res = supabase.table("purchases").select(
        "member_id, course_id, amount_gbp, stripe_session_id, purchased_at").execute()
    out: dict = {}
    for p in (res.data or []):
        out.setdefault(p.get("member_id"), []).append(p)
    return out


def classify_member(m: dict, purchases: list, test_emails: set | None = None) -> tuple[str, float]:
    """(status key, total paid in £ excluding tests) for one member."""
    test_emails = _test_emails() if test_emails is None else test_emails
    email = (m.get("email") or "").strip().lower()
    real = [p for p in purchases if not _is_test_purchase(p)]
    paid = round(sum(float(p.get("amount_gbp") or 0) for p in real), 2)
    if (m.get("stripe_customer_id") == "cus_test" or email in test_emails
            or email.split("@")[-1] in _TEST_DOMAINS or (purchases and not real)):
        return "test", paid
    if m.get("plan") == "subscription":
        if not subscription_active(m):
            return "ended", paid
        return ("subscriber" if m.get("subscription_expires_at") else "unconfirmed"), paid
    if paid > 0:
        return "buyer", paid
    return ("free" if real else "none"), paid


def _n(count: int, word: str, plural: str | None = None) -> str:
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def _course_label(cid: str) -> str:
    if cid == "SUBSCRIPTION":
        return "Annual subscription"
    if cid == "SERIES":
        return "Field Work series (which one is not recorded: see the deploy log)"
    title = str(COURSES.get(cid, {}).get("title", ""))
    label = f"{cid} · {title}" if title else (cid or "—")
    series = _series_label(cid)
    return f"{label} · {series}" if series else label


def _status_badge(key: str) -> str:
    label, cls, meaning = _MEMBER_STATUS[key]
    return f'<span class="badge {cls}" title="{meaning}">{label}</span>'


def _classified_members():
    members = supabase.table("members").select("*").order("joined_at", desc=True).execute().data or []
    by_member = _purchases_by_member()
    tests = _test_emails()
    rows = []
    for m in members:
        key, paid = classify_member(m, by_member.get(m.get("id"), []), tests)
        rows.append((m, key, paid, by_member.get(m.get("id"), [])))
    return rows


@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(credentials=Depends(_check_admin)):
    rows = _classified_members()
    real = [r for r in rows if r[1] != "test"]
    count = lambda k: sum(1 for r in real if r[1] == k)
    test_ids = {r[0].get("id") for r in rows if r[1] == "test"}
    n_tests = len(test_ids)

    paid_purchases = [p for r in real for p in r[3] if not _is_test_purchase(p) and float(p.get("amount_gbp") or 0) > 0]
    revenue = sum(float(p.get("amount_gbp") or 0) for p in paid_purchases)

    certs = supabase.table("certificates").select("id, member_id").execute().data or []
    comps = supabase.table("completions").select("id, member_id").not_.is_("completed_at", "null").execute().data or []
    n_certs = sum(1 for c in certs if c.get("member_id") not in test_ids)
    n_comps = sum(1 for c in comps if c.get("member_id") not in test_ids)

    # Renewals coming up: promises (discounts, extra months) must be applied in Stripe before these dates
    now = datetime.now(timezone.utc)
    upcoming = []
    for m, key, paid, _ in real:
        if key != "subscriber":
            continue
        try:
            exp = datetime.fromisoformat(str(m["subscription_expires_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        renew = exp - timedelta(days=SUB_GRACE_DAYS)
        if renew - now <= timedelta(days=60):
            upcoming.append((renew, m))
    upcoming.sort(key=lambda x: x[0])
    renew_rows = "".join(
        f"<tr><td>{d.strftime('%d %b %Y')}</td><td>{m.get('name') or '—'}</td><td>{m.get('email') or '—'}</td></tr>"
        for d, m in upcoming)

    # Recent purchases, tests left out
    recent = sorted(((p, r[0]) for r in real for p in r[3] if not _is_test_purchase(p)),
                    key=lambda x: x[0].get("purchased_at") or "", reverse=True)[:10]
    prow = ""
    for p, m in recent:
        amt = float(p.get("amount_gbp") or 0)
        amount = f'<span class="revenue">£{amt:.2f}</span>' if amt > 0 else _status_badge("free")
        course = _course_label(p.get("course_id") or "")
        prow += f"""<tr><td>{(p.get('purchased_at') or '')[:10]}</td><td>{m.get('name') or '—'}</td>
            <td>{m.get('email') or '—'}</td><td>{course}</td><td>{amount}</td></tr>"""

    unconf = count("unconfirmed")
    body = f"""
    <div class="stats">
      <div class="stat"><div class="val">{count("subscriber")}</div>
        <div class="lbl">Active subscribers</div>
        <div class="sub">{f"{unconf} more not yet confirmed in Stripe" if unconf else "All confirmed by Stripe"}</div></div>
      <div class="stat"><div class="val">{count("buyer")}</div>
        <div class="lbl">Course buyers</div>
        <div class="sub">{_n(count("free"), "took a free course only", "took a free course only")} · {_n(count("ended"), "subscription")} ended</div></div>
      <div class="stat"><div class="val">£{revenue:,.0f}</div>
        <div class="lbl">Revenue recorded</div>
        <div class="sub">{_n(len(paid_purchases), "paid purchase")}</div></div>
      <div class="stat"><div class="val">{n_certs}</div>
        <div class="lbl">Certificates issued</div>
        <div class="sub">{_n(n_comps, "course")} completed</div></div>
    </div>
    <p class="note">Test accounts and test purchases are left out of every figure on this page ({_n(n_tests, "test account")};
    see Members → Tests). Revenue is what the app recorded at checkout;
    Stripe is the record for money received and refunds.</p>
    {"" if not unconf else f'<div class="card"><h2>Needs attention</h2><p>{_n(unconf, "member is", "members are")} marked as {"a subscriber" if unconf == 1 else "subscribers"} but not yet matched to a subscription in Stripe. Go to <a class="vlink" href="/admin/members?show=unconfirmed">Members</a> and run <strong>Sync subscriptions from Stripe</strong>. Anyone still listed afterwards has no subscription in Stripe: check whether they paid.</p></div>'}
    <div class="card">
      <h2>Renewals in the next 60 days</h2>
      <p class="note">Any discount or extra time promised to these members must be set up in Stripe before the date shown.</p>
      <table><tr><th>Renews</th><th>Name</th><th>Email</th></tr>
      {renew_rows or '<tr><td colspan="3" class="empty">No renewals in the next 60 days</td></tr>'}</table>
    </div>
    <div class="card">
      <h2>Recent purchases</h2>
      <table><tr><th>Date</th><th>Name</th><th>Email</th><th>Course</th><th>Amount</th></tr>
      {prow or '<tr><td colspan="5" class="empty">No purchases yet</td></tr>'}</table>
    </div>"""
    return _page("Dashboard", "dashboard", body)


@app.get("/admin/members", response_class=HTMLResponse)
async def admin_members(request: Request, credentials=Depends(_check_admin)):
    show = request.query_params.get("show", "real")
    rows = _classified_members()
    groups = {
        "real": ("All members", lambda k: k != "test"),
        "subscriber": ("Subscribers", lambda k: k == "subscriber"),
        "unconfirmed": ("Unconfirmed", lambda k: k == "unconfirmed"),
        "buyer": ("Course buyers", lambda k: k == "buyer"),
        "free": ("Free course", lambda k: k == "free"),
        "ended": ("Ended", lambda k: k == "ended"),
        "none": ("No purchase", lambda k: k == "none"),
        "test": ("Tests", lambda k: k == "test"),
    }
    if show not in groups:
        show = "real"
    tabs = "".join(
        f'<a class="{"on" if g == show else ""}" href="/admin/members?show={g}">'
        f'{label} ({sum(1 for r in rows if fn(r[1]))})</a>'
        for g, (label, fn) in groups.items())
    shown = [r for r in rows if groups[show][1](r[1])]
    trs = ""
    for m, key, paid, purchases in shown:
        courses = sorted({p.get("course_id") for p in purchases
                          if p.get("course_id") and p.get("course_id") != "SUBSCRIPTION"})
        access = ((m.get("subscription_expires_at") or "")[:10] or "—") if m.get("plan") == "subscription" else "—"
        trs += f"""<tr>
            <td>{m.get('name') or '—'}</td>
            <td>{m.get('email') or '—'}<br><a class="vlink" style="font-size:11px"
                href="/admin/members/{m.get('id')}/email">Fix email</a></td>
            <td>{_status_badge(key)}</td>
            <td>{access}</td>
            <td>{f"£{paid:.2f}" if paid else "—"}</td>
            <td>{", ".join(courses) or "—"}</td>
            <td>{(m.get('joined_at') or '')[:10]}</td>
        </tr>"""
    body = f"""
    <div class="card">
      <h2>Members</h2>
      <div class="filters">{tabs}</div>
      <p class="note">Hover over a status for what it means. "Paid" is what the app recorded at checkout,
      tests excluded. "Access until" includes a 7-day grace period after the renewal date.</p>
      <form method="post" action="/admin/sync-subscriptions" style="margin:0 0 16px">
        <button type="submit">Sync subscriptions from Stripe</button>
        <span style="font-size:12px;color:#5C6B5D;margin-left:8px">Reads every subscription in Stripe and
        updates each subscriber's access date. Changes nothing in Stripe.</span>
      </form>
      <table>
        <tr><th>Name</th><th>Email</th><th>Status</th><th>Access until</th><th>Paid</th><th>Courses</th><th>Joined</th></tr>
        {trs or '<tr><td colspan="7" class="empty">Nobody in this group</td></tr>'}
      </table>
    </div>"""
    return _page("Members", "members", body)


def _admin_fix_email_form(member: dict, purchases: list, notice: str = "", status_code: int = 200) -> HTMLResponse:
    orders = "".join(
        f"<tr><td>{_esc((p.get('purchased_at') or '')[:10])}</td><td>{_esc(_course_label(p.get('course_id') or ''))}</td>"
        f"<td>{'£%.2f' % float(p.get('amount_gbp') or 0)}</td></tr>"
        for p in sorted(purchases, key=lambda p: p.get("purchased_at") or "", reverse=True))
    n = len({p.get("course_id") for p in purchases if p.get("course_id")})
    body = f"""
    <div class="card">
      <h2>Fix email: {_esc(member.get('name') or '—')}</h2>
      {f'<p style="color:#b91c1c;margin-bottom:12px">{_esc(notice)}</p>' if notice else ''}
      <p>Current address: <strong>{_esc(member.get('email') or '—')}</strong></p>
      <table style="margin:12px 0"><tr><th>Bought</th><th>Course</th><th>Paid</th></tr>
      {orders or '<tr><td colspan="3" class="empty">No purchases</td></tr>'}</table>
      <form method="post" action="/admin/members/{_esc(str(member.get('id')))}/email">
        <p><label>Correct email address<br><input type="email" name="email" required style="width:100%;max-width:360px;padding:8px"></label></p>
        <p style="margin-top:8px"><label>Type it again<br><input type="email" name="email2" required style="width:100%;max-width:360px;padding:8px"></label></p>
        <p style="margin-top:10px"><label><input type="checkbox" name="resend" value="1" checked>
          Send the course emails again to the new address ({_n(n, "email")})</label></p>
        <p style="margin-top:12px"><button type="submit">Change the address</button></p>
      </form>
      <p class="note" style="margin-top:12px">Also changes the email on their Stripe customer record, so receipts and
      renewal notices go to the new address. If another member already has the new address, these purchases move to
      that member. Certificates already issued stay as they are. A course they have already completed is sent
      without a completion link, so it cannot earn a second certificate.</p>
      <p style="margin-top:12px"><a class="vlink" href="/admin/members">Back to members</a></p>
    </div>"""
    resp = _page("Fix email", "members", body)
    resp.status_code = status_code
    return resp


@app.get("/admin/members/{member_id}/email", response_class=HTMLResponse)
async def admin_fix_email_form(member_id: str, credentials=Depends(_check_admin)):
    member = _member(member_id)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    return _admin_fix_email_form(member, _member_purchases(member_id))


@app.post("/admin/members/{member_id}/email", response_class=HTMLResponse)
async def admin_fix_email(member_id: str, request: Request, credentials=Depends(_check_admin)):
    member = _member(member_id)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    form = await request.form()
    new_email, again = _clean_email(form.get("email")), _clean_email(form.get("email2"))
    purchases = _member_purchases(member_id)
    if not _valid_email(new_email):
        return _admin_fix_email_form(member, purchases, "That is not a valid email address.", 400)
    if new_email != again:
        return _admin_fix_email_form(member, purchases, "The two addresses do not match.", 400)
    old_email = member.get("email") or ""
    if new_email == old_email:
        return _admin_fix_email_form(member, purchases, "That is already their address.", 400)

    customer_id = member.get("stripe_customer_id") or ""
    try:
        _carry_refusal(old_email, new_email)
    except Exception as e:
        print(f"ACTION NEEDED: could not carry the email choice of member {member_id} to the new address: {e}")
    holder = move_orders(member, purchases, new_email, rename_ok=True, customer_id=customer_id)
    _update_stripe_email(customer_id, new_email)
    if member.get("plan") == "subscription":
        _resync_customer(customer_id)
    print(f"Admin changed member {member_id}'s email from {old_email} to {new_email}")

    sent, error = 0, ""
    if form.get("resend") and purchases:
        try:
            sent = await resend_order_emails(holder, purchases)
        except Exception as e:
            error = str(e)
            print(f"ACTION NEEDED: resending to {new_email} failed: {e}")
    moved = holder.get("id") != member.get("id")
    body = f"""
    <div class="card">
      <h2>Email changed</h2>
      <p>{_esc(old_email)} → <strong>{_esc(new_email)}</strong>.
      {"Their purchases were moved to the existing member with that address." if moved else ""}</p>
      <p>{f"Sent {_n(sent, 'email')} to the new address." if sent else ("No emails sent." if not error else "")}
      {f'<span style="color:#b91c1c">Sending failed: {_esc(error)}. Send the course by hand.</span>' if error else ""}</p>
      <p style="margin-top:12px"><a class="vlink" href="/admin/members">Back to members</a></p>
    </div>"""
    return _page("Email changed", "members", body)


@app.post("/admin/sync-subscriptions", response_class=HTMLResponse)
async def admin_sync_subscriptions(credentials=Depends(_check_admin)):
    """Backfill and re-check every subscriber's access date from Stripe. Read-only on Stripe."""
    synced, unmatched, errors = 0, 0, []
    try:
        for sub in stripe.Subscription.list(status="all", limit=100).auto_paging_iter():
            try:
                if sync_subscription(sub):
                    synced += 1
                elif _g(sub, "status") != "incomplete":
                    unmatched += 1
            except Exception as e:
                errors.append(f"{_g(sub, 'id')}: {e}")
    except stripe.error.StripeError as e:
        errors.append(f"Stripe: {e}")
    still = [r[0] for r in _classified_members() if r[1] == "unconfirmed"]
    still_html = "".join(f"<li>{m.get('name') or '—'} ({m.get('email') or '—'})</li>" for m in still)
    body = f"""
    <div class="card">
      <h2>Subscription sync</h2>
      <p>Updated {synced} member(s). {unmatched} subscription(s) matched no member (see the app log for their IDs).</p>
      {f"<p style='margin-top:12px'><strong>Marked as subscribers here but with no subscription in Stripe:</strong></p><ul style='margin:6px 0 0 18px'>{still_html}</ul><p class='note' style='margin-top:6px'>Check whether each of these paid. If they did not, they are not subscribers.</p>" if still else "<p>Every subscriber here matches a subscription in Stripe.</p>"}
      {"<p>Errors:<br>" + "<br>".join(errors[:20]) + "</p>" if errors else ""}
      <p><a href="/admin/members">Back to members</a></p>
    </div>"""
    return _page("Subscription sync", "members", body)


@app.get("/admin/contacts", response_class=HTMLResponse)
async def admin_contacts(request: Request, credentials=Depends(_check_admin)):
    # Postcode area → region mapping
    POSTCODE_REGIONS = {
        "AB": "Scotland", "DD": "Scotland", "DG": "Scotland", "EH": "Scotland",
        "FK": "Scotland", "G": "Scotland", "HS": "Scotland", "IV": "Scotland",
        "KA": "Scotland", "KW": "Scotland", "KY": "Scotland", "ML": "Scotland",
        "PA": "Scotland", "PH": "Scotland", "TD": "Scotland", "ZE": "Scotland",
        "BT": "Northern Ireland",
        "CF": "Wales", "LD": "Wales", "LL": "Wales", "NP": "Wales",
        "SA": "Wales", "SY": "Wales",
        "TR": "South West", "PL": "South West", "TQ": "South West", "EX": "South West",
        "TA": "South West", "BA": "South West", "BS": "South West", "GL": "South West",
        "DT": "South West", "SP": "South West",
        "BH": "South East", "PO": "South East", "SO": "South East", "RG": "South East",
        "GU": "South East", "SL": "South East", "RH": "South East", "TN": "South East",
        "CT": "South East", "ME": "South East", "DA": "South East", "BR": "South East",
        "CR": "South East", "SM": "South East", "KT": "South East", "TW": "South East",
        "BN": "South East", "SN": "South West",
        "OX": "South East", "HP": "South East", "MK": "South East", "LU": "East of England",
        "SG": "East of England", "AL": "East of England", "WD": "East of England",
        "EN": "East of England", "CM": "East of England", "SS": "East of England",
        "CO": "East of England", "IP": "East of England", "NR": "East of England",
        "PE": "East of England", "CB": "East of England",
        "E": "London", "EC": "London", "N": "London", "NW": "London",
        "SE": "London", "SW": "London", "W": "London", "WC": "London",
        "IG": "London", "RM": "London", "UB": "London", "HA": "London",
        "B": "West Midlands", "CV": "West Midlands", "WS": "West Midlands",
        "WV": "West Midlands", "DY": "West Midlands", "ST": "West Midlands",
        "TF": "West Midlands", "HR": "West Midlands", "WR": "West Midlands",
        "NN": "East Midlands", "MK": "East Midlands", "LE": "East Midlands",
        "DE": "East Midlands", "NG": "East Midlands", "LN": "East Midlands",
        "S": "Yorkshire", "DN": "Yorkshire", "HU": "Yorkshire", "YO": "Yorkshire",
        "HG": "Yorkshire", "BD": "Yorkshire", "LS": "Yorkshire", "WF": "Yorkshire",
        "HD": "Yorkshire", "HX": "Yorkshire",
        "M": "North West", "WN": "North West", "WA": "North West", "SK": "North West",
        "CW": "North West", "CH": "North West", "L": "North West", "PR": "North West",
        "BB": "North West", "BL": "North West", "OL": "North West", "FY": "North West",
        "LA": "North West", "CA": "North West",
        "NE": "North East", "SR": "North East", "DH": "North East", "TS": "North East",
        "DL": "North East",
        "HG": "Yorkshire",
    }

    def get_region(postcode):
        if not postcode:
            return "Unknown"
        area = ''.join(c for c in postcode.split()[0] if c.isalpha()).upper()
        # Try longest match first
        for length in [3, 2, 1]:
            key = area[:length]
            if key in POSTCODE_REGIONS:
                return POSTCODE_REGIONS[key]
        return "Unknown"

    # Get filter params from query string
    search = request.query_params.get("search", "").strip().lower()
    scheme_filter = request.query_params.get("scheme", "").strip().lower()
    region_filter = request.query_params.get("region", "").strip().lower()
    postcode_filter = request.query_params.get("postcode", "").strip().upper()

    res = supabase.table("outreach_contacts").select(
        "full_name, email, accreditation_scheme, assessor_type, source_postcode, suppressed, created_at"
    ).order("created_at", desc=False).execute()

    all_contacts = res.data or []

    # Count by region and scheme for summary (unfiltered totals)
    region_counts = {}
    scheme_counts = {}
    for c in all_contacts:
        r = get_region(c.get("source_postcode", ""))
        region_counts[r] = region_counts.get(r, 0) + 1
        s = c.get("accreditation_scheme", "Unknown") or "Unknown"
        s_short = s.replace("Energy Systems Ltd", "").replace("Limited", "").replace("Ltd", "").strip()
        scheme_counts[s_short] = scheme_counts.get(s_short, 0) + 1

    # Apply filters
    contacts = all_contacts
    if search:
        contacts = [c for c in contacts if
            search in (c.get("full_name") or "").lower() or
            search in (c.get("email") or "").lower()]
    if scheme_filter:
        contacts = [c for c in contacts if scheme_filter in (c.get("accreditation_scheme") or "").lower()]
    if region_filter:
        contacts = [c for c in contacts if get_region(c.get("source_postcode", "")).lower() == region_filter]
    if postcode_filter:
        contacts = [c for c in contacts if (c.get("source_postcode") or "").upper().startswith(postcode_filter)]

    total_all = len(all_contacts)
    total_filtered = len(contacts)

    # Build unique scheme options for dropdown
    all_schemes = sorted(set(
        (c.get("accreditation_scheme") or "").replace("Energy Systems Ltd","").replace("Limited","").replace("Ltd","").strip()
        for c in all_contacts if c.get("accreditation_scheme")
    ))
    scheme_options = '<option value="">All Schemes</option>' + "".join(
        f'<option value="{s.lower()}" {"selected" if s.lower() == scheme_filter else ""}>{s}</option>'
        for s in all_schemes
    )

    all_regions = sorted(set(get_region(c.get("source_postcode","")) for c in all_contacts))
    region_options = '<option value="">All Regions</option>' + "".join(
        f'<option value="{r.lower()}" {"selected" if r.lower() == region_filter else ""}>{r}</option>'
        for r in all_regions
    )

    # Region summary pills
    region_pills = "".join(
        f'<a href="/admin/contacts?region={r.lower()}" style="display:inline-block;background:#f1fbc8;color:#3f6212;padding:3px 10px;border-radius:12px;font-size:12px;font-weight:600;margin:3px;text-decoration:none">{r}: {n}</a>'
        for r, n in sorted(region_counts.items(), key=lambda x: -x[1])
    )
    scheme_pills = "".join(
        f'<a href="/admin/contacts?scheme={s.lower()}" style="display:inline-block;background:#f0fdf4;color:#15803d;padding:3px 10px;border-radius:12px;font-size:12px;font-weight:600;margin:3px;text-decoration:none">{s}: {n}</a>'
        for s, n in sorted(scheme_counts.items(), key=lambda x: -x[1])
    )

    # Contact rows
    rows = ""
    for c in contacts[:500]:
        suppressed = c.get("suppressed", False)
        region = get_region(c.get("source_postcode", ""))
        scheme = (c.get("accreditation_scheme") or "—").replace("Energy Systems Ltd", "").replace("Limited", "").replace("Ltd", "").strip()
        status_badge = '<span class="badge" style="background:#fee2e2;color:#dc2626">Suppressed</span>' if suppressed else '<span class="badge badge-ok">Active</span>'
        rows += f"""<tr>
            <td>{c.get('full_name') or '—'}</td>
            <td style="font-size:12px">{c.get('email','—')}</td>
            <td>{scheme}</td>
            <td>{c.get('source_postcode','—')}</td>
            <td>{region}</td>
            <td>{status_badge}</td>
        </tr>"""

    showing = f"Showing {min(total_filtered,500):,} of {total_filtered:,} filtered" if (search or scheme_filter or region_filter or postcode_filter) else f"Showing first 500 of {total_all:,}"

    body = f"""
    <div class="card">
      <h2>DEA Contact Database — {total_all:,} total contacts</h2>
      <div style="margin-bottom:16px">
        <div style="font-size:12px;font-weight:700;color:#5C6B5D;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:8px">By Region (click to filter)</div>
        {region_pills}
      </div>
      <div style="margin-bottom:20px">
        <div style="font-size:12px;font-weight:700;color:#5C6B5D;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:8px">By Scheme (click to filter)</div>
        {scheme_pills}
      </div>
    </div>
    <div class="card">
      <form method="GET" action="/admin/contacts" style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;margin-bottom:20px">
        <div>
          <label style="display:block;font-size:11px;font-weight:700;color:#5C6B5D;text-transform:uppercase;margin-bottom:4px">Search name / email</label>
          <input name="search" value="{search}" placeholder="e.g. John Smith" style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px;width:200px">
        </div>
        <div>
          <label style="display:block;font-size:11px;font-weight:700;color:#5C6B5D;text-transform:uppercase;margin-bottom:4px">Postcode prefix</label>
          <input name="postcode" value="{postcode_filter}" placeholder="e.g. TR, SW, EX" style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px;width:120px">
        </div>
        <div>
          <label style="display:block;font-size:11px;font-weight:700;color:#5C6B5D;text-transform:uppercase;margin-bottom:4px">Region</label>
          <select name="region" style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px">{region_options}</select>
        </div>
        <div>
          <label style="display:block;font-size:11px;font-weight:700;color:#5C6B5D;text-transform:uppercase;margin-bottom:4px">Scheme</label>
          <select name="scheme" style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px">{scheme_options}</select>
        </div>
        <button type="submit" style="padding:8px 20px;background:#0D1F0E;color:white;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer">Filter</button>
        <a href="/admin/contacts" style="padding:8px 16px;background:#efefe8;color:#5C6B5D;border-radius:6px;font-size:13px;text-decoration:none">Clear</a>
      </form>
      <h2>Contacts — {showing}</h2>
      <table>
        <tr><th>Name</th><th>Email</th><th>Scheme</th><th>Postcode Area</th><th>Region</th><th>Status</th></tr>
        {rows or '<tr><td colspan="6" class="empty">No contacts match your filters</td></tr>'}
      </table>
    </div>"""
    return _page("Contacts", "contacts", body)


# ── Admin → Outreach ──────────────────────────────────────────────────────────

def _outreach_page(notice: str = "") -> HTMLResponse:
    campaign = outreach.get_campaign(supabase)
    notice_html = f'<div class="card" style="border-left:4px solid #8db600">{notice}</div>' if notice else ""
    if not campaign:
        return _page("Outreach", "outreach", notice_html + """
    <div class="card"><h2>Outreach</h2>
      <p class="note">No campaign is set up yet. Run <code>webhook/migrations/2026-10-22_outreach_queue.sql</code>
      in Supabase → SQL Editor to create the first one (it starts paused).</p></div>""")
    s = outreach.summary(supabase, campaign)
    now = outreach.uk_now()
    paused = campaign["status"] != outreach.STATUS_ACTIVE
    limit = outreach.daily_limit()
    today = outreach.sent_today(supabase, campaign["id"], now)
    nxt = ("in the next few minutes" if outreach.in_send_window(now) and not paused
           else outreach.next_send_time(now).strftime("%a %d %b, %H:%M"))
    every = max(1, round(outreach.window_minutes() / limit)) if limit else 0
    status_badge = ('<span class="badge" style="background:#fef3c7;color:#b45309">Paused</span>' if paused
                    else '<span class="badge badge-ok">Sending</span>')
    toggle = (f'<form method="post" action="/admin/outreach/resume" style="display:inline"><button>Resume sending</button></form>'
              if paused else
              f'<form method="post" action="/admin/outreach/pause" style="display:inline"><button style="background:#b45309">Pause</button></form>')
    run_rows = "".join(
        f"<tr><td>{_esc(str(r.get('started_at') or '')[:16].replace('T', ' '))}</td><td>{_esc(r.get('trigger') or '')}</td>"
        f"<td>{r.get('sent') or 0}</td><td>{r.get('skipped') or 0}</td><td>{r.get('failed') or 0}</td>"
        f"<td>{r.get('bounced') or 0}</td><td>{r.get('complained') or 0}</td><td class=\"note\">{_esc(r.get('note') or '')}</td></tr>"
        for r in s["runs"]
    ) or '<tr><td colspan="8" class="empty">Nothing sent yet</td></tr>'
    subject, text, _html = outreach.render("there", f"{BASE_URL}/unsubscribe?email=…&token=…")
    body = f"""
    {notice_html}
    <div class="card">
      <h2>{_esc(campaign['name'])} {status_badge}</h2>
      <p class="note">One email per contact, never a second. Up to {limit} a day, sent one at a time between
      {outreach.SEND_FROM[0]:02d}:{outreach.SEND_FROM[1]:02d} and {outreach.SEND_UNTIL[0]:02d}:{outreach.SEND_UNTIL[1]:02d} UK time,
      Monday to Friday (about one every {every} minutes, so it never looks like a burst).
      Sent today: {today} of {limit}. Next send: {nxt}.
      Anyone who bounces, complains or unsubscribes goes on the do-not-email list before the next send.</p>
      <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
        {toggle}
        <form method="post" action="/admin/outreach/run" style="display:inline"
              onsubmit="return confirm('Send the rest of today\\'s allowance now, in one go, instead of spread through the day?')">
          <button style="background:#4d7c0f" {'disabled' if paused else ''}>Send the rest of today's batch now</button></form>
        <form method="post" action="/admin/outreach/test" style="display:inline-flex;gap:6px;align-items:center">
          <input name="email" type="email" required placeholder="your address"
                 style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px;width:220px">
          <button style="background:#5C6B5D">Send me a test copy</button></form>
      </div>
    </div>
    <div class="stats">
      <div class="stat"><div class="lbl">Waiting to send</div><div class="val">{s['queued']:,}</div></div>
      <div class="stat"><div class="lbl">Sent</div><div class="val">{s['sent']:,}</div></div>
      <div class="stat"><div class="lbl">Delivered</div><div class="val">{s['delivered']:,}</div></div>
      <div class="stat"><div class="lbl">Bounced</div><div class="val">{s['bounced']:,}</div></div>
      <div class="stat"><div class="lbl">Complaints</div><div class="val">{s['complained']:,}</div></div>
      <div class="stat"><div class="lbl">Unsubscribed</div><div class="val">{s['unsubscribed']:,}</div></div>
      <div class="stat"><div class="lbl">Skipped</div><div class="val">{s['skipped']:,}</div></div>
      <div class="stat"><div class="lbl">Failed</div><div class="val">{s['failed']:,}</div></div>
    </div>
    <div class="card">
      <h2>Runs</h2>
      <table><tr><th>Started</th><th>By</th><th>Sent</th><th>Skipped</th><th>Failed</th><th>Bounced</th><th>Complaints</th><th>Note</th></tr>{run_rows}</table>
    </div>
    <div class="card">
      <h2>The email</h2>
      <p class="note">Subject: <strong>{_esc(subject)}</strong>. Wording lives in <code>webhook/outreach.py</code> (render).</p>
      <pre style="white-space:pre-wrap;font-family: 'DM Sans', Arial, sans-serif;font-size:14px;line-height:1.5;background:#F5F5F0;padding:16px;border-radius:8px">{_esc(text)}</pre>
    </div>"""
    return _page("Outreach", "outreach", body)


@app.get("/admin/outreach", response_class=HTMLResponse)
async def admin_outreach(credentials=Depends(_check_admin)):
    return _outreach_page()


def _news_source_row(src: dict) -> str:
    st = src.get("state") or {}
    checked = _esc(str(st.get("last_checked") or "")[:16].replace("T", " ")) or "never"
    if st.get("last_error"):
        result = '<span class="badge badge-off">' + _esc(st["last_error"]) + "</span>"
    elif st.get("last_ok"):
        result = '<span class="badge badge-ok">OK</span>'
    else:
        result = "not checked yet"
    kind = "feed" if src["kind"] == "feed" else "watched page"
    url = _esc(src["url"])
    return (f"<tr><td>{_esc(src['name'])}</td><td>{kind}</td><td>{checked}</td><td>{result}</td>"
            f'<td style="font-size:12px"><a href="{url}" target="_blank" rel="noopener">{_esc(src["url"][:60])}</a></td></tr>')


def _brief_status_html(st: dict) -> str:
    """One line on Admin → News saying how the briefs are being written (setup lives here,
    not in each brief)."""
    def when(v):
        return _esc(str(v or "")[:16].replace("T", " "))
    if not st.get("key_set"):
        msg = ("Briefs: the opening paragraphs of each article. For summaries written by Claude, add "
               "ANTHROPIC_API_KEY in Railway → laudable-eagerness → Variables and deploy.")
        colour = "#8A9E8B"
    elif st.get("last_error"):
        msg = (f"Briefs: Claude's last attempt failed at {when(st.get('last_checked'))} UTC "
               f"({_esc(st['last_error'])}). Opening paragraphs are used meanwhile, and Claude is tried "
               "again on the next brief opened after half an hour.")
        colour = "#dc2626"
    elif st.get("last_ok"):
        msg = f"Briefs: written by Claude (last at {when(st.get('last_ok'))} UTC)."
        colour = "#4d7c0f"
    else:
        msg = "Briefs: written by Claude once an item is opened (key set, not used yet)."
        colour = "#4d7c0f"
    return f'<p class="note" style="margin:-4px 0 12px;border-left:3px solid {colour};padding-left:8px">{msg}</p>'


@app.get("/admin/news", response_class=HTMLResponse)
async def admin_news(tag: str = "", hidden: int = 0, notice: str = "", credentials=Depends(_check_admin)):
    tag = tag if tag in {name for name, _ in news.TOPICS} else ""
    try:
        items = news.latest(supabase, limit=100, include_dismissed=bool(hidden), tag=tag or None)
        status = news.sources_status(supabase)
        error = ""
    except Exception as e:
        items, status, error = [], [], str(e)
    briefs_html = _brief_status_html(news.brief_status(supabase))
    chips = " ".join(
        f'<a href="/admin/news?tag={quote(name)}" class="news-tag" style="text-decoration:none'
        f'{";background:#0D1F0E;color:#D4FF00" if name == tag else ""}">{_esc(name)}</a>'
        for name, _ in news.TOPICS)
    cards = "".join(_news_card(i, with_summary=True) for i in items) or \
        '<div class="empty">Nothing here yet.</div>'
    rows = "".join(_news_source_row(src) for src in status)
    notice_html = f'<div class="card" style="border-left:3px solid #15803d">{_esc(notice)}</div>' if notice else ""
    error_html = (f'<div class="card" style="border-left:3px solid #dc2626">The news tables are not readable: {_esc(error)}. '
                  'Run webhook/migrations/2026-10-23_news.sql in Supabase.</div>') if error else ""
    body = f"""
    {notice_html}{error_html}
    <div class="card">
      <h2>News &amp; insights</h2>
      <p class="note" style="margin-bottom:12px">New items from the feeds and watched pages below, checked every few hours.
        Government feeds keep only items on assessment, retrofit, EPC, building regulations and related topics.
        Watched pages produce one "Page updated" item when their content changes.</p>
      <p class="note" style="margin-bottom:12px">Show to members puts an item on My CPD (five at most, newest first). Nothing goes
        there unless it is switched on here{" (new items that pass the rule are switched on as they arrive: NEWS_MEMBERS_AUTO is on)" if news.members_auto() else ""}. Only the GOV.UK feeds can reach members; items naming a scheme, accreditation or
        lodging software, watched-page notices and anything dated ahead are kept from members even if switched on.</p>
      {briefs_html}
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px">
        <a href="/admin/news" class="news-tag" style="text-decoration:none{';background:#0D1F0E;color:#D4FF00' if not tag else ''}">All</a> {chips}
      </div>
      <div style="display:flex;gap:10px;margin-bottom:16px">
        <form method="post" action="/admin/news/check" style="display:inline"><button>Check now</button></form>
        <a href="/admin/news?hidden={0 if hidden else 1}{'&tag=' + quote(tag) if tag else ''}" style="font-size:12px;align-self:center">
          {'Hide hidden items' if hidden else 'Show hidden items'}</a>
      </div>
      <div style="max-width:760px">{cards}</div>
    </div>
    <div class="card">
      <h2>Sources</h2>
      <table><tr><th>Source</th><th>Type</th><th>Last checked (UTC)</th><th>Result</th><th>Address</th></tr>{rows}</table>
      <p class="note" style="margin-top:10px">To add or remove a source, edit SOURCES in webhook/news.py.</p>
    </div>"""
    return _page("News", "news", body)


@app.post("/admin/news/check", response_class=HTMLResponse)
async def admin_news_check(credentials=Depends(_check_admin)):
    added = await news.check_all(supabase)
    total = sum(added.values())
    msg = f"Checked every source: {total} new item{'' if total == 1 else 's'}."
    return RedirectResponse("/admin/news?notice=" + quote(msg), status_code=303)


_BRIEF_NOTE = {
    "ai": "Summary written by Claude from the source text. Check the source before relying on a detail.",
    "extract": "The opening paragraphs of the source.",
    "feed": "From the feed's own summary; the page itself could not be read.",
}


def _brief_html(item: dict) -> str:
    brief = (item.get("brief") or "").strip()
    if not brief:
        return '<div class="news-meta">No summary available for this one. Use the source link.</div>'
    bullets, why = [], ""
    for line in brief.splitlines():
        line = line.strip()
        if line.lower().startswith("why it matters"):
            why = line.split(":", 1)[-1].strip()
        elif line.startswith(("- ", "• ", "* ")):
            bullets.append(line[2:].strip())
        elif line:
            bullets.append(line)
    out = "<ul>" + "".join(f"<li>{_esc(b)}</li>" for b in bullets[:6]) + "</ul>"
    if why:
        out += f'<div class="why">Why it matters: {_esc(why)}</div>'
    note = _BRIEF_NOTE.get(item.get("brief_kind") or "")
    if note:
        out += f'<div class="how">{_esc(note)}</div>'
    return out


@app.get("/admin/news/{item_id}/brief")
async def admin_news_brief(item_id: str, credentials=Depends(_check_admin)):
    item = await news.get_brief(supabase, item_id)
    if not item:
        raise HTTPException(status_code=404)
    try:
        news.mark(supabase, item_id, "read")
    except Exception:
        pass
    return {"html": _brief_html(item)}


@app.post("/admin/news/{item_id}/members")
async def admin_news_members(item_id: str, credentials=Depends(_check_admin)):
    return _news_share_change(item_id, True)


@app.post("/admin/news/{item_id}/withdraw")
async def admin_news_withdraw(item_id: str, credentials=Depends(_check_admin)):
    return _news_share_change(item_id, False)


def _news_share_change(item_id: str, on: bool):
    try:
        reason = news.set_member_visible(supabase, item_id, on)
    except Exception as e:
        print(f"News for members: {e}")
        return JSONResponse({"error": "The switch is not ready yet: run webhook/migrations/2026-11-24_news_for_members.sql "
                                      "in Supabase first."}, status_code=409)
    if reason == "not found":
        raise HTTPException(status_code=404)
    if reason:
        return JSONResponse({"error": f"This item cannot be shown to members: {reason}."}, status_code=409)
    rows = supabase.table("news_items").select("*").eq("id", item_id).limit(1).execute().data or []
    return {"ok": True, "html": _news_share(rows[0] if rows else {"id": item_id, "member_visible": on})}


@app.post("/admin/news/{item_id}/{action}")
async def admin_news_mark(item_id: str, action: str, credentials=Depends(_check_admin)):
    if action not in ("read", "dismiss"):
        raise HTTPException(status_code=404)
    news.mark(supabase, item_id, action)
    return {"ok": True}


@app.post("/admin/outreach/pause", response_class=HTMLResponse)
async def admin_outreach_pause(credentials=Depends(_check_admin)):
    campaign = outreach.get_campaign(supabase)
    if campaign:
        outreach.set_paused(supabase, campaign["id"], True)
    return _outreach_page("Paused. Nothing will be sent until you resume.")


@app.post("/admin/outreach/resume", response_class=HTMLResponse)
async def admin_outreach_resume(credentials=Depends(_check_admin)):
    campaign = outreach.get_campaign(supabase)
    if campaign:
        outreach.set_paused(supabase, campaign["id"], False)
    return _outreach_page("Sending resumed. The next batch goes at the next scheduled time, or press Send now.")


@app.post("/admin/outreach/run", response_class=HTMLResponse)
async def admin_outreach_run(credentials=Depends(_check_admin)):
    r = await outreach.run_batch(supabase, trigger="admin")
    return _outreach_page(f"Batch finished: {r['sent']} sent, {r['skipped']} skipped, {r['failed']} failed"
                          + (f" ({_esc(r['note'])})" if r.get("note") else "") + ".")


@app.post("/admin/outreach/test", response_class=HTMLResponse)
async def admin_outreach_test(request: Request, credentials=Depends(_check_admin)):
    form = await request.form()
    email = str(form.get("email", "")).strip()
    if not outreach._EMAIL_RE.match(email):
        return _outreach_page("That address does not look right.")
    try:
        await outreach.send_to(email, "Matt", "test")
    except Exception as e:
        return _outreach_page(f"Could not send: {_esc(str(e)[:200])}")
    return _outreach_page(f"Test copy sent to {_esc(email)}. Its unsubscribe link is live: if you press it, "
                          "that address goes on the do-not-email list (remove it in Supabase if you need to).")


# ── Admin → Follow-up (free-course takers) ─────────────────────────────────────

def _followup_page(notice: str = "") -> HTMLResponse:
    now = datetime.now(followup.UK)
    m = followup.mode()
    notice_html = f'<div class="card" style="border-left:4px solid #8db600">{notice}</div>' if notice else ""
    badge = {"off": '<span class="badge badge-off">Off</span>',
             "dry_run": '<span class="badge badge-warn">Dry run: sends nothing</span>',
             "on": '<span class="badge badge-ok">Sending</span>'}[m]
    try:
        p = followup.plan(supabase, now, COURSES)
        s = followup.summary(supabase)
        problem = ""
    except Exception as e:  # most likely the migration has not been run yet
        p, s = {"takers": 0, "due": [], "skipped": {}}, {"steps": {}, "people": 0, "buyers_after": 0, "revenue_after": 0}
        problem = (f'<p class="note" style="color:#b45309">Could not read the follow-up figures ({_esc(type(e).__name__)}). '
                   f'Has <code>webhook/migrations/2026-11-06_free_course_followup.sql</code> been run?</p>')
    price_note = (f"£{p['annual']}, read from the Stripe price checkout charges" if p.get("annual") else
                  "not known (STRIPE_PRICE_SUBSCRIPTION unreadable, or not £79 or £99), so no email that names it goes")
    rise_note = ("allowed (FREE_FOLLOWUP_PRICE_RISE=on)" if followup.price_rise_notice_on() else
                 "held until FREE_FOLLOWUP_PRICE_RISE=on, which Matt sets once the £99 line is live on the site")
    due_by: dict = {}
    for d in p["due"]:
        due_by[d["step"]] = due_by.get(d["step"], 0) + 1
    due_rows = "".join(f"<tr><td>{_esc(k)}</td><td>{v}</td></tr>" for k, v in sorted(due_by.items())) \
        or '<tr><td colspan="2" class="empty">Nobody is due an email right now</td></tr>'
    skip_rows = "".join(f"<tr><td>{_esc(k)}</td><td>{v}</td></tr>" for k, v in sorted(p["skipped"].items())) \
        or '<tr><td colspan="2" class="empty">None</td></tr>'
    step_rows = "".join(
        f"<tr><td>{_esc(k)}</td><td>{v['sent']}</td><td>{v['delivered']}</td><td>{v['bounced']}</td>"
        f"<td>{v['complained']}</td><td>{v['failed']}</td></tr>" for k, v in sorted(s["steps"].items())) \
        or '<tr><td colspan="6" class="empty">Nothing sent yet</td></tr>'
    previews = "".join(
        f"<h3 style='margin:18px 0 6px'>{_esc(step)}: {_esc(subject)}</h3>"
        f"<pre style=\"white-space:pre-wrap;font-family: 'DM Sans', Arial, sans-serif;font-size:14px;line-height:1.5;"
        f"background:#F5F5F0;padding:16px;border-radius:8px\">{_esc(text)}</pre>"
        for step, subject, text in followup.previews(now))
    body = f"""
    {notice_html}
    <div class="card">
      <h2>Free-course follow-up {badge}</h2>
      <p class="note">For people who took a free course and have paid nothing: a nudge to finish it
      ({followup.NUDGE_AFTER_DAYS} days on, only if unfinished), what's next ({followup.NEXT_AFTER_COMPLETION_DAYS} days
      after finishing), the 1 January price rise (1 to 31 December), then at most one a month. Each step once per person;
      at least {followup.min_gap_days()} days between emails; at most {followup.max_emails()} per person; up to
      {followup.daily_limit()} a day, weekdays {followup.SEND_FROM[0]:02d}:00 to {followup.SEND_UNTIL[0]:02d}:00 UK.
      Stops for anyone who buys, unsubscribes, bounces, complains, is on the do-not-email list or said no to marketing.
      Sales emails go to {"members who said yes only" if followup.consent_mode() == "yes_only" else "everyone who has not said no"}.
      Annual price in the emails: {price_note}.
      Price-rise email: {rise_note}.
      The switch is <code>FREE_FOLLOWUP</code> on the hosting service (off, dry_run, on).</p>
      {problem}
      <form method="post" action="/admin/followup/test" style="display:inline-flex;gap:6px;align-items:center">
        <input name="email" type="email" required placeholder="your address"
               style="padding:8px 12px;border:1px solid #e3e5dc;border-radius:6px;font-size:13px;width:220px">
        <button style="background:#5C6B5D">Send me a test copy of each email</button></form>
    </div>
    <div class="stats">
      <div class="stat"><div class="lbl">Free-course takers</div><div class="val">{p['takers']:,}</div></div>
      <div class="stat"><div class="lbl">Due now</div><div class="val">{len(p['due']):,}</div></div>
      <div class="stat"><div class="lbl">People emailed</div><div class="val">{s['people']:,}</div></div>
      <div class="stat"><div class="lbl">Paid afterwards</div><div class="val">{s['buyers_after']:,}</div></div>
      <div class="stat"><div class="lbl">Paid afterwards (£)</div><div class="val">{s['revenue_after']:,.2f}</div></div>
    </div>
    <div class="card"><h2>Due now (dry run: what the next pass would send)</h2>
      <table><tr><th>Email</th><th>People</th></tr>{due_rows}</table>
      <h3 style="margin-top:16px">Not due, and why</h3>
      <table><tr><th>Reason</th><th>People</th></tr>{skip_rows}</table></div>
    <div class="card"><h2>Sent</h2>
      <table><tr><th>Email</th><th>Sent</th><th>Delivered</th><th>Bounced</th><th>Complaints</th><th>Failed</th></tr>{step_rows}</table></div>
    <div class="card"><h2>The emails</h2>
      <p class="note">Wording lives in <code>webhook/followup.py</code>. A changed word needs Matt's approval again.</p>
      {previews}</div>"""
    return _page("Follow-up", "followup", body)


@app.get("/admin/followup", response_class=HTMLResponse)
async def admin_followup(credentials=Depends(_check_admin)):
    return _followup_page()


@app.post("/admin/followup/test", response_class=HTMLResponse)
async def admin_followup_test(request: Request, credentials=Depends(_check_admin)):
    """Sends each email once to the address given, marked as a test, so Matt can see them
    as they arrive. Records nothing in the send log."""
    form = await request.form()
    email = str(form.get("email", "")).strip()
    if not outreach._EMAIL_RE.match(email):
        return _followup_page("That address does not look right.")
    unsub = outreach.unsubscribe_url(email)
    steps = followup.versions("Matt", unsub)
    try:
        for _label, subject, text, html in steps:
            await followup.send_one(email, f"Test: {subject}", text, html, unsub)
    except Exception as e:
        return _followup_page(f"Could not send: {_esc(str(e)[:200])}")
    return _followup_page(f"{len(steps)} test emails sent to {_esc(email)}. Their unsubscribe links are live.")


@app.get("/admin/courses", response_class=HTMLResponse)
async def admin_courses(credentials=Depends(_check_admin)):
    from datetime import date, timedelta
    refresh_catalogue(force=True)
    today = date.today()
    new_threshold = today - timedelta(days=14)

    new_courses = []
    cards = ""
    for cid, course in COURSES.items():
        if cid == "SUBSCRIPTION":
            continue
        pdf_link = _pdf_url(cid)
        pub_str = str(course.get("published", ""))
        try:
            pub_date = date.fromisoformat(pub_str)
            is_new = pub_date >= new_threshold
        except ValueError:
            is_new = False

        new_badge = '<span class="badge" style="background:#7c3aed;color:white">NEW</span> ' if is_new else ""
        if cid in UNDER_REVIEW:
            new_badge += '<span class="badge" style="background:#b45309;color:white">WITHDRAWN FOR REVISION</span> '
        if is_new:
            new_courses.append(course)

        hours = course['cpd_hours']
        series = _series_label(cid)
        files = (f'<a href="{pdf_link}" target="_blank" class="badge badge-ok" style="text-decoration:none">View deck ↗</a> '
                 f'<a href="{_notes_url(cid)}" target="_blank" class="badge badge-ok" style="text-decoration:none">Notes ↗</a>'
                 if _is_deck(cid) else
                 f'<a href="{pdf_link}" target="_blank" class="badge badge-ok" style="text-decoration:none">View PDF ↗</a>')
        cards += f"""
        <div class="course-card{' course-new' if is_new else ''}">
          <div class="cid">{new_badge}{course['course_id']}</div>
          <div class="ctitle">{course['title']}</div>
          <div class="cmeta">{hours:g} CPD Hour{'s' if hours != 1 else ''}{f' &nbsp;•&nbsp; {series}' if series else ''} &nbsp;•&nbsp;
            {files}
          </div>
        </div>"""

    # New course alert banner
    alert = ""
    if new_courses:
        names = ", ".join(str(c['course_id']) for c in new_courses)
        alert = f"""
        <div style="background:#f5f3ff;border:2px solid #7c3aed;border-radius:8px;padding:16px 20px;margin-bottom:20px;display:flex;align-items:center;gap:12px">
          <span style="font-size:24px">🆕</span>
          <div>
            <strong style="color:#5b21b6">{len(new_courses)} new course{'s' if len(new_courses)!=1 else ''} published in the last 14 days</strong><br>
            <span style="font-size:13px;color:#6b7280">{names}</span>
          </div>
        </div>"""

    body = f"""
    {alert}
    <div class="card">
      <h2>Course Library ({len([k for k in COURSES if is_available(k)])} available, {len([k for k in COURSES if k in UNDER_REVIEW])} withdrawn for revision)</h2>
      <div class="course-grid">{cards}</div>
    </div>"""
    return _page("Courses", "courses", body)


@app.get("/admin/certificates", response_class=HTMLResponse)
async def admin_certificates(credentials=Depends(_check_admin)):
    res = supabase.table("certificates").select(
        "*, members(name, email)"
    ).order("issued_at", desc=True).limit(100).execute()

    test_ids = {r[0].get("id") for r in _classified_members() if r[1] == "test"}
    n_test = sum(1 for c in (res.data or []) if c.get("member_id") in test_ids)
    rows = ""
    for cert in (res.data or []):
        m = cert.get("members") or {}
        issued = (cert.get("issued_at") or "")[:10]
        if cert.get("member_id") in test_ids:
            m = dict(m, name=f"{m.get('name') or '—'} {_status_badge('test')}")
        verify_link = f'<a class="vlink" href="/verify/{cert["cert_number"]}" target="_blank">{cert["cert_number"]}</a>'
        rows += f"""<tr>
            <td>{verify_link}</td>
            <td>{m.get('name','—')}</td>
            <td>{cert.get('course_id','—')}</td>
            <td>{cert.get('cpd_hours',0):g}h</td>
            <td>{issued}</td>
        </tr>"""

    body = f"""
    <div class="card">
      <h2>Certificates issued ({len(res.data or []) - n_test} to members{f", {n_test} test" if n_test else ""})</h2>
      <table>
        <tr><th>Certificate #</th><th>Member</th><th>Course</th><th>CPD</th><th>Issued</th></tr>
        {rows or '<tr><td colspan="5" class="empty">No certificates issued yet</td></tr>'}
      </table>
    </div>"""
    return _page("Certificates", "certificates", body)


@app.get("/admin/system", response_class=HTMLResponse)
async def admin_system(credentials=Depends(_check_admin)):
    def var_status(key: str, required: bool = True) -> str:
        val = os.environ.get(key, "")
        if val and not val.startswith("placeholder"):
            return '<span class="badge badge-ok">Set</span>'
        return '<span class="badge badge-off">Not set</span>' if required else '<span class="badge badge-warn">Not set</span>'

    check_vars = [
        ("STRIPE_SECRET_KEY", "Stripe secret key", True, ""),
        ("STRIPE_WEBHOOK_SECRET", "Stripe webhook signing secret", True, ""),
        ("STRIPE_PRICE_SINGLE", "Stripe price, single course", True, ""),
        ("STRIPE_PRICE_SUBSCRIPTION", "Stripe price, annual subscription", True,
         "The price checkout charges for the year. The follow-up emails and My CPD read the amount from it."),
        ("STRIPE_PRICE_SUBSCRIPTION_FOUNDER", "Stripe price, annual at £79 (founder rate)", False,
         "Set on 1 January 2027 to the old £79 price id when STRIPE_PRICE_SUBSCRIPTION moves to £99, so a checkout on an old £79 link is still recognised. Renewals do not need it."),
        ("STRIPE_LINK_SUBSCRIPTION", "Annual Payment Link offered on My CPD", False,
         f"Optional. Defaults to {DEFAULT_SUBSCRIPTION_LINK}. Set to the £99 link on 1 January 2027."),
        ("STRIPE_PRICE_SERIES", "Stripe price, Field Work series (£39.99, three courses)", True,
         "The series is on sale: without it a series purchase is not recognised and nothing is sent."),
        ("RESEND_API_KEY", "Resend (sends course and certificate emails)", True, ""),
        ("SUPABASE_URL", "Supabase project", True, ""),
        ("SUPABASE_SERVICE_ROLE_KEY", "Supabase service key", True, ""),
        ("ADMIN_PASSWORD", "This admin area", True, ""),
        ("DASHBOARD_SECRET", "Member login sessions", True,
         "If not set, every member is signed out whenever the app restarts or redeploys."),
        ("UNSUBSCRIBE_SECRET", "Unsubscribe links", True,
         "If not set, unsubscribe links in emails cannot be verified."),
        ("APP_URL", "This app's public address", False, "Defaults to app.meridiancpd.co.uk."),
        ("CHECKOUT_SESSIONS", "Buy links that name the course on Stripe's page", False,
         "Optional. off (default) or on. On: /buy/<course or series id> opens a Stripe checkout on the existing "
         "£19.99 or £39.99 price with the course or series named above the Pay button. Off, or if Stripe refuses, "
         "/buy sends the buyer to the Payment Link. The site uses /buy only once viaApp is true in landing-page/checkout.js."),
        ("ADMIN_TEST_EMAILS", "Addresses treated as test accounts", False,
         "Optional, comma-separated. Our own domain and example.com are always treated as tests."),
        ("OUTREACH_DAILY_LIMIT", "Outreach emails a day", False,
         f"Optional. Default {outreach.DEFAULT_LIMIT}, ceiling {outreach.HARD_CEILING}. See Admin → Outreach."),
        ("OUTREACH_SCHEDULER", "Outreach scheduler", False,
         "Optional. Set to off to stop the daily batch without a deploy (pausing in Admin → Outreach does the same)."),
        ("ANTHROPIC_API_KEY", "News briefs", False,
         "Optional. Lets Claude write the short brief shown when a news item is opened. Without it, briefs use the article's opening paragraphs."),
        ("META_PIXEL_ID", "Meta Pixel (dataset id)", False,
         "Optional. With it, the My CPD pages show the cookie banner and, after Accept, load the pixel. Without it nothing from Meta loads."),
        ("META_CAPI_TOKEN", "Meta Conversions API access token", False,
         "Optional. With META_PIXEL_ID, sends page views, course views, free-course orders (Lead) and purchases from this server, only for visitors who accepted the cookie banner."),
        ("META_TEST_EVENT_CODE", "Meta test events code", False,
         "Optional, for checking in Events Manager → Test events. Remove it afterwards."),
        ("NEWS_SCHEDULER", "News checks", False,
         "Optional. Set to off to stop the news checks behind the admin sidebar. See Admin → News."),
        ("NEWS_MEMBERS_AUTO", "News on My CPD without a click", False,
         "Optional. off (default) or on. On: a new GOV.UK item that passes the member rule is shown on My CPD as it arrives. Withdraw in Admin, News still takes one down."),
        ("FREE_FOLLOWUP", "Free-course follow-up emails", False,
         "Optional. off (default), dry_run (works out who would get what, sends nothing) or on. "
         "Turn on only once Matt has approved every email's text. See Admin → Follow-up."),
        ("FREE_FOLLOWUP_PRICE_RISE", "Follow-up: the price-rise email", False,
         "Optional. off (default) or on. Set on only once the £99 line is live on meridiancpd.co.uk; the email then goes once, 1 to 31 December, while checkout still charges £79, and the £79 what's-next email carries the January heads-up."),
        ("FREE_FOLLOWUP_CONSENT", "Follow-up: who gets the sales emails", False,
         "Optional. yes_only (default): only members who said yes to hearing from us. not_no: also those who never answered."),
        ("FREE_FOLLOWUP_DAILY_LIMIT", "Follow-up emails a day", False,
         f"Optional. Default {followup.DEFAULT_LIMIT}, ceiling {followup.HARD_CEILING}."),
        ("FREE_FOLLOWUP_MIN_GAP_DAYS", "Follow-up: days between emails to one person", False,
         f"Optional. Default {followup.DEFAULT_GAP_DAYS}."),
        ("FREE_FOLLOWUP_MAX_EMAILS", "Follow-up: most emails to one person, ever", False,
         f"Optional. Default {followup.DEFAULT_MAX_EMAILS}."),
    ]
    vars_rows = "".join(
        f"<tr><td>{label}</td><td><code>{key}</code></td><td>{var_status(key, req)}</td>"
        f"<td style='font-size:12px;color:#5C6B5D'>{note}</td></tr>"
        for key, label, req, note in check_vars)

    # Course files: check each course on sale can actually be downloaded. A deck course
    # has two files (the deck and the notes) and both must be there.
    live = [k for k in COURSES if k != "SUBSCRIPTION" and is_available(k)]
    def _files(cid) -> list[tuple[str, str]]:
        return [("Deck", _deck_url(cid)), ("Notes", _notes_url(cid))] if _is_deck(cid) else [("PDF", _pdf_url(cid))]
    async def _check(cid):
        out = []
        for label, url in _files(cid):
            try:
                async with httpx.AsyncClient(timeout=6) as client:
                    # A GET that reads only the status: signed addresses are made for GET.
                    async with client.stream("GET", url) as r:
                        out.append((label, r.status_code))
            except Exception:
                out.append((label, None))
        return cid, out
    import asyncio
    results = dict(await asyncio.gather(*[_check(c) for c in live]))
    missing = [c for c in live if any(code != 200 for _, code in results.get(c, []))]
    def _file_status(label, code) -> str:
        if code == 200:
            return '<span class="badge badge-ok">Downloadable</span>' if label == "PDF" else f'<span class="badge badge-ok">{label}</span>'
        return f'<span class="badge badge-off">{"" if label == "PDF" else label + ": "}Problem ({code or "no response"})</span>'
    pdf_rows = "".join(
        f"<tr><td>{c}</td><td>{COURSES[c]['title']}</td><td>"
        + " ".join(_file_status(label, code) for label, code in results.get(c, []))
        + "</td></tr>" for c in live)

    try:
        suppressed = supabase.table("outreach_suppressed").select("email", count="exact").execute().count or 0
    except Exception:
        suppressed = "unknown"

    body = f"""
    <div class="card section">
      <h2>Settings</h2>
      <table><tr><th>What it's for</th><th>Setting</th><th>Status</th><th></th></tr>{vars_rows}</table>
    </div>
    <div class="card section">
      <h2>Course PDFs on sale ({len(live) - len(missing)} of {len(live)} downloadable)</h2>
      <table><tr><th>Course</th><th>Title</th><th>Files</th></tr>{pdf_rows}</table>
    </div>
    <div class="card section">
      <h2>Outreach</h2>
      <table>
        <tr><td>Marketing emails</td><td><span class="badge badge-warn">Paused</span></td></tr>
        <tr><td>Addresses on the permanent do-not-email list</td><td>{suppressed}</td></tr>
      </table>
      <p class="note" style="margin-top:10px">Outreach stays paused until it has a lawful contact list,
      per-contact and daily limits, and working unsubscribe links.</p>
    </div>
    <div class="card section">
      <h2>App</h2>
      <table>
        <tr><td>Health check</td><td><a class="vlink" href="/health">/health</a></td></tr>
        <tr><td>Stripe webhook address</td><td><code>{BASE_URL}/stripe-webhook</code></td></tr>
        <tr><td>Stripe events it needs</td><td style="font-size:12px">checkout.session.completed,
          customer.subscription.created, customer.subscription.updated, customer.subscription.deleted,
          invoice.paid, invoice.payment_failed</td></tr>
      </table>
    </div>"""
    return _page("System", "system", body)


# ── Refer a colleague ──────────────────────────────────────────────────────────
# The scheme lives in referrals.py and is off until REFERRAL_COUPON_ID is set. These are
# its two pages: the subscriber's own (code, link, message to send, who has subscribed,
# credit waiting) and the short page the share link opens.
import referrals  # noqa: E402  (kept down here so this block stands on its own)


def _pounds(pence: int) -> str:
    return f"£{pence / 100:g}" if pence % 100 == 0 else f"£{pence / 100:.2f}"


@app.get("/my-cpd/refer", response_class=HTMLResponse)
async def member_refer(request: Request):
    email = _signed_in_email(request)
    if not email:
        return RedirectResponse("/my-cpd", status_code=302)
    st = _member_state(email)
    if not st:
        return RedirectResponse("/my-cpd", status_code=302)
    member = st["member"]
    terms = f'<p style="margin-top:22px"><a href="{SITE_URL}/referral-terms.html" style="text-decoration:underline">Referral terms</a></p>'
    head = member_ui.topbar(st["name"], "Refer a colleague") + '<main class="wrap" style="max-width:760px"><h1 style="margin-bottom:12px">Refer a colleague</h1>'
    if not referrals.enabled():
        return HTMLResponse(member_ui.page("Refer a colleague", head + '<p class="muted">This is not open yet.</p></main>', provider_line=False))
    if not st["is_sub"]:
        body = head + ('<p class="muted">Referral codes come with the annual subscription.</p>'
                       f'{terms}</main>')
        return HTMLResponse(member_ui.page("Refer a colleague", body, provider_line=False))
    code = referrals.ensure_code(supabase, member)
    if not code:
        body = head + ('<p class="muted">Your code is not ready yet. Please try again later.</p></main>')
        return HTMLResponse(member_ui.page("Refer a colleague", body, provider_line=False))
    link = f"{APP_URL}/r/{code}"
    message = f"I do my CPD with Meridian CPD. My code {code} takes £10 off your first year: {link}"
    held = referrals.credit_held_pence(member.get("stripe_customer_id") or "")
    credit = (f'<p style="margin:18px 0 6px"><strong>Credit for your next renewal: {_pounds(held)}</strong></p>'
              if held is not None else "")
    people = referrals.referred_by(supabase, member["id"])
    credited = sum(1 for p in people if p["status"] == referrals.CREDITED)
    credit += f'<p class="muted" style="margin:0">Colleagues credited: {credited} of {referrals.MAX_CREDITS}</p>'
    items = "".join(
        f'<li>{_esc(p["first_name"])}: '
        f'{_pounds(p["credit_pence"]) + " credit" if p["status"] == referrals.CREDITED else "no credit, you had already been credited for five colleagues"}</li>'
        for p in people) or '<li class="muted">None yet.</li>'
    field = ('style="width:100%;padding:10px 12px;border-radius:8px;border:1px solid rgba(255,255,255,.18);'
             'background:rgba(255,255,255,.06);color:inherit;font:inherit"')
    body = head + f"""
  <p>Share your code. Your colleague gets £10 off their first year. You get £10 off your next renewal for each colleague who subscribes, for up to five colleagues (£50).</p>
  <p style="margin:18px 0 6px"><strong>Your code</strong></p><input readonly value="{_esc(code)}" {field} onclick="this.select()">
  <p style="margin:18px 0 6px"><strong>Your link</strong></p><input readonly value="{_esc(link)}" {field} onclick="this.select()">
  <p style="margin:18px 0 6px"><strong>Message to send</strong></p><textarea readonly rows="3" {field} onclick="this.select()">{_esc(message)}</textarea>
  {credit}
  <p style="margin:18px 0 6px"><strong>Colleagues who have subscribed</strong></p><ul style="margin-left:18px;line-height:1.8">{items}</ul>
  {terms}
</main>"""
    return HTMLResponse(member_ui.page("Refer a colleague", body, provider_line=False))


@app.get("/r/{code}", response_class=HTMLResponse)
async def referral_landing(code: str):
    code = referrals.normalise_code(code)
    referrer = referrals.referrer_by_code(supabase, code) if (code and referrals.enabled()) else None
    if not referrer:
        body = f"""<main class="wrap" style="max-width:640px"><h1 style="margin-bottom:12px">This referral link is not active</h1>
  <p><a class="btn btn-p" href="{SITE_URL}/courses.html">See the courses</a></p></main>"""
        return HTMLResponse(member_ui.page("Referral", body, provider_line=False).replace("<head>", '<head><meta name="robots" content="noindex">', 1), status_code=404)
    gbp = followup.annual_price_gbp()
    price_line = (f"The annual subscription with code {_esc(code)}: £{gbp - 10} for your first year."
                  if gbp else f"The annual subscription with code {_esc(code)}.")
    checkout = f"{referrals.subscription_link()}?prefilled_promo_code={quote(code)}"
    body = f"""<main class="wrap" style="max-width:640px">
  <div class="kicker" style="color:var(--accent);font-size:12px;font-weight:700;letter-spacing:1px;text-transform:uppercase">Meridian CPD</div>
  <h1 style="margin:8px 0 12px">£10 off your first year</h1>
  <p>{price_line}</p>
  <p>Every course in the library, and every new course added during your year.</p>
  <p style="margin:22px 0"><a class="btn btn-p" href="{_esc(checkout)}">Continue to checkout</a></p>
  <p class="muted" style="font-size:13px">The code is filled in at checkout. <a href="{SITE_URL}/referral-terms.html" style="text-decoration:underline">Referral terms</a></p>
</main>"""
    return HTMLResponse(member_ui.page("£10 off your first year", body, provider_line=False).replace("<head>", '<head><meta name="robots" content="noindex">', 1))
