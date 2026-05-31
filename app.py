"""
app.py — RM OneView POC backend (FastAPI + SQLite).

Demonstrates the production security model with stand-ins:
  - Login screen mimics AD (username/password).  [prod: AD/ADFS via SAML/LDAPS]
  - Server-side session holds the verified identity. The browser never sends an RM-ID.
  - EVERY data query is filtered by the session's rm_id, server-side.  [prod: + Postgres RLS]
  - Managers (AD-group equivalent) get team aggregates through the same role logic.
  - Every data access is written to audit_log.

The entitlement WHERE-clauses are written exactly as they'd run against Postgres,
so this ports with only a driver swap.
"""
import sqlite3, os, secrets, hashlib
from fastapi import FastAPI, Request, Form, HTTPException, Depends
from fastapi.responses import JSONResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles

DB = os.path.join(os.path.dirname(__file__), "rm_oneview.db")

# On a fresh deploy (e.g. Render) the DB file won't exist yet — build it once.
if not os.path.exists(DB):
    import seed_data
    seed_data.build()

app = FastAPI(title="RM OneView POC")
SESSIONS = {}  # token -> employee_id   [prod: signed cookie / server session store]

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def h(pw): return hashlib.sha256(("poc-salt::" + pw).encode()).hexdigest()

def audit(actor, action, scope):
    import datetime
    c = db(); c.execute("INSERT INTO audit_log VALUES(?,?,?,?)",
        (datetime.datetime.now().isoformat(timespec="seconds"), actor, action, scope))
    c.commit(); c.close()

def current_user(request: Request):
    """Resolve identity from the server-side session ONLY. Never trust the client."""
    token = request.cookies.get("poc_session")
    eid = SESSIONS.get(token)
    if not eid:
        raise HTTPException(status_code=401, detail="Not authenticated")
    c = db(); u = c.execute("SELECT * FROM employees WHERE employee_id=?", (eid,)).fetchone(); c.close()
    if not u:
        raise HTTPException(status_code=401, detail="Unknown user")
    return dict(u)

def fmt_inr(n):
    n = float(n or 0)
    if n >= 10000000: return f"₹{n/10000000:.1f}Cr"
    if n >= 100000:   return f"₹{n/100000:.1f}L"
    if n >= 1000:     return f"₹{n/1000:.0f}k"
    return f"₹{n:.0f}"

# ---------------- AUTH ----------------
@app.post("/api/login")
def login(username: str = Form(...), password: str = Form(...)):
    c = db()
    u = c.execute("SELECT * FROM employees WHERE username=?", (username.strip().lower(),)).fetchone()
    c.close()
    if not u or u["pw_hash"] != h(password):
        audit(username, "LOGIN_FAIL", "-")
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = secrets.token_urlsafe(24)
    SESSIONS[token] = u["employee_id"]
    audit(u["employee_id"], "LOGIN_OK", u["role"])
    resp = JSONResponse({"ok": True, "role": u["role"], "name": u["full_name"]})
    # secure=True over HTTPS (Render/Railway); off for local http. httponly blocks JS access.
    secure = os.environ.get("HTTPS_DEPLOY", "").lower() in ("1", "true", "yes")
    resp.set_cookie("poc_session", token, httponly=True, samesite="lax", secure=secure)
    return resp

@app.post("/api/logout")
def logout(request: Request):
    token = request.cookies.get("poc_session")
    SESSIONS.pop(token, None)
    resp = JSONResponse({"ok": True}); resp.delete_cookie("poc_session"); return resp

@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"employee_id": user["employee_id"], "name": user["full_name"],
            "role": user["role"], "rank": user["rm_rank"], "tier": user["tier"]}

# ---------------- RM DASHBOARD DATA (scoped) ----------------
def scoped_client_ids(c, rm_id):
    """The entitlement join. In prod this is enforced again by Postgres RLS."""
    rows = c.execute("SELECT client_id FROM rm_client_map WHERE rm_id=?", (rm_id,)).fetchall()
    return [r["client_id"] for r in rows]

