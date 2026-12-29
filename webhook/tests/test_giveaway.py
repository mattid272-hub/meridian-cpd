"""The giveaway: one course free to anyone between two dates (Christmas 2026).
Run: python3 tests/test_giveaway.py

What must hold: while open, a person who has had their free course can still claim the
giveaway course, once; the claim does not use up their free course; before it opens the
old rule applies; after it closes the link says so and no claim goes through, except a
checkout begun in time; turning it off restores the old rule."""
import asyncio, os, sys, types
os.environ.update(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x", SUPABASE_URL="https://example.supabase.co",
                  SUPABASE_SERVICE_ROLE_KEY="eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.x",
                  ADMIN_PASSWORD="test-admin", STRIPE_PRICE_SINGLE="price_single",
                  STRIPE_PRICE_SUBSCRIPTION="price_sub", STRIPE_PRICE_SERIES="price_series",
                  OUTREACH_SCHEDULER="off", NEWS_SCHEDULER="off")
os.environ.pop("CHECKOUT_SESSIONS", None)
os.environ.pop("FREE_COURSE_CODE", None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import main
from fastapi.testclient import TestClient

fails = 0
def check(name, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + name)
    fails += 0 if cond else 1

main.supabase = types.SimpleNamespace(table=lambda t: (_ for _ in ()).throw(RuntimeError("no database in this test")))
main._refresh_under_review = lambda: None
main.refresh_catalogue = lambda force=False: None
main.UNDER_REVIEW.clear()

# ── A tiny members/purchases store in place of the database ──
MEMBERS: dict = {}     # email -> member
PURCHASES: list = []   # rows as the purchases table holds them
def reset(**rows_by_email):
    MEMBERS.clear(); PURCHASES.clear()
    for i, (email, rows) in enumerate(rows_by_email.items()):
        email = email.replace("_at_", "@") + ".co"
        MEMBERS[email] = {"id": f"m{i}", "email": email}
        for r in rows:
            PURCHASES.append(dict(r, member_id=f"m{i}"))
main._member_by_email = lambda email: MEMBERS.get(email)
main._member_purchases = lambda mid: [p for p in PURCHASES if p["member_id"] == mid]
main._order_purchases = lambda sid: [p for p in PURCHASES if p["stripe_session_id"] == sid]

FREE = {"course_id": "MER-DEA-001", "amount_gbp": 0, "stripe_session_id": "cs_live_first0000001"}
PAID = {"course_id": "MER-ALL-022", "amount_gbp": 19.99, "stripe_session_id": "cs_live_paid00000001"}

from datetime import datetime, timedelta
G, UK = "MER-ALL-020", main._UK
OPEN, BEFORE, AFTER = datetime(2026,12,24,10,tzinfo=UK), datetime(2026,12,22,23,59,59,tzinfo=UK), datetime(2026,12,29,0,0,tzinfo=UK)
NOW = OPEN
main._now_uk = lambda: NOW
def at(t):
    global NOW
    NOW = t
RD = dict(FREE, purchased_at="2026-10-22T10:00:00+00:00")
CLAIM = {"course_id": G, "amount_gbp": 0, "stripe_session_id": "cs_live_gift0000001", "purchased_at": "2026-12-24T10:00:00Z"}
def run_checkout(sid, amount, ref="MER-DEA-001", price="price_single", email="a@x.co", subscription=None, created=None):
    made = []
    main.get_or_create_member = lambda e, n, c, plan: MEMBERS.setdefault(e, {"id": f"m{len(MEMBERS)}", "email": e})
    def log(member_id, cid, session_id, amt, series_id=""):
        made.append(("purchase", cid))
        PURCHASES.append({"member_id": member_id, "course_id": cid, "stripe_session_id": session_id,
                          "amount_gbp": amt / 100, "emailed_at": None, "purchased_at": NOW.isoformat()})
    main.log_purchase = log
    main.ensure_completion_token = lambda m, c: "tok"
    main._mark_emailed = lambda s, c: [p.update(emailed_at="now") for p in PURCHASES if p["stripe_session_id"] == s and p["course_id"] == c]
    async def send(**kw): made.append(("email", kw["course_id"]))
    main.send_course_email = send
    main.sync_subscription = lambda sub: None
    main.stripe.Subscription.retrieve = lambda s: {}
    item = types.SimpleNamespace(price=types.SimpleNamespace(id=price))
    main.stripe.checkout.Session.list_line_items = lambda s, limit=5: types.SimpleNamespace(data=[item])
    session = types.SimpleNamespace(id=sid, customer="cus_1", amount_total=amount, client_reference_id=ref,
                                    subscription=subscription, metadata={}, created=created,
                                    customer_details={"email": email, "name": "Buyer"})
    asyncio.run(main.handle_checkout(session))
    return made


check("dates: closed just before 23 Dec, open at midnight, open to the end of 28 Dec, closed on 29 Dec",
      [main.giveaway_open(G, x) for x in (BEFORE, BEFORE + timedelta(seconds=1), AFTER - timedelta(seconds=1), AFTER)] == [False, True, True, False])
check("only the named course", not main.giveaway_open("MER-DEA-001") and not main.giveaway_open(""))
reset(a_at_x=[RD])
check("open: a free member can claim it", not main.had_free_course("a@x.co", course=G))
check("open: the ordinary free course is still once per person", main.had_free_course("a@x.co", course="MER-ALL-022") and main.had_free_course("a@x.co"))
reset(a_at_x=[RD, CLAIM])
check("open: not twice", main.had_free_course("a@x.co", course=G))
reset(a_at_x=[CLAIM])
check("the claim leaves the free course unused", not main.had_free_course("a@x.co", course="MER-DEA-001"))
at(AFTER)
check("after: a past claim still leaves the free course unused", not main.had_free_course("a@x.co", course="MER-DEA-001"))
reset(a_at_x=[dict(CLAIM, purchased_at="2026-11-10T10:00:00Z")])
check("the same course taken free in November was the free course", main.had_free_course("a@x.co", course="MER-DEA-001"))
at(BEFORE); reset(a_at_x=[RD])
check("before: the old rule", main.had_free_course("a@x.co", course=G))

at(OPEN); reset(a_at_x=[RD])
ok = [("purchase", G), ("email", G)]
check("webhook: a free member's claim is recorded and sent", run_checkout("cs_live_gift0000001", 0, ref=G, created=OPEN.timestamp()) == ok)
check("webhook: a second claim is not", run_checkout("cs_live_gift0000002", 0, ref=G, created=OPEN.timestamp()) == [])
check("webhook: another free course is not", run_checkout("cs_live_gift0000003", 0, ref="MER-ALL-022", created=OPEN.timestamp()) == [])
at(AFTER + timedelta(minutes=5)); reset(a_at_x=[RD])
check("webhook: begun at 23:58, finished after midnight, goes through", run_checkout("cs_live_gift0000004", 0, ref=G, created=(AFTER - timedelta(minutes=2)).timestamp()) == ok)
reset(a_at_x=[RD])
check("webhook: begun after the close is refused for a free member", run_checkout("cs_live_gift0000005", 0, ref=G, created=AFTER.timestamp()) == [])

c = TestClient(main.app, follow_redirects=False)
main._clean_email = lambda e: str(e or "").strip().lower()
at(OPEN); reset(a_at_x=[RD])
t = c.get("/free/" + G).text
check("page: says until Monday 28 December", "Free until Monday 28 December, one per person." in t)
check("page: says we will email them, with a box to refuse", "We'll also email you now and then" in t and 'name="no_offers"' in t)
check("page: another free course has neither", 'name="no_offers"' not in c.get("/free/MER-DEA-001").text)
refused = []
main.outreach.suppress = lambda db, e, why: refused.append(e)
main.outreach.is_suppressed = lambda db, e: e in refused
main.outreach.unsubscribe_url = lambda e: "https://app/unsubscribe?e=" + e
r = c.post("/free/" + G, data={"email": "b@x.co", "no_offers": "1"})
check("claim: ticking the box is saved and the claim still goes on", refused == ["b@x.co"] and r.status_code == 303)
c.post("/free/" + G, data={"email": "n2@x.co"})
check("claim: not ticking it saves nothing", refused == ["b@x.co"])
r = c.post("/free/" + G, data={"email": "nope"})
check("claim: no email address, no course", r.status_code == 400 and "does not look like an email" in r.text)
why = {"tick@x.co": main.GIVEAWAY_REFUSAL, "bounce@x.co": "bounced"}
old_db = main.supabase
class _Rows:
    def __init__(s): s.e = None
    def select(s, *a): return s
    def eq(s, k, v): s.e = v; return s
    def execute(s): return types.SimpleNamespace(data=[{"reason": why[s.e]}] if s.e in why else [])
main.supabase = types.SimpleNamespace(table=lambda t: _Rows())
main._carry_refusal("tick@x.co", "right@x.co"); main._carry_refusal("bounce@x.co", "right2@x.co")
main.supabase = old_db
check("a refusal follows a corrected address; a bounce does not", "right@x.co" in refused and "right2@x.co" not in refused)
check("offers: notice, or nothing after a refusal", main._giveaway_offers("a@x.co") == "notice" and main._giveaway_offers("b@x.co") == "none")
check("page: another course is unchanged", "The free course is one per person." in c.get("/free/MER-DEA-001").text)
r = c.post("/free/" + G, data={"email": "a@x.co"})
check("page: a free member goes on to checkout", r.status_code == 303 and "stripe.com" in r.headers["location"] and G in r.headers["location"])
reset(a_at_x=[RD, CLAIM])
check("page: a repeat claim points to My CPD", "You already have this course" in c.post("/free/" + G, data={"email": "a@x.co"}).text)
at(AFTER)
check("page: closed on 29 December", "This giveaway has closed" in c.get("/free/" + G).text and "This giveaway has closed" in c.post("/free/" + G, data={"email": "n@x.co"}).text)
check("page: other free links still work after it", "Enter your email" in c.get("/free/MER-DEA-001").text)

s = main.stripe.StripeObject.construct_from({"id": "cs_live_gift0000001", "created": int(OPEN.timestamp()), "customer_details": {"email": "a@x.co"}}, "k")
main._thanks_signin_open = lambda *a: False
m = {"id": "m0", "email": "a@x.co", "plan": "single", "marketing_consent": True}
at(OPEN); p = main._thanks_page(s, [CLAIM], m).body.decode()
check("thanks: says we will email, with a way to stop, and does not ask as if we had not", "stop these emails" in p and "unsubscribe?e=a@x.co" in p and "Only if you say yes" not in main._thanks_page(s, [CLAIM], dict(m, marketing_consent=None)).body.decode())
check("thanks: £79 line before 1 January", "£79 a year until 31 December" in p and "/#offer" in p)
at(datetime(2027,1,1,0,0,tzinfo=UK)); p = main._thanks_page(s, [CLAIM], m).body.decode()
check("thanks: no £79 from 1 January", "£79" not in p and "/#offer" in p)
check("thanks: subscribers see no offer", "/#offer" not in main._thanks_page(s, [CLAIM], dict(m, plan="subscription")).body.decode())
check("thanks: an ordinary free order is unchanged", "The rest of the library" not in main._thanks_page(s, [RD], m).body.decode())
main.GIVEAWAY_COURSE = ""; at(OPEN); reset(a_at_x=[RD])
check("switched off: the old rule", main.had_free_course("a@x.co", course=G) and "The free course is one per person." in c.get("/free/" + G).text)

print("\n" + ("ALL CHECKS PASSED" if not fails else f"{fails} FAILED"))
def test_giveaway():
    assert not fails
if __name__ == "__main__":
    sys.exit(1 if fails else 0)
