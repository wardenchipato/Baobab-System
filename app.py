import json, math, sqlite3, itertools, hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse
from collections import defaultdict
from datetime import datetime
MIN_TARGET=3300; MAX_DECKLE=3450; DB="baobab.db"
VALID_GRADES={"fluting":"Fluting","testliner":"Testliner","baowhite":"BaoWhite","bao-white":"BaoWhite","bao white":"BaoWhite"}
def div3(x): return math.floor(float(x or 0)/3)*3
def ceil3(x): return math.ceil(float(x or 0)/3)*3
def num(v):
    if v is None: return 0
    if isinstance(v,(int,float)): return float(v)
    if isinstance(v,str):
        v=v.strip()
        if v in ('-',''): return 0
        try: return float(v.replace(',',''))
        except: return 0
    return 0
def norm_grade(v):
    s=str(v or "").strip(); return VALID_GRADES.get(s.lower(),s)
def is_valid_grade(v): return str(v or "").strip().lower() in VALID_GRADES
def norm_customer(v):
    s=" ".join(str(v or "").strip().upper().split())
    return {"C-ZIM":"CZIM","C ZIM":"CZIM","K-DAVIE":"KDAVIE","K.DAVIE":"KDAVIE","MASTER BOX":"MASTERBOX","SIMBA PRO PACKERS":"SIMBA"}.get(s,s)
def content_hash(data): return hashlib.sha256(json.dumps(data,sort_keys=True,default=str).encode()).hexdigest()
orders=[]; patterns={}; next_id=1; upload_info={"time":"","rows":0,"tonnage":0,"stored":0}
upload_hashes={"order_status":[],"patterns":[]}
COLS=["id","customer","grade","gsm","width","tonnage","ordered_tonnage","order_qty","dispatched","balance","in_stock","order_status","sheet","priority","due","source","desired","released_at","remarks"]
def db():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA foreign_keys=ON"); return c
def init_db():
    c=db(); c.executescript("""
    CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY,customer TEXT,grade TEXT,gsm INTEGER,width INTEGER,tonnage REAL,ordered_tonnage REAL,order_qty REAL,dispatched REAL,balance REAL,in_stock REAL,order_status TEXT,sheet TEXT,priority INTEGER,due TEXT,source TEXT,desired INTEGER,released_at TEXT,remarks TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,action TEXT,details TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS patterns(pattern_key TEXT PRIMARY KEY,grade TEXT,gsm INTEGER,widths TEXT,deckle INTEGER,trim INTEGER,times_seen INTEGER,pattern_trust REAL,source TEXT,updated_at TEXT);
    CREATE INDEX IF NOT EXISTS idx_orders_gsm ON orders(gsm,grade);""")
    cols=[r[1] for r in c.execute("PRAGMA table_info(orders)")]
    if "remarks" not in cols: c.execute("ALTER TABLE orders ADD COLUMN remarks TEXT DEFAULT ''")
    c.commit(); c.close()
def pattern_key(grade,gsm,widths): return f"{grade}|{gsm}|{'+'.join(str(w) for w in sorted(widths,reverse=True))}"
def load_state():
    global orders,patterns,next_id,upload_info,upload_hashes
    init_db(); c=db(); orders=[dict(r) for r in c.execute("SELECT * FROM orders ORDER BY id")]
    for o in orders:
        o["desired"]=bool(o["desired"]); o["customer"]=norm_customer(o["customer"]); o["grade"]=norm_grade(o["grade"]); o["remarks"]=o.get("remarks") or ""
    patterns={r["pattern_key"]:dict(r) for r in c.execute("SELECT * FROM patterns")}
    next_id=max([o["id"] for o in orders],default=0)+1
    r=c.execute("SELECT value FROM meta WHERE key='upload_info'").fetchone()
    if r: upload_info=json.loads(r["value"])
    r=c.execute("SELECT value FROM meta WHERE key='upload_hashes'").fetchone()
    if r: upload_hashes=json.loads(r["value"])
    c.close(); print(f"Loaded {len(orders)} orders, {len(patterns)} patterns from {DB}")
def save_hashes():
    c=db(); c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('upload_hashes',?)",(json.dumps(upload_hashes),)); c.commit(); c.close()