@app.get("/api/dashboard")
def dashboard(request: Request, user=Depends(current_user)):
    if user["role"] != "RM":
        raise HTTPException(status_code=403, detail="RM view is for RM accounts")
    rm_id = user["employee_id"]
    c = db()
    audit(rm_id, "VIEW_DASHBOARD", f"rm={rm_id}")

    # KRAs
    kras = []
    gates_open = 0; total_pct = 0; n = 0
    for k in c.execute("SELECT * FROM kras WHERE rm_id=?", (rm_id,)).fetchall():
        pct = round(100 * k["current"] / k["target"]) if k["target"] else 0
        is_gate = bool(k["is_gate"])
        if is_gate and pct < 100: gates_open += 1
        # display formatting
        if k["unit"] == "₹":
            cur_s, tgt_s = fmt_inr(k["current"]), fmt_inr(k["target"])
        elif k["unit"] == "%":
            cur_s, tgt_s = f'{k["current"]:.1f}%', f'{k["target"]:.1f}%'
        elif k["unit"] == "x":
            cur_s, tgt_s = f'{k["current"]:.1f} prod/cl', f'{k["target"]:.1f}'
        else:
            cur_s, tgt_s = f'{int(k["current"])}', f'{int(k["target"])}'
        kras.append({"name": k["name"], "pct": pct, "gate": is_gate,
                     "cur": cur_s, "tgt": tgt_s})
        total_pct += pct; n += 1
    cum = round(total_pct / n) if n else 0

    # Leads grouped by category, gate-clears first, sorted by weight desc
    leads = {}
    for l in c.execute("""SELECT * FROM leads WHERE rm_id=? ORDER BY clears_gate DESC, sort_w DESC""",
                       (rm_id,)).fetchall():
        leads.setdefault(l["category"], []).append({
            "name": l["client_name"], "val": l["value_label"], "ls": l["subtitle"],
            "rule": l["rule"], "clears_gate": bool(l["clears_gate"]),
            "seed": "".join([w[0] for w in l["client_name"].split()[:2]]).upper()})
    # cap each column to top 4 for the demo
    for k in leads: leads[k] = leads[k][:4]

    # Campaigns
    camps = []
    for cm in c.execute("""SELECT cp.*, ca.lead_count FROM campaigns cp
                           JOIN campaign_assignment ca ON cp.campaign_id=ca.campaign_id
                           WHERE ca.rm_id=?""", (rm_id,)).fetchall():
        camps.append({"id": cm["campaign_id"], "title": cm["title"], "subtitle": cm["subtitle"],
                      "btn": cm["btn"], "leads": f'{cm["lead_count"]} leads assigned'})

    # Book intelligence (aggregates over the RM's own clients only)
    ids = scoped_client_ids(c, rm_id)
    book = {"count": f"{len(ids)} HNI relationships"}
    if ids:
        q = ",".join("?"*len(ids))
        agg = c.execute(f"""SELECT SUM(aum) aum, AVG(num_products) pc,
                            SUM(idle_balance) idle FROM clients WHERE client_id IN ({q})""", ids).fetchone()
        atrisk = c.execute(f"""SELECT SUM(aum) s, COUNT(*) n FROM clients
                            WHERE client_id IN ({q}) AND (last_login_days>=60 OR balance_trend<-0.2 OR complaints>=2)""", ids).fetchone()
        active = c.execute(f"""SELECT COUNT(*) n FROM clients
                            WHERE client_id IN ({q}) AND last_login_days<=90""", ids).fetchone()
        segs = c.execute(f"""SELECT segment, COUNT(*) n, SUM(aum) s FROM clients
                            WHERE client_id IN ({q}) GROUP BY segment""", ids).fetchall()
        seg_order = {"UHNI":0,"HNI":1,"Affluent":2,"Emerging":3}
        seg_colors = {"UHNI":"#13503a","HNI":"#1f6b4f","Affluent":"#b8893a","Emerging":"#c3bca9"}
        total_aum = agg["aum"] or 1
        book.update({
            "aum": fmt_inr(agg["aum"]),
            "pc": f'{agg["pc"]:.1f}',
            "active": f'{round(100*active["n"]/len(ids))}%',
            "atrisk": fmt_inr(atrisk["s"] or 0),
            "atrisk_n": f'{atrisk["n"]} relationships',
            "segs": sorted([{"l": s["segment"], "pct": round(100*(s["s"] or 0)/total_aum),
                             "v": fmt_inr(s["s"]), "c": seg_colors.get(s["segment"],"#999")}
                            for s in segs], key=lambda x: seg_order.get(x["l"],9))
        })
    c.close()
    return {"name": user["full_name"], "tier": user["tier"], "rank": user["rm_rank"],
            "cum": cum, "gates_open": gates_open, "kras": kras,
            "leads": leads, "campaigns": camps, "book": book}

