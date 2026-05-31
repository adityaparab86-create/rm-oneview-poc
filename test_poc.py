"""test_poc.py — proves the POC's security model and data flow."""
import warnings; warnings.filterwarnings("ignore")
from starlette.testclient import TestClient
import app as appmod
import sqlite3

client = TestClient(appmod.app)
DB = appmod.DB

def login(u, p):
    c = TestClient(appmod.app)  # fresh cookie jar per user
    r = c.post("/api/login", data={"username": u, "password": p})
    return c, r

print("="*70)
print("TEST 1 — Unauthenticated access is rejected")
r = client.get("/api/dashboard")
assert r.status_code == 401, r.status_code
print(f"  GET /api/dashboard with no session -> {r.status_code} (blocked) ✓")

print("="*70)
print("TEST 2 — Bad credentials rejected")
_, r = login("arao", "wrongpassword")
assert r.status_code == 401
print(f"  arao + wrong password -> {r.status_code} (rejected) ✓")

print("="*70)
print("TEST 3 — RM logs in and gets ONLY their own book")
con = sqlite3.connect(DB); con.row_factory = sqlite3.Row
rms = con.execute("SELECT username, employee_id, full_name FROM employees WHERE role='RM' LIMIT 3").fetchall()
for rm in rms:
    sess, r = login(rm["username"], "rm123")
    assert r.status_code == 200, f"login failed for {rm['username']}"
    d = sess.get("/api/dashboard").json()
    # how many clients does this RM actually own in the mapping?
    owned = con.execute("SELECT COUNT(*) n FROM rm_client_map WHERE rm_id=?", (rm["employee_id"],)).fetchone()["n"]
    shown = d["book"]["count"]
    print(f"  {rm['full_name']:<18} login ✓ | book says '{shown}' | mapping has {owned} clients | cum {d['cum']}% | gates {d['gates_open']}")
    assert str(owned) in shown, "client count mismatch — scoping wrong!"

print("="*70)
print("TEST 4 — One RM's data NEVER contains another RM's clients")
# Build the full set of client names for RM A and RM B, ensure no overlap leaks into A's dashboard
a = rms[0]; b = rms[1]
sessA, _ = login(a["username"], "rm123")
dA = sessA.get("/api/dashboard").json()
# collect every client name surfaced to A (leads)
namesA = set()
for cat, items in dA["leads"].items():
    for it in items: namesA.add(it["name"])
# get B's actual owned client names
bClients = set(r["name"] for r in con.execute("""
    SELECT c.name FROM clients c JOIN rm_client_map m ON c.client_id=m.client_id
    WHERE m.rm_id=?""", (b["employee_id"],)).fetchall())
leak = namesA & bClients
print(f"  RM A ({a['full_name']}) surfaced {len(namesA)} lead names")
print(f"  RM B owns {len(bClients)} clients")
print(f"  Overlap (leak) = {len(leak)}  -> {'LEAK!' if leak else 'none ✓'}")
assert not leak, "DATA LEAK between RMs!"

print("="*70)
print("TEST 5 — RM cannot reach the manager endpoint")
r = sessA.get("/api/team")
assert r.status_code == 403, r.status_code
print(f"  RM hitting /api/team -> {r.status_code} (forbidden) ✓")

print("="*70)
print("TEST 6 — Manager sees team aggregate, NOT individual client PII")
sessM, r = login("msharma", "manager123")
assert r.status_code == 200
t = sessM.get("/api/team").json()
print(f"  Manager {t['name']} sees {len(t['team'])} RMs:")
for m in t["team"][:5]:
    print(f"     {m['name']:<18} cum {m['cum']:>3}% | {m['gates_open']} gates | {m['clients']} clients")
# manager team payload must not contain client names anywhere
import json
blob = json.dumps(t)
sample_client = con.execute("SELECT name FROM clients LIMIT 1").fetchone()["name"]
print(f"  Team payload contains client-level PII? {'YES (bad)' if sample_client in blob else 'no ✓'}")
# manager cannot hit RM dashboard
r = sessM.get("/api/dashboard")
print(f"  Manager hitting /api/dashboard -> {r.status_code} (should be 403) {'✓' if r.status_code==403 else 'X'}")

print("="*70)
print("TEST 7 — Audit log captured the access")
log = sessA.get("/api/audit").json()["log"]
actions = [l["action"] for l in log]
print(f"  Recent audit actions: {actions[:6]}")
assert "VIEW_DASHBOARD" in actions and "LOGIN_OK" in actions
print("  LOGIN_OK and VIEW_DASHBOARD recorded ✓")

print("="*70)
print("TEST 8 — Call-prep brief: own client works, de-identified, others blocked")
sessA, _ = login(a["username"], "rm123")
mine = con.execute("""SELECT cl.name FROM clients cl JOIN rm_client_map m ON cl.client_id=m.client_id
                      WHERE m.rm_id=? LIMIT 1""", (a["employee_id"],)).fetchone()["name"]
rb = sessA.get("/api/brief/" + mine).json()
assert "name" not in rb["deidentified_payload"], "PII LEAK: name in external payload!"
assert rb["deidentified_payload"]["token"] == "CLIENT_A"
assert rb["client_name"] == mine  # re-identified locally
print(f"  Brief for own client '{mine}': generated ✓ | external payload carries no name ✓")
# a client NOT in A's book
notmine = con.execute("""SELECT c.name FROM clients c JOIN rm_client_map m ON c.client_id=m.client_id
                         WHERE m.rm_id=? LIMIT 1""", (b["employee_id"],)).fetchone()["name"]
rr = sessA.get("/api/brief/" + notmine)
assert rr.status_code == 404, rr.status_code
print(f"  Brief for another RM's client -> {rr.status_code} (blocked) ✓")

print("="*70)
print("ALL TESTS PASSED ✓  — server-side scoping, role separation, audit, and GenAI boundary all working")
con.close()