def save_state(action="save"):
    c=db()
    try:
        c.execute("BEGIN"); c.execute("DELETE FROM orders")
        c.executemany(f"INSERT INTO orders({','.join(COLS)}) VALUES ({','.join('?'*len(COLS))})",[tuple(int(o[k]) if k=="desired" else o.get(k,"") for k in COLS) for o in orders])
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('upload_info',?)",(json.dumps(upload_info),))
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('upload_hashes',?)",(json.dumps(upload_hashes),))
        c.execute("INSERT INTO events(action,details,created_at) VALUES(?,?,?)",(action,f"{len(orders)} orders",datetime.now().strftime("%Y-%m-%d %H:%M:%S"))); c.commit()
    except Exception:
        c.rollback(); raise
    finally: c.close()
def validate_card(grade_raw,gsm,widths,customer_raw=""):
    flags=[]; deckle=sum(widths)
    if not widths or any(w<=0 for w in widths): flags.append("R03 WIDTH_MISSING_OR_ZERO")
    if deckle>MAX_DECKLE: flags.append(f"R01 OVER_DECKLE {deckle}>{MAX_DECKLE}")
    if deckle<MIN_TARGET: flags.append(f"R02 UNDER_TARGET {deckle}<{MIN_TARGET}")
    if not is_valid_grade(grade_raw): flags.append(f"R07 UNKNOWN_GRADE '{grade_raw}'")
    if not gsm: flags.append("R05 GSM_MISSING")
    if customer_raw and norm_customer(customer_raw)!=str(customer_raw).strip().upper(): flags.append(f"R08 CUSTOMER_SPELLING '{customer_raw}'")
    trim=70 if deckle+70<=3500 else 50
    return flags,deckle,trim
def learn_pattern(grade_raw,gsm,widths,customer_raw=""):
    flags,deckle,trim=validate_card(grade_raw,gsm,widths,customer_raw)
    if flags: return {"learned":False,"flags":flags,"widths":widths}
    grade=norm_grade(grade_raw); key=pattern_key(grade,gsm,widths)
    p=patterns.get(key,{"pattern_key":key,"grade":grade,"gsm":gsm,"widths":"+ ".join(str(w) for w in sorted(widths,reverse=True)),"deckle":deckle,"trim":trim,"times_seen":0,"pattern_trust":0,"source":"REAL_CARD"})
    p["times_seen"]+=1; p["pattern_trust"]=round(min(100,40+p["times_seen"]*10+(10 if trim==70 else 0)),1); patterns[key]=p
    c=db(); c.execute("INSERT OR REPLACE INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?)",(key,grade,gsm,p["widths"],deckle,trim,p["times_seen"],p["pattern_trust"],"REAL_CARD",datetime.now().strftime("%Y-%m-%d %H:%M:%S"))); c.commit(); c.close()
    return {"learned":True,"flags":[],"pattern":p}
def add_order(c,g,gsm,w,ton,prio=99,due="",source="ORDER_STATUS",desired=False,order_qty=0,dispatched=0,balance=0,in_stock=0,order_status="",sheet="",remarks=""):
    global next_id
    orders.append({"id":next_id,"customer":norm_customer(c),"grade":norm_grade(g),"gsm":gsm,"width":w,"tonnage":float(ton),"ordered_tonnage":float(ton),"order_qty":float(order_qty),"dispatched":float(dispatched),"balance":float(balance),"in_stock":float(in_stock),"order_status":order_status,"sheet":sheet,"priority":int(prio),"due":str(due or ""),"source":source,"desired":bool(desired),"released_at":"","remarks":str(remarks or "").strip()}); next_id+=1
def parse_sheets(sheets):
    skip={"outstanding orders","baowhite outstanding"}; out=[]
    for sh in sheets:
        sname=str(sh.get("name") or "").strip()
        if sname.lower() in skip: continue
        cur=""
        for idx,row0 in enumerate(sh.get("rows") or []):
            row=list(row0)+[None]*max(0,14-len(row0))
            if idx<4: continue
            if row[0] and str(row[0]).strip() and str(row[0]).strip().lower() not in ("customer name","remarks:"): cur=str(row[0]).strip()
            if row[2] is None or row[4] is None: continue
            typ=str(row[2]).strip()
            if typ.lower() in ("type","","none"): continue
            try: width=int(float(row[4])); gsm=int(float(row[3]))
            except: continue
            remarks=""
            for v in row[11:14]:
                s=str(v or "").strip()
                if s and s.lower()!="column1" and "to be produced" not in s.lower(): remarks=s; break
            out.append({"customer":norm_customer(cur or sname),"grade":norm_grade(typ),"gsm":gsm,"width":width,"tonnage":num(row[8]),"order_qty":num(row[5]),"dispatched":num(row[6]),"balance":num(row[7]),"in_stock":num(row[9]),"order_status":str(row[10] or "").strip(),"sheet":sname,"remarks":remarks})
    return out
