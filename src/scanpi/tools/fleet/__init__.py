"""Fleet tool — the cross-node merged op-picture, served INSIDE the main ScanPi UI
at /tools/fleet/ so phones use ONE front door (:8090). This absorbs the old
standalone :8095 page.

Design: a thin DISPLAY layer over ~/scanpi/merge.db, which the `scanpi-merge`
backend service keeps populating (the cross-node poller, the MQTT alert consumer,
and the /transcribe whisper-offload target all stay in that service). The Fleet
tool only READS that db and serves the page + filters + audio proxy. Phones reach
everything from :8090; :8095 becomes backend-only.

Ported from CarPi/build/revear/scanpi_merge.py (query_calls dedup, town/talkgroup
filters, the server-side audio proxy). Mobile restyle + node checkboxes + the
shared player engine land in follow-up steps per the redesign plan.
"""
from __future__ import annotations

import sqlite3
import time
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .. import Tool, ToolStatus


# ----------------------------------------------------------------- db helpers

def _connect(db_path: Path):
    c = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _parse_since(v):
    if not v:
        return 21600.0
    v = str(v).strip().lower()
    u = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if v.isdigit():
        return float(v)
    try:
        return float(v[:-1]) * u.get(v[-1], 1)
    except Exception:
        return 21600.0


def _load_tg_map(op25_db: Path):
    """Authoritative tgid -> canonical name from the LOCAL op25 db, so the Fleet
    view shows ONE consistent name per talkgroup regardless of which node's row
    won dedup (nodes' alias files drift: 'GFA Ops 1' vs 'Groton Fire Ops 1')."""
    if not op25_db.exists():
        return {}
    try:
        c = _connect(op25_db)
        m = {int(r["tgid"]): r["tg_name"] for r in c.execute(
            "SELECT tgid, tg_name FROM p25_calls WHERE tg_name IS NOT NULL "
            "AND tg_name != '' GROUP BY tgid")}
        c.close()
        return m
    except Exception:
        return {}


def _query_calls(db_path, node="all", town="all", category="all", q=None,
                 since="6h", dedup=True, limit=300, tg="all"):
    """Cross-node call query with the same dedup the merge hub used: collapse a
    trunked call heard by multiple nodes into one row (best transcript wins),
    remembering who else heard it."""
    if not db_path.exists():
        return []
    cutoff = time.time() - _parse_since(since)
    where = ["ts >= ?"]
    args = [cutoff]
    # node may be a CSV list (the node checkboxes) or "all"
    if node and node != "all":
        nodes = [n.strip() for n in node.split(",") if n.strip()]
        if nodes:
            where.append("node IN (%s)" % ",".join("?" * len(nodes)))
            args += nodes
    if town and town != "all":
        where.append("town = ?"); args.append(town)
    if category and category != "all":
        where.append("category = ?"); args.append(category)
    if tg and tg != "all":
        where.append("(CAST(tgid AS TEXT) = ? OR channel_or_tg = ?)"); args += [tg, tg]
    if q:
        where.append("(channel_or_tg LIKE ? OR transcript LIKE ?)"); args += [f"%{q}%", f"%{q}%"]
    c = _connect(db_path)
    rows = [dict(r) for r in c.execute(
        f"SELECT * FROM calls WHERE {' AND '.join(where)} ORDER BY ts DESC LIMIT ?",
        args + [limit * (3 if dedup else 1)]).fetchall()]
    c.close()
    if not dedup:
        return rows[:limit]
    best = {}
    for r in rows:
        gk = r.get("group_key")
        cur = best.get(gk)
        score = len(r.get("transcript") or "")
        if cur is None or score > cur["_score"]:
            heard = set(cur["_heard"]) if cur else set()
            heard.add(r["node"])
            r["_score"] = score; r["_heard"] = heard
            best[gk] = r
        else:
            cur["_heard"].add(r["node"])
    out = sorted(best.values(), key=lambda r: r["ts"] or 0, reverse=True)[:limit]
    for r in out:
        r["heard_by"] = sorted(r.pop("_heard")); r.pop("_score", None)
    return out


# ----------------------------------------------------------------- page

