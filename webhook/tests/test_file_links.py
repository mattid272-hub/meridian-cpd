"""Course files are handed out as signed addresses that expire. Run: python3 tests/test_file_links.py"""
import os, sys, types
os.environ.update(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x", SUPABASE_URL="https://example.supabase.co",
                  SUPABASE_SERVICE_ROLE_KEY="eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.x", ADMIN_PASSWORD="test-admin",
                  OUTREACH_SCHEDULER="off", NEWS_SCHEDULER="off")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import main
calls = []
class Bucket:
    fail = False
    def create_signed_urls(s, names, secs):
        calls.append(("all", len(names)))
        if s.fail: raise RuntimeError("down")
        return [{"path": n, "error": None, "signedURL": f"https://x/object/sign/courses/{n}?token=t{len(calls)}"} for n in names if n != "MER-ODD-001.pdf"]
    def create_signed_url(s, n, secs):
        calls.append(("one", n))
        if s.fail: raise RuntimeError("down")
        return {"signedURL": f"https://x/object/sign/courses/{n}?token=one"}
B = Bucket()
main.supabase = types.SimpleNamespace(storage=types.SimpleNamespace(from_=lambda b: B))
u = main._pdf_url("MER-ALL-020")
assert "/object/sign/courses/MER-ALL-020-deck.pdf?token=" in u and main._notes_url("MER-ALL-020") and len(calls) == 1
assert "token=one" in main._storage_url("MER-ODD-001.pdf")          # not in the batch: signed alone
n = len(calls); main._file_links = {k: (v, 0) for k, (v, _e) in main._file_links.items()}
assert main._pdf_url("MER-ALL-020") != u and len(calls) == n + 1     # expired: signed again
B.fail = True; main._file_links = {}
assert main._pdf_url("MER-ALL-020").endswith("/object/public/courses/MER-ALL-020-deck.pdf")
n = len(calls); main._pdf_url("MER-ALL-020"); assert len(calls) == n  # does not hammer a failing service
print("ALL PASSED")
def test_file_links(): pass
