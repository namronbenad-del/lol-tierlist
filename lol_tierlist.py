#!/usr/bin/env python3
"""
LoL Tier-Liste (S–D pro Lane) aus offiziellen Riot-API-Daten.

Ablauf:
  1. Holt die Spieler aus Challenger/Grandmaster/Master (Solo/Duo) deiner Region.
  2. Lädt deren aktuelle Ranked-Matches (Match-V5) und speichert sie lokal (SQLite).
     Jeder Lauf sammelt weitere Matches dazu – die Statistik wird mit der Zeit genauer.
  3. Berechnet pro Lane Winrate, Pickrate, Banrate und daraus S/A/B/C/D-Tiers.
  4. Schreibt tierlist.html und öffnet sie im Browser.

Nur Python-Standardbibliothek, keine Installation nötig (Python 3.9+).

Beispiele:
  python lol_tierlist.py                     # 300 neue Matches sammeln + anzeigen
  python lol_tierlist.py --matches 800       # mehr sammeln
  python lol_tierlist.py --render-only       # nur HTML aus vorhandenen Daten bauen
  python lol_tierlist.py --loop 5            # dauerhaft weitersammeln, Seite aktualisiert sich
  python lol_tierlist.py --regions euw1,kr   # mehrere Regionen
"""

import argparse
import json
import math
import os
import random
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import deque, defaultdict
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "lol_data.sqlite"
HTML_PATH = BASE_DIR / "tierlist.html"

DDRAGON = "https://ddragon.leagueoflegends.com"
QUEUE_ID = 420  # Ranked Solo/Duo

REGION_ROUTING = {
    "euw1": "europe", "eun1": "europe", "tr1": "europe", "ru": "europe", "me1": "europe",
    "na1": "americas", "br1": "americas", "la1": "americas", "la2": "americas",
    "kr": "asia", "jp1": "asia",
    "oc1": "sea", "ph2": "sea", "sg2": "sea", "th2": "sea", "tw2": "sea", "vn2": "sea",
}

ELO_ENDPOINTS = {
    "challenger": "challengerleagues",
    "grandmaster": "grandmasterleagues",
    "master": "masterleagues",
}

LANES = [("TOP", "Top"), ("JUNGLE", "Jungle"), ("MIDDLE", "Mid"),
         ("BOTTOM", "ADC"), ("UTILITY", "Support")]

# Anteil der Champions pro Tier (von oben nach unten), je Lane
TIER_SPLIT = [("S", 0.10), ("A", 0.20), ("B", 0.35), ("C", 0.20), ("D", 0.15)]


# ---------------------------------------------------------------- Konfiguration

def load_config():
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def get_api_key(cfg, force_new=False):
    key = None if force_new else (os.environ.get("RIOT_API_KEY") or cfg.get("api_key"))
    if not key:
        print("\nRiot-API-Key benötigt (kostenlos unter https://developer.riotgames.com,")
        print("einloggen -> 'Development API Key' kopieren, gilt 24 h).")
        key = input("API-Key einfügen: ").strip()
        if not key:
            sys.exit("Kein Key angegeben – Abbruch.")
        cfg["api_key"] = key
        save_config(cfg)
    return key


# ---------------------------------------------------------------- HTTP / Rate-Limit

class RateLimiter:
    """Sliding-Window-Limiter, z. B. [(20, 1), (100, 120)] für Development-Keys."""

    def __init__(self, limits):
        self.limits = [(n, w, deque()) for n, w in limits]

    def wait(self):
        while True:
            now = time.monotonic()
            sleep_for = 0.0
            for n, w, q in self.limits:
                while q and now - q[0] >= w:
                    q.popleft()
                if len(q) >= n:
                    sleep_for = max(sleep_for, w - (now - q[0]) + 0.05)
            if sleep_for <= 0:
                for _, _, q in self.limits:
                    q.append(now)
                return
            time.sleep(sleep_for)


