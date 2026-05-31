"""
seed_data.py — builds the dummy database for the RM OneView POC.

This mirrors the production model:
  - employees      : the AD-equivalent identity table (employee_id is the shared key)
  - rm_client_map  : the RM-to-client mapping that lives inside the BI Postgres
  - clients        : the HNI book
  - kras           : per-RM KRA achievement vs target (with gate flags)
  - leads          : rule-derived opportunities/risks per RM
  - campaigns      : Central Office pushes
  - audit_log      : every data access, written at runtime by the app

SQLite stands in for Postgres. The schema + queries are written so they port
directly: the entitlement filter is a plain WHERE on rm_id, which becomes
Postgres row-level security in production.
"""
import sqlite3, random, hashlib, os

random.seed(42)  # reproducible dummy data
DB = os.path.join(os.path.dirname(__file__), "rm_oneview.db")

def h(pw):  # toy password hash — POC only, NOT production-grade
    return hashlib.sha256(("poc-salt::" + pw).encode()).hexdigest()

FIRST = ["Ananya","Karan","Meera","Rajiv","Priya","Vikram","Deepa","Arjun",
         "Sneha","Rohan","Farah","Mohan","Latha","Imran","Nisha","Sanjay"]
LAST  = ["Rao","Bhatt","Iyer","Mehta","Menon","Shah","Nair","Kapoor","Pillai",
         "Varma","Khan","Desai","Reddy","Choksi","Sethi","Malhotra"]

SEGMENTS = [("UHNI", 25, 80), ("HNI", 5, 25), ("Affluent", 1, 5), ("Emerging", 0.2, 1)]
PRODUCTS = ["Savings","FD","Mutual Funds","PMS","Insurance","Demat","Forex","Bonds","Loans","Cards"]

KRA_DEFS = [
    # name, is_gate, target, unit
    ("Revenue", 1, 6000000, "₹"),
    ("Activation", 1, 72, ""),
    ("Net New Money", 0, 160000000, "₹"),
    ("Cross-sell", 0, 7.0, "x"),
    ("Retention", 0, 97.0, "%"),
    ("Acquisition", 0, 10, ""),
]

def fmt_inr(n):
    if n >= 10000000: return f"₹{n/10000000:.1f}Cr"
    if n >= 100000:   return f"₹{n/100000:.1f}L"
    if n >= 1000:     return f"₹{n/1000:.0f}k"
    return f"₹{n:.0f}"