PAGE = """<!DOCTYPE html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>FLEET</title><style>
:root{--g:#33ff66;--gd:#1a8a3a;--a:#ffb000;--bg:#0a0f0a;--pan:#0d160d;--r:#ff4040}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--g);font:13px/1.4 'Courier New',monospace}
.bar{padding:8px 10px;border-bottom:1px solid var(--gd);display:flex;gap:8px;flex-wrap:wrap;
align-items:center;position:sticky;top:0;background:var(--bg);z-index:5}
select,input{background:#000;color:var(--g);border:1px solid var(--gd);padding:6px 7px;
font:14px 'Courier New',monospace;border-radius:4px;min-height:40px}
input[type=text]{flex:1;min-width:120px}
.meta{color:var(--gd);font-size:11px;margin-left:auto}
main{padding:6px 10px 90px}
.call{border:1px solid var(--gd);border-radius:5px;padding:7px 9px;margin:6px 0;background:var(--pan);
display:flex;gap:9px;align-items:flex-start}
.call.alert{border-color:var(--r);box-shadow:0 0 8px rgba(255,64,64,.3)}
.play{background:#000;color:var(--a);border:1px solid var(--a);border-radius:50%;width:34px;height:34px;
font-size:14px;cursor:pointer;flex:0 0 auto;line-height:1}.play:active{background:var(--a);color:#000}
.body{flex:1;min-width:0}
.row1{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.tg{color:var(--a);font-weight:bold}.cat{color:var(--gd);text-transform:uppercase;font-size:10px;
border:1px solid var(--gd);padding:0 4px;border-radius:2px}
.town{color:#66ccff;font-size:11px}.node{color:var(--gd);font-size:10px}
.ago{color:var(--gd);font-size:11px;margin-left:auto}
.tx{margin-top:3px;color:#cfe}.tx.none{color:var(--gd);font-style:italic}
.akind{color:var(--r);font-weight:bold;text-transform:uppercase;font-size:11px}
.heard{color:var(--gd);font-size:10px}
</style></head><body>
<div class=bar>
 <select id=node><option value=all>all nodes</option></select>
 <select id=town><option value=all>all towns</option></select>
 <select id=tg><option value=all>all talkgroups</option></select>
 <select id=category><option value=all>all types</option></select>
 <select id=since><option value=1h>1h</option><option value=6h selected>6h</option>
   <option value=24h>24h</option></select>
 <input type=text id=q placeholder="search (optional)">
 <span class=meta id=meta>-</span>
</div>
<main id=list>loading...</main>
<script>
const $=id=>document.getElementById(id);
function ago(ts){if(!ts)return'';let s=Date.now()/1000-ts;
 if(s<60)return Math.floor(s)+'s';if(s<3600)return Math.floor(s/60)+'m';
 if(s<86400)return Math.floor(s/3600)+'h';return Math.floor(s/86400)+'d';}
function esc(s){return(s||'').replace(/[<>&]/g,c=>({'<':'&lt;','>':'&gt;','&':'&amp;'}[c]));}
function fill(sel,vals,allLabel){let cur=sel.value;
 sel.innerHTML='<option value=all>'+allLabel+'</option>'+vals.map(v=>'<option>'+esc(v)+'</option>').join('');sel.value=cur;}
function fillKV(sel,items,allLabel){let cur=sel.value;
 sel.innerHTML='<option value=all>'+allLabel+'</option>'+items.map(t=>'<option value="'+esc(t.value)+'">'+esc(t.label)+'</option>').join('');sel.value=cur;}
async function loadFilters(){let f=await(await fetch('api/filters')).json();
 fill($('node'),f.nodes,'all nodes');fill($('town'),f.towns,'all towns');
 fill($('category'),f.categories,'all types');fillKV($('tg'),f.talkgroups||[],'all talkgroups');}
let _audio=new Audio();
function playAudio(uid,btn){_audio.pause();_audio=new Audio('api/audio?uid='+encodeURIComponent(uid));
 btn.textContent='||';_audio.onended=()=>btn.textContent='▶';_audio.onerror=()=>btn.textContent='x';
 _audio.play().catch(()=>btn.textContent='x');}
async function load(){
 let p=new URLSearchParams({node:$('node').value,town:$('town').value,tg:$('tg').value,
  category:$('category').value,q:$('q').value,since:$('since').value});
 let d=await(await fetch('api/calls?'+p)).json();
 $('meta').textContent=d.calls.length+' calls';
 $('list').innerHTML=d.calls.map(c=>{
  let cls='call'+(c.alert_kind?' alert':'');
  let play=c.clip_url?'<button class=play onclick="playAudio(\\''+encodeURIComponent(c.uid)+'\\',this)">▶</button>':'';
  let heard=(c.heard_by&&c.heard_by.length>1)?'<span class=heard>+'+(c.heard_by.length-1)+'</span>':'';
  return '<div class="'+cls+'">'+play+'<div class=body><div class=row1>'+
   '<span class=tg>'+esc(c.channel_or_tg||'?')+'</span>'+
   (c.category?'<span class=cat>'+esc(c.category)+'</span>':'')+
   (c.town?'<span class=town>'+esc(c.town)+'</span>':'')+
   (c.alert_kind?'<span class=akind>! '+esc(c.alert_kind)+'</span>':'')+
   '<span class=node>'+esc(c.node)+'</span>'+heard+'<span class=ago>'+ago(c.ts)+'</span></div>'+
   '<div class="tx'+(c.transcript?'':' none')+'">'+(esc(c.transcript)||'(no transcript)')+'</div></div></div>';
 }).join('')||'<div style="color:var(--gd)">no calls in window</div>';
}
['node','town','tg','category','since'].forEach(id=>$(id).onchange=load);
$('q').oninput=()=>{clearTimeout(window._t);window._t=setTimeout(load,400);};
loadFilters();load();setInterval(()=>{if(_audio.paused)load();},5000);setInterval(loadFilters,60000);
</script></body></html>"""


