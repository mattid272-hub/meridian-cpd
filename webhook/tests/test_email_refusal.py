"""Resend refusals: the reason reaches the log, a rate limit is retried, and the My CPD
sign-in page only says "sent" when Resend accepted the email. Run: python3 tests/test_email_refusal.py"""
import asyncio, os, sys
os.environ.update(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x", SUPABASE_URL="https://example.supabase.co",
                  SUPABASE_SERVICE_ROLE_KEY="eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.x", SESSION_SECRET="s",
                  ADMIN_PASSWORD="test-admin", RESEND_API_KEY="re_test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import httpx
import email_sender
import main
from fastapi.testclient import TestClient

calls, answers = [], []
class Resp:
    def __init__(s, status, text="", headers=None): s.status_code, s.text, s.headers = status, text, headers or {}
class FakeClient:
    def __init__(s, *a, **k): pass
    async def __aenter__(s): return s
    async def __aexit__(s, *a): return False
    async def post(s, url, **k): calls.append(k.get("json")); return answers.pop(0)
httpx.AsyncClient = FakeClient
async def no_sleep(_): pass
asyncio_sleep = asyncio.sleep
asyncio.sleep = no_sleep

# 1. A rate limit is retried and then goes through.
calls.clear(); answers[:] = [Resp(429, '{"name":"rate_limit_exceeded"}'), Resp(200, '{"id":"x"}')]
asyncio.run(email_sender._send("a@b.co", "A B", "s", "b"))
assert len(calls) == 2, calls

# 2. A refusal that a retry cannot fix raises with Resend's own reason, and is not retried.
calls.clear(); answers[:] = [Resp(422, '{"name":"validation_error","message":"Invalid `to` field"}')]
try:
    asyncio.run(email_sender._send("a@b.co", "A B", "s", "b")); raise SystemExit("should have raised")
except email_sender.ResendRefused as e:
    assert e.status == 422 and "Invalid `to` field" in str(e), str(e)
assert len(calls) == 1

# 3. A used-up quota still fails after the retries, with the reason.
calls.clear(); answers[:] = [Resp(429, '{"name":"daily_quota_exceeded"}')] * 3
try:
    asyncio.run(email_sender._send("a@b.co", "A B", "s", "b")); raise SystemExit("should have raised")
except email_sender.ResendRefused as e:
    assert e.status == 429 and "daily_quota_exceeded" in str(e)
assert len(calls) == 3

# 3b. A dropped connection (the email never reaches Resend) is retried and then goes through.
class Drop:
    pass
calls.clear(); answers[:] = [Drop(), Resp(200, '{"id":"x"}')]
_post = FakeClient.post
async def post_drop(s, url, **k):
    calls.append(k.get("json")); a = answers.pop(0)
    if isinstance(a, Drop): raise httpx.ConnectError("connection reset")
    return a
FakeClient.post = post_drop
asyncio.run(email_sender._send("a@b.co", "A B", "s", "b"))
assert len(calls) == 2
calls.clear(); answers[:] = [Drop(), Drop(), Drop()]
try:
    asyncio.run(email_sender._send("a@b.co", "A B", "s", "b")); raise SystemExit("should have raised")
except email_sender.ResendRefused as e:
    assert "could not reach Resend" in str(e)
FakeClient.post = _post

# 4. The sign-in link: "sent" only when Resend accepted it.
class Res:
    def __init__(s, data): s.data = data
class Q:
    def select(s, *a, **k): return s
    def eq(s, *a): return s
    def execute(s): return Res([{"id": "m1", "name": "Sam"}])
class DB:
    def table(s, t): return Q()
main.supabase = DB()
c = TestClient(main.app)
answers[:] = [Resp(200, '{"id":"x"}')]
r = c.post("/my-cpd/send-link", data={"email": "sam@example.com"}, follow_redirects=False)
assert r.headers["location"].endswith("msg=sent"), r.headers["location"]
answers[:] = [Resp(403, '{"name":"validation_error","message":"domain not verified"}')]
r = c.post("/my-cpd/send-link", data={"email": "sam@example.com"}, follow_redirects=False)
assert r.headers["location"].endswith("msg=sendfail"), r.headers["location"]
page = c.get("/my-cpd?msg=sendfail").text
assert "couldn't send the email just now" in page
asyncio.sleep = asyncio_sleep
print("ok: email refusals")