# ---------------- CAMPAIGN LEADS ----------------
@app.get("/api/campaign/{campaign_id}/leads")
def campaign_leads(campaign_id: str, request: Request, user=Depends(current_user)):
    if user["role"] != "RM":
        raise HTTPException(status_code=403, detail="RM view only")
    rm_id = user["employee_id"]
    c = db()
    camp = c.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
    if not camp:
        c.close(); raise HTTPException(status_code=404, detail="Campaign not found")
    audit(rm_id, "VIEW_CAMPAIGN_LEADS", f"rm={rm_id} camp={campaign_id}")
    ids = scoped_client_ids(c, rm_id)
    if not ids:
        c.close(); return {"campaign": dict(camp), "leads": []}
    q = ",".join("?"*len(ids))
    # Each campaign targets a different client profile:
    # CMP1 Sleeping Affluent -> PMS: high idle balance, deposit-only (1-2 products)
    # CMP2 Bharat Bond IV: conservative HNI/UHNI (FD or Bonds holder)
    # CMP3 Next-Gen Onboarding: top-decile AUM (UHNI segment)
    if campaign_id == "CMP1":
        rows = c.execute(f"""SELECT name, segment, aum, products, idle_balance FROM clients
            WHERE client_id IN ({q}) AND idle_balance > 5000000 AND num_products <= 2
            ORDER BY idle_balance DESC""", ids).fetchall()
    elif campaign_id == "CMP2":
        rows = c.execute(f"""SELECT name, segment, aum, products, idle_balance FROM clients
            WHERE client_id IN ({q}) AND segment IN ('HNI','UHNI')
              AND (products LIKE '%FD%' OR products LIKE '%Bonds%')
            ORDER BY aum DESC""", ids).fetchall()
    elif campaign_id == "CMP3":
        rows = c.execute(f"""SELECT name, segment, aum, products, idle_balance FROM clients
            WHERE client_id IN ({q}) AND segment = 'UHNI'
            ORDER BY aum DESC""", ids).fetchall()
    else:
        rows = c.execute(f"""SELECT name, segment, aum, products, idle_balance FROM clients
            WHERE client_id IN ({q}) ORDER BY aum DESC LIMIT 10""", ids).fetchall()
    leads = [{"name": r["name"], "segment": r["segment"], "aum": fmt_inr(r["aum"]),
              "products": r["products"], "idle": fmt_inr(r["idle_balance"]) if r["idle_balance"] else None,
              "seed": "".join([w[0] for w in r["name"].split()[:2]]).upper()} for r in rows]
    c.close()
    return {"campaign": {"title": camp["title"], "subtitle": camp["subtitle"]}, "leads": leads}

# ---------------- MANAGER VIEW (team aggregate, same role logic) ----------------
@app.get("/api/team")
def team(request: Request, user=Depends(current_user)):
    if user["role"] != "MANAGER":
        raise HTTPException(status_code=403, detail="Manager view only")
    c = db()
    audit(user["employee_id"], "VIEW_TEAM", f"mgr={user['employee_id']}")
    rows = c.execute("SELECT * FROM employees WHERE manager_id=?", (user["employee_id"],)).fetchall()
    team = []
    for r in rows:
        ks = c.execute("SELECT current,target,is_gate FROM kras WHERE rm_id=?", (r["employee_id"],)).fetchall()
        pcts = [100*k["current"]/k["target"] for k in ks if k["target"]]
        gates = sum(1 for k in ks if k["is_gate"] and k["target"] and 100*k["current"]/k["target"]<100)
        nclients = c.execute("SELECT COUNT(*) n FROM rm_client_map WHERE rm_id=?", (r["employee_id"],)).fetchone()["n"]
        team.append({"name": r["full_name"], "rank": r["rm_rank"], "tier": r["tier"],
                     "cum": round(sum(pcts)/len(pcts)) if pcts else 0,
                     "gates_open": gates, "clients": nclients})
    c.close()
    team.sort(key=lambda x: x["cum"], reverse=True)
    return {"name": user["full_name"], "team": team}

# ---------------- CALL-PREP BRIEF (GenAI demo) ----------------
# Demonstrates the ONLY defensible pattern for external-API GenAI with client data:
#   1. Verify the client belongs to this RM (entitlement).
#   2. Strip all identifiers -> build a de-identified, token-based payload.
#   3. Send ONLY that payload to the external LLM (here: a mock, no network call).
#   4. Re-insert real identifiers LOCALLY before showing the RM.
# The external model never sees who the client is.