class KeyExpired(Exception):
    pass


class RiotClient:
    def __init__(self, api_key, limits):
        self.api_key = api_key
        self.limits = limits
        self.limiters = {}  # Riot-Limits gelten pro Routing-Host
        self.calls = 0

    def get(self, host, path, params=None, retries=4):
        limiter = self.limiters.setdefault(host, RateLimiter(self.limits))
        url = f"https://{host}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(retries + 1):
            limiter.wait()
            req = urllib.request.Request(url, headers={
                "X-Riot-Token": self.api_key, "User-Agent": "lol-tierlist/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    self.calls += 1
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise KeyExpired()
                if e.code == 404:
                    return None
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", "10") or 10)
                    print(f"  Rate-Limit erreicht – warte {wait} s …")
                    time.sleep(wait + 1)
                    continue
                if 500 <= e.code < 600 and attempt < retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt < retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        return None


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "lol-tierlist/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- Data Dragon

def load_ddragon():
    versions = http_json(f"{DDRAGON}/api/versions.json")
    version = versions[0]
    data = http_json(f"{DDRAGON}/cdn/{version}/data/de_DE/champion.json")["data"]
    champs = {}
    for c in data.values():
        champs[int(c["key"])] = {"name": c["name"], "id": c["id"],
                                 "img": f"{DDRAGON}/cdn/{version}/img/champion/{c['image']['full']}"}
    return version, champs


def patch_of(version_string):
    parts = (version_string or "").split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else ""


# ---------------------------------------------------------------- Datenbank

def open_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS matches (
            match_id TEXT PRIMARY KEY, region TEXT, patch TEXT,
            game_start INTEGER, valid INTEGER);
        CREATE TABLE IF NOT EXISTS picks (
            match_id TEXT, champ_id INTEGER, position TEXT, win INTEGER);
        CREATE TABLE IF NOT EXISTS bans (match_id TEXT, champ_id INTEGER);
        CREATE TABLE IF NOT EXISTS players (
            puuid TEXT PRIMARY KEY, region TEXT, last_fetched INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_picks_match ON picks(match_id);
        CREATE INDEX IF NOT EXISTS idx_bans_match ON bans(match_id);
        CREATE INDEX IF NOT EXISTS idx_matches_patch ON matches(patch);
    """)
    return db


def store_match(db, region, match):
    info = match.get("info") or {}
    mid = match.get("metadata", {}).get("matchId")
    if not mid:
        return False
    participants = info.get("participants") or []
    valid = (info.get("queueId") == QUEUE_ID
             and (info.get("gameDuration") or 0) >= 300
             and len(participants) == 10
             and not any(p.get("gameEndedInEarlySurrender") for p in participants)
             and all(p.get("teamPosition") for p in participants))
    db.execute("INSERT OR IGNORE INTO matches VALUES (?,?,?,?,?)",
               (mid, region, patch_of(info.get("gameVersion")),
                info.get("gameStartTimestamp"), 1 if valid else 0))
    if valid:
        db.executemany("INSERT INTO picks VALUES (?,?,?,?)", [
            (mid, p["championId"], p["teamPosition"], 1 if p.get("win") else 0)
            for p in participants])
        bans = {b["championId"] for t in info.get("teams", [])
                for b in t.get("bans", []) if b.get("championId", -1) > 0}
        db.executemany("INSERT INTO bans VALUES (?,?)", [(mid, c) for c in bans])
    return valid


# ---------------------------------------------------------------- Sammeln

def refresh_players(client, db, region, elos):
    host = f"{region}.api.riotgames.com"
    found = 0
    for elo in elos:
        data = client.get(host, f"/lol/league/v4/{ELO_ENDPOINTS[elo]}/by-queue/RANKED_SOLO_5x5")
        for e in (data or {}).get("entries", []):
            puuid = e.get("puuid")
            if puuid:
                db.execute("INSERT OR IGNORE INTO players(puuid, region) VALUES (?,?)",
                           (puuid, region))
                found += 1
    db.commit()
    print(f"  {region}: {found} Spieler in {', '.join(elos)}")


def collect(client, db, regions, elos, target, days):
    for region in regions:
        refresh_players(client, db, region, elos)

    start_time = int(time.time()) - days * 86400
    new_valid = 0
    t0 = time.time()
    players = db.execute(
        "SELECT puuid, region FROM players WHERE region IN (%s) ORDER BY last_fetched, RANDOM()"
        % ",".join("?" * len(regions)), regions).fetchall()

    for puuid, region in players:
        if new_valid >= target:
            break
        routing = REGION_ROUTING[region]
        host = f"{routing}.api.riotgames.com"
        ids = client.get(host, f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
                         {"queue": QUEUE_ID, "type": "ranked", "startTime": start_time,
                          "start": 0, "count": 10}) or []
        db.execute("UPDATE players SET last_fetched=? WHERE puuid=?", (int(time.time()), puuid))
        for mid in ids:
            if new_valid >= target:
                break
            if db.execute("SELECT 1 FROM matches WHERE match_id=?", (mid,)).fetchone():
                continue
            match = client.get(host, f"/lol/match/v5/matches/{mid}")
            if match and store_match(db, region, match):
                new_valid += 1
                if new_valid % 10 == 0:
                    db.commit()
                    rate = new_valid / max(time.time() - t0, 1)
                    eta = (target - new_valid) / rate if rate else 0
                    print(f"  {new_valid}/{target} Matches  (~{eta/60:.0f} Min. übrig)",
                          end="\r", flush=True)
        db.commit()
    print(f"\n  {new_valid} neue Matches gespeichert ({client.calls} API-Aufrufe).")
    if new_valid < target:
        print("  Hinweis: Keine weiteren neuen Matches gefunden – später erneut starten.")
    return new_valid


# ---------------------------------------------------------------- Auswertung

def choose_patches(db, current_patch, min_matches):
    rows = db.execute("SELECT patch, COUNT(*) FROM matches WHERE valid=1 "
                      "GROUP BY patch").fetchall()
    counts = {p: n for p, n in rows if p}
    if not counts:
        return [], 0

    def key(p):
        try:
            return tuple(int(x) for x in p.split("."))
        except ValueError:
            return (0, 0)

    ordered = sorted(counts, key=key, reverse=True)
    # Neuester Patch mit Daten (normalerweise der aktuelle); bei zu wenig Daten
    # wird der vorherige Patch dazugenommen.
    chosen = [current_patch] if current_patch in counts else [ordered[0]]
    total = counts[chosen[0]]
    for p in ordered:
        if total >= min_matches:
            break
        if p not in chosen and key(p) < key(chosen[0]):
            chosen.append(p)
            total += counts[p]
    return chosen, total


def compute_tiers(db, patches, champs, min_games, min_pickrate):
    ph = ",".join("?" * len(patches))
    total = db.execute(f"SELECT COUNT(*) FROM matches WHERE valid=1 AND patch IN ({ph})",
                       patches).fetchone()[0]
    if total == 0:
        return {}, 0
    pick_rows = db.execute(f"""
        SELECT p.champ_id, p.position, COUNT(*), SUM(p.win)
        FROM picks p JOIN matches m ON m.match_id = p.match_id
        WHERE m.valid=1 AND m.patch IN ({ph}) GROUP BY p.champ_id, p.position""",
        patches).fetchall()
    ban_rows = db.execute(f"""
        SELECT b.champ_id, COUNT(*) FROM bans b JOIN matches m ON m.match_id = b.match_id
        WHERE m.valid=1 AND m.patch IN ({ph}) GROUP BY b.champ_id""", patches).fetchall()
    bans = dict(ban_rows)
    champ_games = defaultdict(int)
    for cid, _, games, _ in pick_rows:
        champ_games[cid] += games

    result = {}
    for lane, _ in LANES:
        entries = []
        for cid, pos, games, wins in pick_rows:
            if pos != lane:
                continue
            pickrate = games / total
            if games < min_games or pickrate < min_pickrate:
                continue
            # Bayes-geglättete Winrate: kleine Stichproben werden Richtung 50 % gezogen
            k = 50
            adj_wr = (wins + 0.5 * k) / (games + k)
            banrate = bans.get(cid, 0) / total
            score = ((adj_wr - 0.5) * 100
                     + 1.2 * math.log2(1 + pickrate * 100)
                     + 0.08 * banrate * 100)
            c = champs.get(cid, {"name": f"#{cid}", "id": str(cid), "img": ""})
            entries.append({
                "name": c["name"], "img": c["img"],
                "games": games, "wr": wins / games, "pr": pickrate, "br": banrate,
                "role_share": games / champ_games[cid] if champ_games[cid] else 0,
                "score": round(score, 3),
            })
        entries.sort(key=lambda e: e["score"], reverse=True)
        n = len(entries)
        idx = 0
        cum = 0.0
        for tier, share in TIER_SPLIT:
            cum += share
            end = n if tier == "D" else round(n * cum)
            for e in entries[idx:end]:
                e["tier"] = tier
            idx = end
        result[lane] = entries
    return result, total


# ---------------------------------------------------------------- HTML

def render_html(tiers, meta):
    payload = json.dumps({"tiers": tiers, "meta": meta, "lanes": LANES}, ensure_ascii=False)
    html = HTML_TEMPLATE.replace("/*__DATA__*/null", payload)
    HTML_PATH.write_text(html, encoding="utf-8")
    return HTML_PATH


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LoL Tier-Liste</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--line:#262d36;--text:#e6edf3;--muted:#8b949e;--accent:#c8aa6e;
--S:#ff4e50;--A:#ff9f43;--B:#feca57;--C:#48dbfb;--D:#8395a7}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:18px 24px 8px;display:flex;flex-wrap:wrap;gap:12px 24px;align-items:baseline}
h1{margin:0;font-size:22px;letter-spacing:.5px}
h1 span{color:var(--accent)}
.meta{color:var(--muted);font-size:13px}
.warn{color:var(--A);font-size:13px}
nav{display:flex;gap:6px;padding:8px 24px 0;flex-wrap:wrap;align-items:center}
nav button{background:var(--panel);color:var(--muted);border:1px solid var(--line);border-radius:8px;
padding:8px 16px;font-size:14px;cursor:pointer}
nav button.on{color:var(--text);border-color:var(--accent);background:#1f2630}
nav input{margin-left:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px;
color:var(--text);padding:8px 12px;font-size:14px;min-width:200px}
main{padding:16px 24px 40px}
.row{display:flex;background:var(--panel);border:1px solid var(--line);border-radius:10px;margin-bottom:10px}
.label{width:64px;flex:none;border-radius:9px 0 0 9px;display:flex;align-items:center;justify-content:center;font-size:30px;font-weight:800;color:#111}
.champs{display:flex;flex-wrap:wrap;gap:10px;padding:10px;min-height:92px;align-items:flex-start}
.ch{width:76px;text-align:center;position:relative;cursor:default}
.ch img,.ch .ph{width:56px;height:56px;border-radius:8px;border:2px solid var(--line);display:block;margin:0 auto 3px;background:#222}
.ch .ph{display:flex;align-items:center;justify-content:center;font-weight:700;color:var(--muted)}
.ch .n{font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ch .wr{font-size:11px;color:var(--muted)}
.ch .wr.up{color:#3fb950}.ch .wr.down{color:#f85149}
.ch.dim{opacity:.15}
.tip{display:none;position:absolute;z-index:5;left:50%;top:62px;transform:translateX(-50%);background:#000d;
border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:12px;text-align:left;white-space:nowrap}
.ch:hover .tip{display:block}
.empty{color:var(--muted);padding:12px}
footer{color:var(--muted);font-size:12px;padding:0 24px 24px}
</style></head><body>
<header><h1>LoL <span>Tier-Liste</span></h1><div class="meta" id="meta"></div><div class="warn" id="warn"></div></header>
<nav id="nav"></nav>
<main id="main"></main>
<footer>Daten: offizielle Riot-API (Match-V5), Ranked Solo/Duo. Tier = Anteil innerhalb der Lane nach Score aus
geglätteter Winrate, Pickrate und Banrate. Champions unter Mindest-Pickrate werden ausgeblendet.<br>
Nicht von Riot Games unterstützt oder gesponsert.</footer>
<script>
const D=/*__DATA__*/null;
const TIERS=["S","A","B","C","D"];
let lane=localStorage.getItem("lane")||"TOP",q="";
const pct=x=>(x*100).toFixed(1)+"%";
const m=D.meta;
document.getElementById("meta").textContent=
 `Patch ${m.patches.join(" + ")} · ${m.regions.join(", ").toUpperCase()} · ${m.elo} · ${m.matches.toLocaleString("de-DE")} Matches · Stand ${m.updated}`;
if(m.matches<500)document.getElementById("warn").textContent=
 "Wenig Daten – Tiers sind noch ungenau. Einfach weiter sammeln lassen.";
const nav=document.getElementById("nav");
D.lanes.forEach(([k,l])=>{const b=document.createElement("button");b.textContent=l;b.dataset.k=k;
 b.onclick=()=>{lane=k;try{localStorage.setItem("lane",k)}catch(e){};draw()};nav.appendChild(b)});
const inp=document.createElement("input");inp.placeholder="Champion suchen …";
inp.oninput=()=>{q=inp.value.trim().toLowerCase();draw()};nav.appendChild(inp);
function card(c){
 const d=document.createElement("div");d.className="ch";
 if(q&&!c.name.toLowerCase().includes(q))d.classList.add("dim");
 const ini=c.name.slice(0,2);
 d.innerHTML=(c.img?`<img src="${c.img}" alt="" loading="lazy" onerror="this.outerHTML='<div class=ph>${ini}</div>'">`:`<div class="ph">${ini}</div>`)+
 `<div class="n">${c.name}</div><div class="wr ${c.wr>=.52?"up":c.wr<.48?"down":""}">${pct(c.wr)}</div>`+
 `<div class="tip"><b>${c.name}</b><br>Winrate: ${pct(c.wr)}<br>Pickrate: ${pct(c.pr)}<br>Banrate: ${pct(c.br)}<br>`+
 `Spiele: ${c.games}<br>Anteil dieser Rolle: ${pct(c.role_share)}</div>`;
 return d}
function draw(){
 [...nav.querySelectorAll("button")].forEach(b=>b.classList.toggle("on",b.dataset.k===lane));
 const main=document.getElementById("main");main.innerHTML="";
 const list=D.tiers[lane]||[];
 TIERS.forEach(t=>{
  const row=document.createElement("div");row.className="row";
  row.innerHTML=`<div class="label" style="background:var(--${t})">${t}</div>`;
  const box=document.createElement("div");box.className="champs";
  const cs=list.filter(c=>c.tier===t);
  if(!cs.length)box.innerHTML='<div class="empty">–</div>';
  cs.forEach(c=>box.appendChild(card(c)));
  row.appendChild(box);main.appendChild(row)});
}
draw();
if(m.refresh)setTimeout(()=>location.reload(),m.refresh*1000);
</script></body></html>
"""


# ---------------------------------------------------------------- Main

def build(db, args, regions, elos):
    try:
        version, champs = load_ddragon()
    except Exception as e:
        print(f"  Data Dragon nicht erreichbar ({e}) – zeige Champion-IDs statt Namen.")
        version, champs = "", {}
    current = patch_of(version)
    patches, _ = choose_patches(db, current, args.min_matches)
    if not patches:
        print("Noch keine Matches gespeichert – zuerst sammeln (ohne --render-only starten).")
        return None
    tiers, total = compute_tiers(db, patches, champs, args.min_games, args.min_pickrate / 100)
    meta = {
        "patches": patches, "regions": regions,
        "elo": "+".join(e.capitalize() for e in elos) if len(elos) < 3 else "Master+",
        "matches": total, "updated": datetime.now().strftime("%d.%m.%Y %H:%M"),
        "refresh": args.loop * 60 if args.loop else 0,
    }
    path = render_html(tiers, meta)
    print(f"  Tier-Liste geschrieben: {path}  (Patch {' + '.join(patches)}, {total} Matches)")
    return path


def main():
    ap = argparse.ArgumentParser(description="LoL Tier-Liste S–D pro Lane (Riot-API)")
    ap.add_argument("--regions", default=None, help="z. B. euw1 oder euw1,kr (Standard: euw1)")
    ap.add_argument("--elo", default=None,
                    help="challenger,grandmaster,master (Standard: alle drei)")
    ap.add_argument("--matches", type=int, default=300, help="neue Matches pro Lauf")
    ap.add_argument("--days", type=int, default=14, help="nur Matches der letzten N Tage laden")
    ap.add_argument("--min-games", type=int, default=15)
    ap.add_argument("--min-pickrate", type=float, default=0.5, help="in Prozent")
    ap.add_argument("--min-matches", type=int, default=400,
                    help="darunter wird der Vorpatch mit einbezogen")
    ap.add_argument("--render-only", action="store_true")
    ap.add_argument("--loop", type=int, default=0, metavar="MIN",
                    help="dauerhaft weitersammeln; HTML nach jedem Block neu, Seite lädt alle MIN Min. neu")
    ap.add_argument("--no-open", action="store_true", help="Browser nicht öffnen")
    ap.add_argument("--production-key", action="store_true",
                    help="höhere Limits (500/10 s, 30000/10 min)")
    args = ap.parse_args()

    cfg = load_config()
    regions = [r.strip().lower() for r in (args.regions or cfg.get("regions", "euw1")).split(",")]
    for r in regions:
        if r not in REGION_ROUTING:
            sys.exit(f"Unbekannte Region '{r}'. Möglich: {', '.join(REGION_ROUTING)}")
    elos = [e.strip().lower() for e in (args.elo or "challenger,grandmaster,master").split(",")]
    for e in elos:
        if e not in ELO_ENDPOINTS:
            sys.exit(f"Unbekannte Elo '{e}'. Möglich: {', '.join(ELO_ENDPOINTS)}")
    cfg["regions"] = ",".join(regions)
    save_config(cfg)

    db = open_db()
    limits = [(500, 10), (30000, 600)] if args.production_key else [(20, 1), (100, 120)]
    opened = False

    while True:
        if not args.render_only:
            key = get_api_key(cfg)
            client = RiotClient(key, limits)
            print(f"Sammle {args.matches} Matches … (Strg+C bricht ab und zeigt den Stand)")
            try:
                collect(client, db, regions, elos, args.matches, args.days)
            except KeyExpired:
                db.commit()
                print("\nAPI-Key ungültig oder abgelaufen (Dev-Keys gelten 24 h).")
                os.environ.pop("RIOT_API_KEY", None)
                get_api_key(cfg, force_new=True)
                continue
            except KeyboardInterrupt:
                db.commit()
                print("\nAbgebrochen – erstelle Tier-Liste aus dem bisherigen Stand.")
                args.loop = 0
        path = build(db, args, regions, elos)
        if path and not opened and not args.no_open:
            webbrowser.open(path.as_uri())
            opened = True
        if not args.loop or args.render_only:
            break


if __name__ == "__main__":
    main()