# ----------------------------------------------------------------- tool

class FleetTool(Tool):
    id = "fleet"
    name = "Fleet"
    description = "Cross-node merged op-picture — all nodes, town/talkgroup filters, audio"
    needs_sdr = False

    def __init__(self, config: dict | None = None):
        super().__init__(config)
        data_dir = Path(self.config.get("data_dir", Path.home() / "scanpi"))
        self.db_path = data_dir / "merge.db"
        self._op25_db = data_dir / "op25.db"
        self._tg_cache = {"map": {}, "ts": 0.0}
        self._running = False
        self._router = self._build_router()

    def _tg_map(self):
        """Cached authoritative tgid->name map (refreshed every 5 min)."""
        now = time.time()
        if now - self._tg_cache["ts"] > 300 or not self._tg_cache["map"]:
            m = _load_tg_map(self._op25_db)
            if m:
                self._tg_cache = {"map": m, "ts": now}
            else:
                self._tg_cache["ts"] = now
        return self._tg_cache["map"]

    # lifecycle — the heavy lifting (poll/alerts/transcribe) is the scanpi-merge
    # backend service; the tool is a read-only display over its db.
    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def _stats(self):
        if not self.db_path.exists():
            return 0, None
        try:
            c = _connect(self.db_path)
            n = c.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
            last = c.execute("SELECT MAX(ts) FROM calls").fetchone()[0]
            c.close()
            return n, last
        except Exception:
            return 0, None

    def status(self) -> ToolStatus:
        n, last = self._stats()
        ok = self.db_path.exists()
        return ToolStatus(
            running=self._running, healthy=ok, last_activity_ts=last,
            message=(f"{n} calls merged across fleet" if ok else "merge.db not found (scanpi-merge backend down?)"),
            extra={"calls": n},
        )

    def summary(self) -> dict:
        n, last = self._stats()
        return {"running": self._running, "total_24h": n, "last_activity_ts": last}

    def page_html(self) -> str | None:
        return PAGE

    def api_router(self):
        return self._router

    def _build_router(self):
        r = APIRouter()
        dbp = lambda: self.db_path

        @r.get("/filters")
        def filters():
            if not dbp().exists():
                return {"nodes": [], "towns": [], "categories": [], "talkgroups": []}
            c = _connect(dbp())
            nodes = [x[0] for x in c.execute("SELECT DISTINCT node FROM calls ORDER BY 1")]
            towns = [x[0] for x in c.execute("SELECT DISTINCT town FROM calls WHERE town IS NOT NULL ORDER BY 1")]
            cats = [x[0] for x in c.execute("SELECT DISTINCT category FROM calls WHERE category IS NOT NULL ORDER BY 1")]
            tgmap = self._tg_map()
            tg_seen = {}
            for row in c.execute("SELECT DISTINCT tgid, channel_or_tg FROM calls"):
                if row["tgid"] is not None:
                    tgid = int(row["tgid"])
                    tg_seen[tgid] = tgmap.get(tgid) or row["channel_or_tg"] or str(tgid)
                elif row["channel_or_tg"]:
                    name = row["channel_or_tg"]
                    tg_seen[name] = (f"GMRS ch {name}" if name.isdigit() else name)
            c.close()
            tgs = sorted(({"value": str(k), "label": str(v)} for k, v in tg_seen.items()),
                         key=lambda x: x["label"].lower())
            return {"nodes": nodes, "towns": towns, "categories": cats, "talkgroups": tgs}

        @r.get("/calls")
        def calls(node: str = "all", town: str = "all", category: str = "all",
                  q: str = "", since: str = "6h", dedup: int = 1, limit: int = 300,
                  tg: str = "all"):
            rows = _query_calls(dbp(), node, town, category, q or None,
                                since, bool(dedup), limit, tg)
            tgmap = self._tg_map()
            for x in rows:  # one consistent name per talkgroup, fleet-wide
                if x.get("tgid") is not None and tgmap.get(int(x["tgid"])):
                    x["channel_or_tg"] = tgmap[int(x["tgid"])]
            return {"calls": rows}

        @r.get("/audio")
        def audio(uid: str):
            if not dbp().exists():
                return JSONResponse({"error": "no merge db"}, status_code=404)
            c = _connect(dbp())
            row = c.execute("SELECT clip_url FROM calls WHERE uid=?", (uid,)).fetchone()
            c.close()
            url = row["clip_url"] if row else None
            if not url:
                return JSONResponse({"error": "no clip for this call"}, status_code=404)
            try:
                upstream = urllib.request.urlopen(url, timeout=8)
            except Exception:
                return JSONResponse({"error": "clip no longer available"}, status_code=404)

            def gen():
                try:
                    while True:
                        chunk = upstream.read(65536)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    upstream.close()
            return StreamingResponse(gen(), media_type="audio/wav",
                                     headers={"Cache-Control": "no-store"})

        return r