def score_combo(pri,members):
    widths=[m["width"] for m in members]; flags,deckle,trim=validate_card(pri["grade"],pri["gsm"],widths)
    if flags: return None
    p=patterns.get(pattern_key(pri["grade"],pri["gsm"],widths)); seen=p["times_seen"] if p else 0
    score=(MAX_DECKLE-deckle)-min(seen*8,80)-(20 if trim==70 else 0)
    reasons=[f"deckle {deckle}, trim {trim}",f"known pattern, seen {seen}x" if seen else "new pattern, no correct real card refers to it"]
    for m in members[1:]:
        if m.get("desired"): score-=15; reasons.append(f"partner {m['width']} desired today")
        if m.get("in_stock",0)>0: score+=25; reasons.append(f"partner {m['width']} in stock {m['in_stock']}T, penalty")
    return score,deckle,trim,seen,"; ".join(reasons)
def build_plan():
    desired=[o for o in orders if o.get("desired")]
    pool=sorted(desired,key=lambda x:(x["priority"],-x["width"])) if desired else sorted([o for o in orders if o["ordered_tonnage"]>0],key=lambda x:-x["width"])
    remaining={o["id"]:o["ordered_tonnage"] for o in orders}; used=defaultdict(float); plan=[]; no_partner=[]; seen=set()
    for pri in pool:
        while remaining.get(pri["id"],0)>0.01:
            cands=[o for o in orders if o["id"]!=pri["id"] and remaining.get(o["id"],0)>0.01 and o["grade"]==pri["grade"] and o["gsm"]==pri["gsm"]]
            best=None; best_info=None
            for r in (1,2):
                for combo in itertools.combinations(cands,r):
                    info=score_combo(pri,[pri]+list(combo))
                    if info and (best_info is None or info[0]<best_info[0]): best_info=info; best=list(combo)
                if best: break
            if not best:
                if pri["id"] not in seen:
                    why=f"R07 unknown grade '{pri['grade']}'" if not is_valid_grade(pri["grade"]) else "No partner "+str(MIN_TARGET-pri["width"])+"-"+str(MAX_DECKLE-pri["width"])+"mm same "+str(pri["gsm"])+"gsm in Order Status. Below 3300 NO, above 3450 NO."
                    no_partner.append({"id":pri["id"],"customer":pri["customer"],"grade":pri["grade"],"gsm":pri["gsm"],"width":pri["width"],"ordered":round(remaining[pri["id"]],2),"need_min":MIN_TARGET-pri["width"],"need_max":MAX_DECKLE-pri["width"],"priority":pri["priority"],"reason":why}); seen.add(pri["id"])
                break
            members=[pri]+best; score,deckle,trim,seen_count,reasoning=best_info
            total_calc=min(remaining[m["id"]]/(m["width"]/deckle) for m in members); total_rounded=ceil3(total_calc)
            if total_rounded<3: break
            exact=[total_rounded*(m["width"]/deckle) for m in members]
            gets=[div3(x) for x in exact]; rounded_down=gets[:]
            remainder=int(total_rounded-sum(gets))
            order=sorted(range(len(members)),key=lambda i: exact[i]-gets[i],reverse=True)
            kk=0
            while remainder>=3:
                ii=order[kk%len(order)]; gets[ii]+=3; remainder-=3; kk+=1
            member_list=[]
            for idx,(m,g) in enumerate(zip(members,gets)):
                rem_before=remaining[m["id"]]
                theo=round(total_calc*(m["width"]/deckle),2); used[m["id"]]+=theo; remaining[m["id"]]=round(remaining[m["id"]]-theo,2)
                member_list.append({"customer":m["customer"],"width":m["width"],"ordered":m["ordered_tonnage"],"remaining_before":round(rem_before,2),"share_pct":round(m["width"]/deckle*100,2),"exact_share":round(exact[idx],2),"rounded_down":rounded_down[idx],"adjustment":g-rounded_down[idx],"gets":g,"theoretical":theo,"left":round(remaining[m["id"]],2),"id":m["id"],"remarks":m.get("remarks","")})
            cards=math.ceil(total_rounded/6); sheets=math.ceil(cards/5)
            plan.append({"priority":pri["priority"],"grade":pri["grade"],"gsm":pri["gsm"],"product":pri["grade"]+" "+str(pri["gsm"])+"gsm","widths":[m["width"] for m in members],"widths_str":" + ".join(str(m["width"]) for m in members),"deckle":deckle,"deckle_card":deckle+trim,"trim":trim,"tonnage":total_rounded,"rounding_up":round(total_rounded-total_calc,2),"total_calc":round(total_calc,2),"customers_str":"/".join(m["customer"] for m in members),"split_str":"/".join(str(int(g)) for g in gets),"members":member_list,"cards":cards,"sheets":sheets,"pattern_seen":seen_count,"reasoning":reasoning})
            if remaining[pri["id"]]<=0.01: break
    leftover=[{"id":o["id"],"customer":o["customer"],"grade":o["grade"],"gsm":o["gsm"],"width":o["width"],"ordered":o["ordered_tonnage"],"used":round(used.get(o["id"],0),2),"left":round(remaining.get(o["id"],0),2),"priority":o["priority"],"remarks":o.get("remarks","")} for o in orders if o["ordered_tonnage"]>0 and remaining.get(o["id"],0)>0.01]
    return {"plan":plan,"leftover":leftover,"no_partner":no_partner,"total_tonnage":sum(p["tonnage"] for p in plan),"total_cards":sum(p["cards"] for p in plan),"total_sheets":sum(p["sheets"] for p in plan),"leftover_tonnage":round(sum(x["left"] for x in leftover),2),"order_status_total":round(sum(o["ordered_tonnage"] for o in orders if o["ordered_tonnage"]>0),2),"desired_count":len(desired),"patterns_known":len(patterns),"generated_at":datetime.now().strftime("%Y-%m-%d %H:%M:%S"),"upload_info":upload_info}