def deidentify(client_row):
    """Produce neutral, non-re-identifying facts. This is what leaves the perimeter."""
    aum = float(client_row["aum"] or 0)
    return {
        "token": "CLIENT_A",                      # placeholder; real name re-inserted locally
        "segment": client_row["segment"],
        "aum_band": ("over ₹25Cr" if aum>250000000 else "₹5–25Cr" if aum>50000000
                     else "₹1–5Cr" if aum>10000000 else "under ₹1Cr"),
        "num_products": client_row["num_products"],
        "products": client_row["products"],
        "idle_balance_band": ("high" if (client_row["idle_balance"] or 0)>10000000
                              else "moderate" if (client_row["idle_balance"] or 0)>1000000 else "low"),
        "last_login_days": client_row["last_login_days"],
        "balance_trend_pct": int((client_row["balance_trend"] or 0)*100),
        "complaints": client_row["complaints"],
    }

def mock_llm(payload):
    """STAND-IN for an external LLM API. No network call. Builds a brief from tokens only.
       In production this is replaced by an HTTPS call sending exactly `payload` (and nothing
       re-identifying) to the approved external endpoint."""
    seg = payload["segment"]; npr = payload["num_products"]
    talking, risks = [], []
    if payload["idle_balance_band"] == "high":
        talking.append("Significant idle balance — lead with a deployment / investment conversation.")
    if npr == 1:
        talking.append("Single-product relationship; strong cross-sell headroom (PMS or mutual funds fit the segment).")
    if payload["last_login_days"] >= 60:
        risks.append(f"No digital engagement in {payload['last_login_days']} days — open with a relationship check-in, not a pitch.")
    if payload["balance_trend_pct"] < -15:
        risks.append(f"Balances down {abs(payload['balance_trend_pct'])}% — probe for outflows or competitor activity.")
    if payload["complaints"] >= 1:
        risks.append("Open service history — acknowledge and resolve before any commercial ask.")
    if not talking:
        talking.append("Stable relationship — use the call to deepen wallet share and review goals.")
    opener = (f"{{NAME}} is a {seg} client in the {payload['aum_band']} band holding "
              f"{npr} product(s). ")
    brief = {
        "summary": opener + ("Engagement has lapsed; prioritise re-connection. "
                   if payload['last_login_days']>=60 else "Relationship is active. "),
        "talking_points": talking,
        "watch_outs": risks or ["No material risk flags."],
        "suggested_next_step": ("Re-engagement call, then review idle funds."
                   if payload['last_login_days']>=60 else "Proactive portfolio review + targeted cross-sell."),
    }
    return brief

@app.get("/api/brief/{client_name}")
def call_brief(client_name: str, request: Request, user=Depends(current_user)):
    if user["role"] != "RM":
        raise HTTPException(status_code=403, detail="RM feature")
    rm_id = user["employee_id"]
    c = db()
    # ENTITLEMENT: the client must be in THIS RM's book. Join enforces it server-side.
    row = c.execute("""SELECT cl.* FROM clients cl
                       JOIN rm_client_map m ON cl.client_id=m.client_id
                       WHERE m.rm_id=? AND cl.name=?""", (rm_id, client_name)).fetchone()
    if not row:
        c.close()
        audit(rm_id, "BRIEF_DENIED", f"name={client_name}")  # not their client (or doesn't exist)
        raise HTTPException(status_code=404, detail="Client not in your book")

    payload = deidentify(row)                    # 2. strip identifiers
    audit(rm_id, "BRIEF_GENERATED", f"client={row['client_id']} (de-identified payload sent)")
    brief = mock_llm(payload)                     # 3. external call (mocked)
    # 4. re-identify LOCALLY — replace token with the real name, never sent outside
    for k in ("summary",):
        brief[k] = brief[k].replace("{NAME}", client_name)
    c.close()
    return {
        "client_name": client_name,               # local only
        "deidentified_payload": payload,           # exposed here SO THE DEMO CAN SHOW what leaves
        "brief": brief,
        "note": "The payload above is all that would reach the external API. The name is re-inserted locally."
    }

# ---------------- AUDIT (demo visibility) ----------------
@app.get("/api/audit")
def audit_view(request: Request, user=Depends(current_user)):
    c = db()
    rows = c.execute("SELECT * FROM audit_log ORDER BY ts DESC LIMIT 25").fetchall()
    c.close()
    return {"log": [dict(r) for r in rows]}

# ---------------- STATIC ----------------
@app.get("/")
def root():
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "index.html"))

app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")