def build():
    if os.path.exists(DB): os.remove(DB)
    c = sqlite3.connect(DB); cur = c.cursor()
    cur.executescript("""
    CREATE TABLE employees(
        employee_id TEXT PRIMARY KEY,   -- shared key (also in AD)
        username TEXT UNIQUE,
        pw_hash TEXT,
        full_name TEXT,
        role TEXT,                        -- 'RM' or 'MANAGER' (AD-group equivalent)
        manager_id TEXT,                  -- reporting hierarchy
        rm_rank INTEGER,
        tier TEXT                         -- struggling / mid / top (demo flavour)
    );
    CREATE TABLE clients(
        client_id TEXT PRIMARY KEY,
        name TEXT, segment TEXT, aum REAL,
        products TEXT, num_products INTEGER,
        last_login_days INTEGER, balance_trend REAL,
        complaints INTEGER, idle_balance REAL
    );
    CREATE TABLE rm_client_map(   -- the entitlement source of truth
        rm_id TEXT, client_id TEXT,
        PRIMARY KEY(rm_id, client_id)
    );
    CREATE TABLE kras(
        rm_id TEXT, name TEXT, is_gate INTEGER,
        current REAL, target REAL, unit TEXT
    );
    CREATE TABLE leads(
        rm_id TEXT, category TEXT, client_id TEXT, client_name TEXT,
        value_label TEXT, subtitle TEXT, rule TEXT, clears_gate INTEGER, sort_w REAL
    );
    CREATE TABLE campaigns(
        campaign_id TEXT PRIMARY KEY, title TEXT, subtitle TEXT, btn TEXT
    );
    CREATE TABLE campaign_assignment(rm_id TEXT, campaign_id TEXT, lead_count INTEGER);
    CREATE TABLE audit_log(
        ts TEXT, actor TEXT, action TEXT, scope TEXT
    );
    """)

    # --- managers ---
    managers = [
        ("E1001","msharma","Manish Sharma"),
        ("E1002","kreddy","Kavita Reddy"),
    ]
    for mid, un, nm in managers:
        cur.execute("INSERT INTO employees VALUES(?,?,?,?,?,?,?,?)",
                    (mid, un, h("manager123"), nm, "MANAGER", None, None, None))

    # --- 10 RMs ---
    tiers = ["struggling","struggling","mid","mid","mid","mid","top","top","mid","struggling"]
    rms = []
    used = set()
    for i in range(10):
        fn = FIRST[i % len(FIRST)]; ln = LAST[(i*3) % len(LAST)]
        un = (fn[0] + ln).lower()
        while un in used: un += str(i)
        used.add(un)
        eid = f"E20{i:02d}"
        mgr = managers[i % 2][0]
        rank = {"struggling": random.randint(700,950),
                "mid": random.randint(300,600),
                "top": random.randint(1,60)}[tiers[i]]
        cur.execute("INSERT INTO employees VALUES(?,?,?,?,?,?,?,?)",
                    (eid, un, h("rm123"), f"{fn} {ln}", "RM", mgr, rank, tiers[i]))
        rms.append((eid, un, f"{fn} {ln}", tiers[i]))

    # --- clients + mapping (~200, distributed across RMs) ---
    cid = 0
    for (eid, un, nm, tier) in rms:
        n_clients = random.randint(16, 24)
        for _ in range(n_clients):
            cid += 1
            cid_s = f"C{cid:04d}"
            seg, lo, hi = random.choice(SEGMENTS)
            aum = round(random.uniform(lo, hi) * 10000000, 0)
            npr = random.randint(1, 7)
            prods = ",".join(random.sample(PRODUCTS, npr))
            login_days = random.choice([1,3,5,8,12,20,35,55,71,90,120])
            trend = round(random.uniform(-0.30, 0.20), 2)
            comp = random.choice([0,0,0,1,2])
            idle = round(aum * random.uniform(0, 0.5), 0) if "PMS" not in prods else 0
            cur.execute("INSERT INTO clients VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (cid_s, f"{random.choice(FIRST)} {random.choice(LAST)}",
                         seg, aum, prods, npr, login_days, trend, comp, idle))
            cur.execute("INSERT INTO rm_client_map VALUES(?,?)", (eid, cid_s))

    # --- KRAs per RM, flavoured by tier ---
    tier_mult = {"struggling": (0.38, 0.55), "mid": (0.58, 0.92), "top": (0.99, 1.25)}
    for (eid, un, nm, tier) in rms:
        lo, hi = tier_mult[tier]
        for (name, gate, target, unit) in KRA_DEFS:
            frac = random.uniform(lo, hi)
            # retention is a rate, keep it high-ish
            if name == "Retention": frac = random.uniform(0.93, 1.03) if tier!="struggling" else random.uniform(0.90,0.99)
            current = round(target * frac, 2)
            cur.execute("INSERT INTO kras VALUES(?,?,?,?,?,?)",
                        (eid, name, gate, current, target, unit))

    # --- derive leads from client data via the SAME rules as the dashboard ---
    for (eid, un, nm, tier) in rms:
        clients = cur.execute("""SELECT c.* FROM clients c
                                 JOIN rm_client_map m ON c.client_id=m.client_id
                                 WHERE m.rm_id=?""", (eid,)).fetchall()
        # column order: client_id,name,segment,aum,products,num_products,last_login_days,balance_trend,complaints,idle_balance
        for cl in clients:
            cidx, cname, seg, aum, prods, npr, login_days, trend, comp, idle = cl
            # Rule 1: single-product high balance -> activation (clears gate)
            if npr == 1 and aum > 20000000:
                cur.execute("INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?)",
                    (eid,"Clears a Gate",cidx,cname,"+1 activation",
                     f"{fmt_inr(aum)} · single product",
                     "balance>₹2Cr & products=1",1, aum))
            # Rule 2: high idle balance -> NNM (clears gate)
            elif idle > 10000000:
                cur.execute("INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?)",
                    (eid,"Clears a Gate",cidx,cname,f"{fmt_inr(idle)} NNM",
                     "Idle balance, sweep-ready","idle_balance>₹1Cr",1, idle))
            # Rule 3: disengagement risk
            elif login_days >= 60 or trend < -0.20 or comp >= 2:
                sev = "HIGH" if (login_days>=71 or trend<-0.22 or comp>=2) else "MED"
                cur.execute("INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?)",
                    (eid,"Disengagement Risk",cidx,cname,fmt_inr(aum),
                     f"No login {login_days}d · trend {int(trend*100)}%",
                     f"risk: login>{60}d / trend<-20%",0, aum*(1 if sev=='HIGH' else 0.5)))
            # Rule 4: revenue opportunity (multi-product, decent aum)
            elif 2 <= npr <= 4 and aum > 5000000:
                fee = round(aum * 0.0012, 0)
                cur.execute("INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?)",
                    (eid,"Revenue Opportunities",cidx,cname,fmt_inr(fee),
                     "Cross-sell / rebalance fit","2≤products≤4 & aum>₹50L",0, fee))

    # --- campaigns (central office, shared) ---
    camps = [
        ("CMP1","Sleeping Affluent → PMS","High-balance, deposit-only clients. Pre-approved scripts.","Open list"),
        ("CMP2","Bharat Bond Tranche IV","Tax-efficient debt for conservative HNIs. Closes in 9 days.","View matches"),
        ("CMP3","Next-Gen Onboarding","Engage children of top-decile clients ahead of transfer.","Start"),
    ]
    for cm in camps: cur.execute("INSERT INTO campaigns VALUES(?,?,?,?)", cm)
    for (eid, un, nm, tier) in rms:
        for (cmid, *_ ) in camps:
            cur.execute("INSERT INTO campaign_assignment VALUES(?,?,?)",
                        (eid, cmid, random.randint(4, 26)))

    c.commit()
    # quick summary
    nC = cur.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
    nL = cur.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    print(f"DB built: 10 RMs, 2 managers, {nC} clients, {nL} derived leads -> {DB}")
    c.close()

if __name__ == "__main__":
    build()