class H(BaseHTTPRequestHandler):
    def _send(self,data,ctype="application/json"):
        body=data.encode() if isinstance(data,str) else json.dumps(data).encode()
        self.send_response(200); self.send_header("Content-Type",ctype); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        p=urlparse(self.path).path
        if p=="/":
            try: self._send(open("index.html",encoding="utf-8",errors="replace").read(),"text/html")
            except: self._send("<h1>index.html missing</h1>","text/html")
        elif p=="/api/orders": self._send({"orders":orders,"upload_info":upload_info})
        elif p=="/api/report": self._send(build_plan())
        elif p=="/api/patterns":
            ps=sorted(patterns.values(),key=lambda x:-x["times_seen"]); by_grade={}; by_gsm={}; trim70=0; trim50=0
            for x in ps:
                by_grade[x["grade"]]=by_grade.get(x["grade"],0)+x["times_seen"]; by_gsm[str(x["gsm"])]=by_gsm.get(str(x["gsm"]),0)+x["times_seen"]
                if x["trim"]==70: trim70+=x["times_seen"]
                else: trim50+=x["times_seen"]
            total=sum(x["times_seen"] for x in ps)
            self._send({"patterns":ps,"metrics":{"known_patterns":len(ps),"total_cards_learned":total,"by_grade":by_grade,"by_gsm":by_gsm,"trim70":trim70,"trim50":trim50,"avg_deckle":round(sum(x["deckle"]*x["times_seen"] for x in ps)/max(1,total),1),"top_patterns":ps[:10]}})
        elif p=="/api/customers":
            pc=defaultdict(lambda:{"rows":0,"rows_to_produce":0,"to_produce":0,"order":0})
            for o in orders:
                pc[o["customer"]]["rows"]+=1
                if o["ordered_tonnage"]>0: pc[o["customer"]]["rows_to_produce"]+=1
                pc[o["customer"]]["to_produce"]+=o["ordered_tonnage"]; pc[o["customer"]]["order"]+=o.get("order_qty",0)
            self._send({"customers":[{"customer":k,"rows":v["rows"],"rows_to_produce":v["rows_to_produce"],"to_produce":round(v["to_produce"],2),"order":round(v["order"],2)} for k,v in sorted(pc.items())]})
        else: self._send({"error":"not found"})
    def do_POST(self):
        global orders,upload_info
        try:
            p=urlparse(self.path).path; length=int(self.headers.get("Content-Length") or 0)
            o=json.loads((self.rfile.read(length) if length else b"{}").decode() or "{}")
            if p=="/api/orders": add_order(str(o.get("customer") or "CUSTOMER"),str(o.get("grade") or "Fluting"),int(o.get("gsm") or 120),int(o.get("width") or 0),float(o.get("tonnage") or 0),int(o.get("priority") or 1),str(o.get("due") or ""),"MANUAL",True,remarks=str(o.get("remarks") or ""))
            elif p=="/api/upload_patterns":
                h=content_hash(o.get("rows") or [])
                if h in upload_hashes["patterns"]:
                    self._send({"ok":False,"duplicate":True,"error":"DUPLICATE FILE: This reel cards file was already uploaded. Nothing was learned again.","patterns_known":len(patterns)}); return
                learned=0; rejected=[]
                for r in o.get("rows") or []:
                    widths=[]; raw=str(r.get("widths") or "").replace("+"," ").replace("/"," ").replace(","," ")
                    for w in raw.split():
                        try: widths.append(int(float(w)))
                        except: pass
                    if not widths:
                        for k in ("width1","width2","width3"):
                            if r.get(k):
                                try: widths.append(int(float(r[k])))
                                except: pass
                    try: gsm=int(float(r.get("gsm") or 0))
                    except: gsm=0
                    res=learn_pattern(str(r.get("grade") or ""),gsm,widths,str(r.get("customer") or ""))
                    if res["learned"]: learned+=1
                    else: rejected.append({"grade":r.get("grade"),"gsm":gsm,"widths":widths,"flags":res["flags"]})
                upload_hashes["patterns"].append(h); save_hashes()
                self._send({"ok":True,"learned":learned,"rejected":rejected,"patterns_known":len(patterns)}); return
            elif p=="/api/upload_orders":
                h=content_hash(o.get("sheets") or [])
                if h in upload_hashes["order_status"]:
                    self._send({"ok":False,"duplicate":True,"error":"DUPLICATE FILE: This Order Status file was already uploaded. Nothing was changed.","upload_info":upload_info}); return
                if o.get("replace",True): orders[:]=[x for x in orders if x.get("source")!="ORDER_STATUS"]
                ns=parse_sheets(o.get("sheets") or [])
                for n in ns: add_order(n["customer"],n["grade"],n["gsm"],n["width"],n["tonnage"],99,"","ORDER_STATUS",False,n["order_qty"],n["dispatched"],n["balance"],n["in_stock"],n["order_status"],n["sheet"],n["remarks"])
                upload_info={"time":datetime.now().strftime("%Y-%m-%d %H:%M:%S"),"rows":len([x for x in ns if x["tonnage"]>0]),"tonnage":round(sum(x["tonnage"] for x in ns if x["tonnage"]>0),2),"stored":len(ns)}
                upload_hashes["order_status"].append(h); save_state("upload_orders")
                self._send({"ok":True,"added":upload_info["rows"],"total_stored":len(ns),"upload_info":upload_info}); return
            elif p=="/api/orders/toggle_desired":
                for x in orders:
                    if x["id"]==o.get("id"): x["desired"]=not x.get("desired"); x["released_at"]=datetime.now().strftime("%H:%M:%S") if x["desired"] else ""
            elif p=="/api/orders/set_priority":
                for x in orders:
                    if x["id"]==o.get("id"): x["priority"]=int(o.get("priority") or 99)
            elif p=="/api/orders/clear_desired":
                for x in orders: x["desired"]=False; x["released_at"]=""
            elif p=="/api/orders/delete": orders[:]=[x for x in orders if x["id"]!=o.get("id")]
            elif p=="/api/orders/clear": orders.clear()
            save_state(p); self._send({"ok":True})
        except Exception as e:
            print("POST ERROR:",e); self._send({"ok":False,"error":str(e)})
    def log_message(self,*a): print(*a)
load_state(); print("Baobab Running on http://localhost:8000"); HTTPServer(("0.0.0.0",8000),H).serve_forever()