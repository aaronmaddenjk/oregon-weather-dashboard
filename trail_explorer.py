"""
Trail Explorer data: the official trails of Oregon and Washington, from four public sources:
  - USGS National Digital Trails (public domain): U.S. Forest Service, National Park Service,
    BLM, Fish & Wildlife and Washington State Parks trails
  - Oregon Parks and Recreation Department: state park trails
  - Oregon Department of Forestry: Tillamook, Clatsop, Santiam... state forest trails
  - Oregon Metro RLIS: Portland-area city, county and Metro park trails (unpaved, open)

build(out_dir, token) writes docs/explorer/trails.json, loaded when the Map tab's Trails layer
is first switched on:
  1. download each source (simplified to ~10 m; cached a week)
  2. stitch the pieces (split at every junction) back into whole trails: same name + trail
     number + agency, pieces whose ends meet within 150 m
  3. per trail: length, allowed uses, difficulty (state forests), and elevation (low, high, gain
     walking from the low end) from Mapbox terrain-RGB tiles at zoom 12 (~15 m pixels). Tiles and
     per-trail results are cached on disk for good: terrain doesn't change, so later builds
     only fetch tiles for trails in new places. Gain uses the Trail Forecast method (10 m points,
     averaged over 100 m), which matched AllTrails' listed gains within ~1%.
"""
import hashlib
import io
import json
import math
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests

import region

USGS = "https://carto.nationalmap.gov/arcgis/rest/services/transportation/MapServer/37"
OPRD = "https://services.arcgis.com/uUvqNMGPm7axC2dD/arcgis/rest/services/OPRD_Rec_Trails_Hosted_view/FeatureServer/0"
ODF = "https://services.arcgis.com/uUvqNMGPm7axC2dD/arcgis/rest/services/Recreation_Inventory_Public_View/FeatureServer/13"
METRO = "https://services2.arcgis.com/McQ0OlIABe29rJJy/arcgis/rest/services/Trails/FeatureServer/0"
ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ROOT, ".cache", "explorer")
TILE_DIR = os.path.join(ROOT, ".cache", "terrain")
RAW_MAX_AGE_DAYS = 7
JOIN_M = 150           # same-name pieces this close are one trail (road crossings leave ~100 m gaps)
MIN_MILES = 0.25       # drop stubs (lodge connectors, 0.05 mi spurs)
ZOOM = 12
MAX_NEW_TILES = int(os.environ.get("WX_EXPLORER_MAX_TILES", 6000))   # per build; ~750k/month are free
AGENCY = {   # USGS source agencies -> short codes for the page (filter + labels)
    "U.S. Forest Service": "fs", "National Park Service": "nps", "Bureau of Land Management": "blm",
    "Washington State Parks and Recreation Commission": "wsp", "U.S. Fish and Wildlife Service": "fws",
}
ODF_USES = {101: "h", 102: "hr", 103: "hb", 104: "hrb", 105: "b", 100: "hrb",
            201: "m", 202: "m", 203: "m", 204: "m", 205: "m", 200: "m"}
ODF_DIFF = {1: "Easy", 2: "Moderate", 3: "Difficult", 4: "Extreme"}


def _yes(v):
    return str(v or "").strip().lower() in ("y", "yes", "true", "1")


# ---------- 1. download ----------
def _query_all(url, where, fields, bbox=None):
    """Every feature of an ArcGIS layer matching `where`, 2,000 at a time, simplified to ~10 m.
    The first of `fields` is the layer's ID field (a stable order for paging)."""
    feats, offset = [], 0
    while True:
        params = {"f": "json", "where": where, "outFields": fields, "returnGeometry": "true", "outSR": 4326,
                  "maxAllowableOffset": 0.0001, "geometryPrecision": 5, "orderByFields": fields.split(",")[0],
                  "resultOffset": offset, "resultRecordCount": 2000}
        if bbox:
            params.update(geometry=",".join(map(str, bbox)), geometryType="esriGeometryEnvelope", inSR=4326,
                          spatialRel="esriSpatialRelIntersects")
        for attempt in range(3):
            try:
                d = requests.get(url + "/query", params=params, timeout=(10, 180)).json()
                if "error" in d:
                    raise ValueError(d["error"].get("message"))
                break
            except (requests.RequestException, ValueError):
                if attempt == 2:
                    raise
                time.sleep(5)
        page = d.get("features", [])
        feats += page
        if len(page) < 2000 and not d.get("exceededTransferLimit"):
            break
        offset += len(page)
    return feats


def _cached(name, fetch):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, name + ".json")
    try:
        if time.time() - os.path.getmtime(path) < RAW_MAX_AGE_DAYS * 86400:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except OSError:
        pass
    feats = fetch()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(feats, f)
    return feats


def _pieces():
    """Every source as uniform pieces: {name, num, src, uses, diff, paths}. A source that's down
    is skipped (with a warning); the others still build."""
    out = []

    def add(name, num, src, uses, paths, diff=None):
        name = _nice((name or "").strip())
        if not name or name.lower() in ("unnamed", "unknown", "none", "null"):
            return
        paths = [p for p in (paths or []) if len(p) >= 2]
        if paths:
            out.append({"name": name, "num": (num or "").strip(), "src": src, "uses": uses, "diff": diff, "paths": paths})

    def source(tag, fetch, convert):
        try:
            feats = _cached(tag, fetch)
        except Exception as e:
            print(f"  WARNING: {tag} trails unavailable ({e})", flush=True)
            return
        n0 = len(out)
        for f in feats:
            convert(f["attributes"], (f.get("geometry") or {}).get("paths"))
        print(f"  explorer: {tag}: {len(feats):,} pieces -> {len(out) - n0:,} named", flush=True)

    def usgs(a, paths):
        if (a.get("trailnumber") or "").strip().upper().startswith("SNO"):   # snow routes filed as summer trails
            return
        uses = ("h" if _yes(a.get("hikerpedestrian")) else "") + ("b" if _yes(a.get("bicycle")) else "") \
            + ("r" if _yes(a.get("packsaddle")) else "") \
            + ("m" if any(_yes(a.get(k)) for k in ("motorcycle", "ohvover50inches", "ohvisorunder50inches")) else "")
        add(a.get("name"), a.get("trailnumber"), AGENCY.get(a.get("sourceoriginator"), "other"), uses, paths)

    def oprd(a, paths):
        name = a.get("name") or ""
        add(name, "", "osp", "m" if any(k in name.upper() for k in ("ATV", "OHV", "DUNE ACCESS")) else "h", paths)

    def odf(a, paths):
        add(a.get("trailname"), "", "odf", ODF_USES.get(a.get("trailuse"), ""), paths, ODF_DIFF.get(a.get("difficulty")))

    def metro(a, paths):
        uses = ("h" if _yes(a.get("HIKE")) else "") + ("b" if _yes(a.get("MTNBIKE")) or _yes(a.get("ROADBIKE")) else "") \
            + ("r" if _yes(a.get("EQUESTRIAN")) else "")
        add(a.get("TRAILNAME"), "", "local", uses, paths)

    w, s_, e, n = region.BOUNDS
    source("usgs_trails", lambda: _query_all(USGS, "trailtype='Terra Trail'",
           "objectid,name,trailnumber,sourceoriginator,hikerpedestrian,bicycle,packsaddle,motorcycle,"
           "ohvover50inches,ohvisorunder50inches", (w, s_, e, n)), usgs)
    source("oprd_trails", lambda: _query_all(OPRD, "public_display='YES'", "OBJECTID,name"), oprd)
    source("odf_trails", lambda: _query_all(ODF, "trailstatus=0 AND trailtype IN (0,1)",
                                            "OBJECTID,trailname,trailuse,difficulty"), odf)
    source("metro_trails", lambda: _query_all(
        METRO, "STATUS IN ('Open','Open_Fee') AND TRLSURFACE NOT IN ('Hard Surface','Water') "
               "AND AGENCYTYPE NOT IN ('State','Federal')",
        "FID,TRAILNAME,HIKE,MTNBIKE,ROADBIKE,EQUESTRIAN"), metro)
    return out


# ---------- 2. stitch ----------
def _m(a, b):
    la = math.radians((a[1] + b[1]) / 2)
    return math.hypot((b[0] - a[0]) * math.cos(la), b[1] - a[1]) * 111320


def _line_m(p):
    return sum(_m(p[i - 1], p[i]) for i in range(1, len(p)))


def _components(paths):
    """Group paths whose ends meet (within JOIN_M) into connected pieces of trail."""
    parent = list(range(len(paths)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    cell = JOIN_M / 111320 * 2
    grid = defaultdict(list)
    for i, p in enumerate(paths):
        for end in (p[0], p[-1]):
            grid[(round(end[0] / cell), round(end[1] / cell))].append((i, end))
    for i, p in enumerate(paths):
        for end in (p[0], p[-1]):
            gx, gy = round(end[0] / cell), round(end[1] / cell)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j, other in grid.get((gx + dx, gy + dy), ()):
                        if j != i and _m(end, other) < JOIN_M:
                            parent[find(i)] = find(j)
    comps = defaultdict(list)
    for i in range(len(paths)):
        comps[find(i)].append(paths[i])
    return list(comps.values())


def _main_line(paths):
    """The longest end-to-end chain through a component: start from the longest piece and keep
    adding the longest unused piece that touches either end (flipping it as needed)."""
    left = sorted(paths, key=_line_m, reverse=True)
    line = list(left.pop(0))
    grown = True
    while grown and left:
        grown = False
        for k, p in enumerate(left):
            if _m(line[-1], p[0]) < JOIN_M:
                line += p[1:]
            elif _m(line[-1], p[-1]) < JOIN_M:
                line += p[::-1][1:]
            elif _m(line[0], p[-1]) < JOIN_M:
                line = p[:-1] + line
            elif _m(line[0], p[0]) < JOIN_M:
                line = p[::-1][:-1] + line
            else:
                continue
            left.pop(k)
            grown = True
            break
    return line, left


KEEP_CAPS = {"OHV", "ATV", "NRT", "PCT", "CCC", "USFS", "BLM", "NF", "FS", "II", "III", "AA"}
SMALL = {"of", "the", "and", "to", "at", "on", "in", "by", "via"}


def _nice(name):
    """Some forests record names in capitals ("SNOW LAKE"): write them like the rest."""
    if not name.isupper():
        return name
    words = name.split()
    out = []
    for k, w in enumerate(words):
        if w in KEEP_CAPS or any(ch.isdigit() for ch in w):
            out.append(w)
        elif k and w.lower() in SMALL:
            out.append(w.lower())
        else:
            out.append("-".join(p[:1] + p[1:].lower() for p in w.split("-")))
    return " ".join(out)


def _stitch(pieces):
    groups = defaultdict(list)
    for pc in pieces:
        for p in pc["paths"]:
            groups[(pc["name"], pc["num"], pc["src"])].append((p, pc))
    trails = []
    for (name, num, src), items in groups.items():
        by_path = {id(p): pc for p, pc in items}
        for comp in _components([p for p, _ in items]):
            pcs = [by_path[id(p)] for p in comp]
            miles = sum(_line_m(p) for p in comp) / 1609.344
            if miles < MIN_MILES:
                continue
            line, branches = _main_line(comp)
            uses = "".join(u for u in "hbrm" if any(u in pc["uses"] for pc in pcs))
            diffs = [pc["diff"] for pc in pcs if pc["diff"]]
            trails.append({"name": name, "num": num, "src": src, "mi": round(miles, 1), "uses": uses,
                           "diff": max(diffs, key=list(ODF_DIFF.values()).index) if diffs else None,
                           "line": line, "branches": branches})
    return trails


# ---------- 3. elevation ----------
_tiles = {}


def _tile(x, y, token):
    key = (x, y)
    if key in _tiles:
        return _tiles[key]
    from PIL import Image
    path = os.path.join(TILE_DIR, str(ZOOM), str(x), f"{y}.png")
    if not os.path.exists(path):
        for attempt in range(4):   # connections drop now and then under many parallel requests
            try:
                r = requests.get(f"https://api.mapbox.com/v4/mapbox.terrain-rgb/{ZOOM}/{x}/{y}.pngraw",
                                 params={"access_token": token}, timeout=(10, 60))
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 3:
                    raise RuntimeError(f"terrain tile {ZOOM}/{x}/{y} unavailable") from None   # no token in logs
                time.sleep(2 * (attempt + 1))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(r.content)
    img = Image.open(path).convert("RGB")
    w = img.width
    px = img.tobytes()
    _tiles[key] = (w, px)
    return _tiles[key]


def _txy(lon, lat):
    n = 2 ** ZOOM
    y = (1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n
    return (lon + 180) / 360 * n, y


def _elev(lon, lat, token):
    fx, fy = _txy(lon, lat)
    tx, ty = int(fx), int(fy)
    w, px = _tile(tx, ty, token)
    x, y = (fx - tx) * w - 0.5, (fy - ty) * w - 0.5
    x0, y0 = max(0, min(w - 2, int(math.floor(x)))), max(0, min(w - 2, int(math.floor(y))))
    ax, ay = min(1, max(0, x - x0)), min(1, max(0, y - y0))

    def h(i, j):
        k = (j * w + i) * 3
        return -10000 + (px[k] * 65536 + px[k + 1] * 256 + px[k + 2]) * 0.1
    return (h(x0, y0) * (1 - ax) * (1 - ay) + h(x0 + 1, y0) * ax * (1 - ay)
            + h(x0, y0 + 1) * (1 - ax) * ay + h(x0 + 1, y0 + 1) * ax * ay)


def _densify(line, step=10):
    out = [line[0]]
    for a, b in zip(line, line[1:]):
        seg = _m(a, b)
        for k in range(1, int(seg // step) + 1):
            f = k * step / seg
            if f < 1:
                out.append([a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f])
        out.append(b)
    return out


def _profile_stats(line, token):
    pts = _densify(line)
    z = [_elev(p[0], p[1], token) for p in pts]
    d = [0.0]
    for i in range(1, len(pts)):
        d.append(d[-1] + _m(pts[i - 1], pts[i]))
    sm, a, b, s = [], 0, 0, 0.0   # average over 100 m of trail (as in the Trail Forecast tab)
    for i in range(len(z)):
        while b < len(z) and d[b] <= d[i] + 50:
            s += z[b]; b += 1
        while d[a] < d[i] - 50:
            s -= z[a]; a += 1
        sm.append(s / (b - a))
    up = sum(max(0, sm[i] - sm[i - 1]) for i in range(1, len(sm)))
    down = sum(max(0, sm[i - 1] - sm[i]) for i in range(1, len(sm)))
    start_low = z[0] <= z[-1]
    if not start_low:   # the profile runs from the low end, like the published line
        total = d[-1]
        d, sm = [total - x for x in reversed(d)], sm[::-1]
    return {"lo": min(z), "hi": max(z), "gain": up if start_low else down, "flip": not start_low,
            "prof": _sample_profile(d, sm)}


PROFILE_STEP_M = 160.934   # the page's elevation profile: one sample every 0.1 mile, in feet


def _sample_profile(d, z):
    """Elevation (ft) every 0.1 mile along the trail, plus the far end."""
    out, j, x = [], 0, 0.0
    while x <= d[-1]:
        while j < len(d) - 2 and d[j + 1] < x:
            j += 1
        f = 0 if d[j + 1] == d[j] else min(1, max(0, (x - d[j]) / (d[j + 1] - d[j])))
        out.append(round((z[j] + (z[j + 1] - z[j]) * f) * 3.28084))
        x += PROFILE_STEP_M
    if d[-1] - (x - PROFILE_STEP_M) > 1:
        out.append(round(z[-1] * 3.28084))
    return out


def _elevations(trails, token):
    """Low/high/gain for every trail, cached per trail geometry."""
    path = os.path.join(CACHE, "elevation.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    todo = []
    for t in trails:
        t["key"] = hashlib.sha1(json.dumps(t["line"]).encode()).hexdigest()[:16]
        if "prof" not in cache.get(t["key"], {}):   # new trail, or cached before profiles existed
            todo.append(t)
    if todo and token:
        need = {tuple(int(v) for v in _txy(*p)) for t in todo for p in _densify(t["line"], 200)}
        need = [k for k in need if not os.path.exists(os.path.join(TILE_DIR, str(ZOOM), str(k[0]), f"{k[1]}.png"))]
        print(f"  explorer: elevation for {len(todo)} trails ({len(need)} new terrain tiles)", flush=True)
        if len(need) > MAX_NEW_TILES:   # the owner watches Mapbox usage: never surprise-fetch thousands
            print(f"  explorer: skipping elevation, {len(need)} tiles is over the {MAX_NEW_TILES} cap", flush=True)
            need, todo = [], []
        with ThreadPoolExecutor(24) as ex:   # Mapbox takes ~2.5 s per terrain tile: fetch many at once
            def fetch(k):
                try:
                    _tile(k[0], k[1], token)
                except Exception as e:   # that trail just gets no elevation this build
                    print(f"  explorer: {e}", flush=True)
            list(ex.map(fetch, need))
        for i, t in enumerate(todo):
            try:
                cache[t["key"]] = _profile_stats(t["line"], token)
            except Exception as e:   # one bad tile shouldn't sink the build
                print(f"  explorer: no elevation for {t['name']}: {e}", flush=True)
            if i % 1000 == 999:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cache, f)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    for t in trails:
        t["elev"] = cache.get(t["key"])


# ---------- output ----------
def _encode(line):   # Google encoded polyline, precision 5, from [lon, lat]
    out, plat, plon = [], 0, 0
    for lon, lat in line:
        la, lo = round(lat * 1e5), round(lon * 1e5)
        for v in (la - plat, lo - plon):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1f)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = la, lo
    return "".join(out)


def _encode_ints(vals):   # the same character scheme, for one delta-coded integer series
    out, prev = [], 0
    for v in vals:
        d = v - prev
        d = ~(d << 1) if d < 0 else d << 1
        while d >= 0x20:
            out.append(chr((0x20 | (d & 0x1f)) + 63))
            d >>= 5
        out.append(chr(d + 63))
        prev = v
    return "".join(out)


def build(out_dir, token):
    """Write <out_dir>/explorer/trails.json; returns the number of trails (0 if unavailable)."""
    trails = _stitch(_pieces())
    if not trails:
        print("  WARNING: no trail data available", flush=True)
        return 0
    _elevations(trails, token)
    rows = []
    for t in trails:
        ev = t.get("elev")
        line = t["line"][::-1] if ev and ev.get("flip") else t["line"]   # start at the low end
        rows.append([t["name"], t["num"], t["src"], t["mi"], t["uses"],
                     round(ev["gain"] * 3.28084) if ev else None,
                     round(ev["hi"] * 3.28084) if ev else None,
                     round(ev["lo"] * 3.28084) if ev else None,
                     _encode(line), [_encode(b) for b in t["branches"]], t["diff"],
                     _encode_ints(ev["prof"]) if ev and ev.get("prof") else ""])
    rows.sort(key=lambda r: r[0])
    os.makedirs(os.path.join(out_dir, "explorer"), exist_ok=True)
    with open(os.path.join(out_dir, "explorer", "trails.json"), "w", encoding="utf-8") as f:
        json.dump({"fields": ["name", "num", "src", "mi", "uses", "gain", "hi", "lo", "line", "branches", "diff", "prof"],
                   "built": time.strftime("%Y-%m-%d"), "trails": rows}, f, separators=(",", ":"))
    return len(rows)


# ---------- the Trails layer (Map tab panel, styles, in-browser code) ----------
# The Map tab's "Trails" toggle (RegionLayers) calls window.TrailsLayer(map, opt): trail lines over
# any weather layer, the dark hover tip shared with the weather readout, and - on the Map tab,
# which passes opt.panel - a side panel with filters, the trails in view, a card with "Forecast
# this trail", and your own GPX trails (kept in this browser's localStorage, 'wx-mytrails').
TRAILS_PANEL_HTML = """
<aside class="ex-side" id="ex-side" hidden aria-label="Trails">
  <div class="ex-head"><b>Trails</b><span class="ex-count" id="ex-count">Loading\u2026</span></div>
  <input type="search" id="ex-q" placeholder="Search trail names" aria-label="Search trail names">
  <div class="ex-filt">
    <label>Length<select id="ex-len"><option value="">Any</option><option value="0,3">Under 3 mi</option>
      <option value="3,6">3\u20136 mi</option><option value="6,10">6\u201310 mi</option><option value="10,999">10+ mi</option></select></label>
    <label>Gain<select id="ex-gain"><option value="">Any</option><option value="0,1000">Under 1,000\u2032</option>
      <option value="1000,2500">1,000\u20132,500\u2032</option><option value="2500,4000">2,500\u20134,000\u2032</option>
      <option value="4000,99999">4,000\u2032+</option></select></label>
    <label>High point<select id="ex-hi"><option value="">Any</option><option value="4000">Above 4,000\u2032</option>
      <option value="6000">Above 6,000\u2032</option><option value="8000">Above 8,000\u2032</option></select></label>
    <label>Show<select id="ex-src"><option value="mine-hike" selected>Your hikes</option><option value="mine-mtb">Your MTB trails</option>
      <option value="mine">All your trails</option><option value="p1k">PNW 1000</option></select></label>
  </div>
  <div class="ex-mine-row"><label class="ex-add"><input type="file" id="ex-gpx" accept=".gpx,application/gpx+xml,application/xml,text/xml" hidden>
    + Add your GPX</label>
  </div>
  <div class="ex-sync" id="ex-sync"></div>
  <div class="ex-card" id="ex-card" hidden></div>
  <div class="ex-listhead"><span id="ex-inview"></span><label>Sort<select id="ex-sort"><option value="name">Name</option>
    <option value="mi">Length</option><option value="gain">Gain</option><option value="hi">High point</option></select></label></div>
  <ol class="ex-list" id="ex-list"></ol>
  <p class="ex-foot">Your trails: saved from AllTrails, onX and Trailforks with the Chrome extension, or added as GPX.
    Gain and high point from Mapbox terrain, climbing from the low end. Kept in your private GitHub repo, so every device you connect sees them.
    PNW 1000: our own list of the best Oregon and Washington hikes, routed on OpenStreetMap data (© OpenStreetMap contributors, ODbL).</p>
</aside>
"""

TRAILS_CSS = r"""
.rmap-row { display:grid; grid-template-columns:minmax(0,1fr); gap:12px; }
.rmap-row.trl { grid-template-columns:minmax(0,1fr) 330px; }
.ex-side { display:flex; flex-direction:column; gap:9px; height:calc(100vh - 170px); min-height:520px; overflow-y:auto; }
.ex-side[hidden], .ex-card[hidden] { display:none !important; }
.ex-head { display:flex; align-items:baseline; justify-content:space-between; gap:8px; }
.ex-head b { font-size:15px; color:var(--ink); }
.ex-count, .ex-listhead { font-size:12px; color:var(--mut); font-variant-numeric:tabular-nums; }
.ex-count b, .ex-listhead b { color:var(--ink); }
.ex-side input[type=search] { padding:8px 11px; border:1px solid var(--line); border-radius:8px; font:inherit; font-size:13px; background:var(--card); }
.ex-filt { display:grid; grid-template-columns:1fr 1fr; gap:6px 8px; }
.ex-filt label, .ex-listhead label { display:flex; flex-direction:column; gap:2px; font-size:10.5px; font-weight:600; color:var(--mut2); text-transform:uppercase; letter-spacing:.04em; }
.ex-listhead label { flex-direction:row; align-items:center; gap:6px; }
.ex-side select { padding:5px 7px; border:1px solid var(--line); border-radius:7px; font:inherit; font-size:12.5px; background:var(--card); color:var(--ink); text-transform:none; letter-spacing:0; }
.ex-side input:focus, .ex-side select:focus { outline:2px solid var(--acc); outline-offset:1px; border-color:transparent; }
.ex-chips { display:flex; flex-wrap:wrap; gap:5px; }
.ex-chips button { border:1px solid var(--line); background:var(--card); border-radius:999px; padding:4px 10px; font:inherit; font-size:11.5px; font-weight:600; color:var(--mut); cursor:pointer; }
.ex-chips button[aria-pressed=true] { background:var(--solid); border-color:var(--ink); color:var(--solid-ink); }
.ex-add { align-self:flex-start; font-size:12.5px; font-weight:700; color:#6B3FA8; cursor:pointer; }
.ex-add:hover { text-decoration:underline; }
.ex-add.busy { color:var(--mut2); pointer-events:none; }
.ex-mine-row { display:flex; justify-content:space-between; align-items:baseline; gap:8px; flex-wrap:wrap; }
.ex-sync { font-size:11.5px; color:var(--mut2); line-height:1.45; }
.ex-sync button { border:0; background:none; padding:0; font:inherit; font-weight:700; color:#6B3FA8; cursor:pointer; }
.ex-sync button:hover { text-decoration:underline; }
.ex-sync .ex-ok { color:#2F7A45; font-weight:600; }
.ex-sync .ex-err { color:#B4441C; font-weight:600; }
.ex-how ol { margin:6px 0 6px 18px; padding:0; }
.ex-how li { margin-bottom:3px; }
.ex-how a { color:#6B3FA8; font-weight:600; }
.ex-keyrow { display:flex; gap:6px; }
.ex-keyrow input { flex:1; min-width:0; padding:5px 8px; border:1px solid var(--line); border-radius:6px; font:inherit; font-size:12px; }
.ex-sync .ex-keyrow button { padding:5px 10px; border-radius:6px; background:#6B3FA8; color:#fff; }
.ex-sync .ex-keyrow button:hover { text-decoration:none; background:#58328C; }
.ex-msg { margin-top:4px; color:var(--mut); }
.ex-card { background:var(--card); border-radius:10px; padding:12px 13px; box-shadow:0 1px 4px rgba(0,0,0,.08); border-top:3px solid var(--acc); }
.ex-card.mine { border-top-color:var(--mc,#B0457E); }
.ex-card { position:relative; }
.ex-x { position:absolute; top:6px; right:6px; width:26px; height:26px; border:0; border-radius:6px; background:none; font-size:18px; line-height:1; color:var(--mut2); cursor:pointer; }
.ex-x:hover { background:var(--soft); color:var(--ink); }
.ex-card h3 { padding-right:24px; }
.ex-card h3 { margin:0; font-size:16px; font-weight:800; color:var(--ink); letter-spacing:-.01em; }
.ex-card .ex-sub { margin-top:2px; font-size:12px; color:var(--mut2); }
.ex-stats { display:grid; grid-template-columns:repeat(4,1fr); gap:4px; margin:10px 0; }
.ex-stats div { font-size:10px; color:var(--mut2); text-transform:uppercase; letter-spacing:.04em; }
.ex-stats b { display:block; font-size:14px; color:var(--ink); letter-spacing:0; text-transform:none; font-variant-numeric:tabular-nums; }
.ex-prof { position:relative; margin:2px 0 10px; }
.ex-prof-t { font-size:11px; font-weight:700; color:var(--ink); margin-bottom:2px; }
.ex-prof-t span { font-weight:400; color:var(--mut2); }
.ex-prof svg { display:block; width:100%; height:auto; overflow:visible; touch-action:pan-y; }
.ex-prof svg text { font-family:inherit; font-size:9.5px; font-weight:700; fill:var(--ink2); font-variant-numeric:tabular-nums; }
.ex-prof svg text.ax { font-weight:400; fill:var(--mut2); }
.ex-ptip { position:absolute; top:14px; right:0; background:rgba(17,17,17,.86); color:#fff; border-radius:6px; padding:3px 7px; font-size:11px; font-variant-numeric:tabular-nums; pointer-events:none; }
.ex-ptip[hidden] { display:none !important; }
.ex-leg { display:flex; flex-wrap:wrap; gap:4px 10px; margin-top:4px; font-size:10.5px; color:var(--ink2); }
.ex-leg span { display:inline-flex; align-items:center; gap:4px; }
.ex-leg i { width:10px; height:10px; border-radius:2px; box-shadow:inset 0 0 0 1px rgba(0,0,0,.08); }
.ex-leg em { font-style:normal; color:var(--mut2); }
.ex-uses { display:flex; flex-wrap:wrap; gap:4px; margin-bottom:10px; }
.ex-uses span { font-size:11px; font-weight:600; color:var(--mut); background:var(--soft); border-radius:999px; padding:2px 8px; }
.ex-acts { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
.ex-go { border:0; background:#525D45; color:#fff; border-radius:8px; padding:7px 12px; font:inherit; font-size:12.5px; font-weight:700; cursor:pointer; }
.ex-go:hover { background:#434D38; }
.ex-acts a, .ex-acts .ex-del { font-size:12px; font-weight:600; color:var(--mut); background:none; border:0; padding:0; font-family:inherit; cursor:pointer; text-decoration:underline; text-underline-offset:2px; }
.ex-listhead { display:flex; justify-content:space-between; align-items:center; }
.ex-list { list-style:none; margin:0; padding:0; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,.08); flex:1 0 auto; }
.ex-list li { padding:8px 11px; border-top:1px solid var(--soft); cursor:pointer; }
.ex-list li:first-child { border-top:0; }
.ex-list li:hover { background:var(--card2); }
.ex-list li.sel { background:var(--accbg4); box-shadow:inset 3px 0 0 var(--acc); }
.ex-list li.mine .n::before { content:""; display:inline-block; width:7px; height:7px; border-radius:50%; background:var(--mc,#B0457E); margin-right:6px; vertical-align:1px; }
.ex-list .n { font-size:13px; font-weight:700; color:var(--ink); }
.ex-list .n span, .ex-list .m { font-size:11.5px; font-weight:400; color:var(--mut2); font-variant-numeric:tabular-nums; }
.ex-list .more { color:var(--mut2); font-size:12px; cursor:default; }
.ex-blurb { margin:0 0 10px; font-size:12.5px; line-height:1.5; color:var(--ink2); }
.ex-credit { flex-basis:100%; font-size:10.5px; color:var(--faint); }
.ex-garmin { border:1px solid var(--line); background:var(--card); color:var(--ink); border-radius:8px; padding:6px 11px; font:inherit; font-size:12.5px; font-weight:700; cursor:pointer; }
.ex-garmin:hover { border-color:var(--acc); color:var(--acc); }
#wx-hint { position:fixed; left:50%; bottom:calc(24px + env(safe-area-inset-bottom,0px)); transform:translateX(-50%); z-index:60; max-width:min(440px, calc(100vw - 32px));
  padding:10px 14px; border-radius:10px; background:var(--solid); color:var(--solid-ink); font-size:12.5px; line-height:1.45; box-shadow:0 4px 14px rgba(0,0,0,.3); }
#wx-hint[hidden] { display:none; }
#wx-hint a { color:inherit; }
@media (max-width:760px) { #wx-hint { bottom:calc(84px + env(safe-area-inset-bottom,0px)); } }
.ex-foot { margin:0; font-size:10.5px; color:var(--faint); line-height:1.5; }
.lyr-ctl .lyr-trl.active { background:#EFE8F8; color:#4B2A7A; box-shadow:inset 0 0 0 1px #6B3FA8; }
@media (max-width:1000px) { .rmap-row.trl { grid-template-columns:minmax(0,1fr); } .ex-side { height:auto; min-height:0; } }
"""

TRAILS_JS = r"""
(function(){
var AG={fs:'National Forest',nps:'National Park',blm:'BLM',wsp:'WA State Park',fws:'Wildlife Refuge',osp:'Oregon State Park',
  odf:'Oregon State Forest',local:'City & county',mine:'Your trail',other:'Other'};
var USE={h:'Hiking',b:'Bikes',r:'Horses',m:'Motorized'};
// your trails' colours: hikes raspberry; MTB trails by Trailforks difficulty (purple = access road / fire road)
var HIKE_C='#B0457E',MTB_C='#1E8A5A',DIF={green:{c:'#2F9E44',k:'Green'},blue:{c:'#1C6FD9',k:'Blue'},black:{c:'#1B1B1B',k:'Black'},
  dblack:{c:'#1B1B1B',k:'Double black'},access:{c:'#7E3FB8',k:'Access / fire road'}};
// PNW 1000 hikes (OSM-routed, tools/pnw1000) in amber, apart from your trails
var P1K_C='#C98A1B';
function mineCol(t){return t.src==='p1k'?P1K_C:t.act==='mtb'?(DIF[t.dif]?DIF[t.dif].c:MTB_C):HIKE_C;}
function agOf(t){if(t.src==='p1k')return 'PNW 1000'+(t.rank?' \u00B7 #'+t.rank+' in its area':'')+(t.ptype==='out'?' \u00B7 out and back':t.ptype==='loop'?' \u00B7 loop':'');
  return t.src==='mine'?(t.act==='mtb'?'Your MTB trail'+(DIF[t.dif]?' \u00B7 '+DIF[t.dif].k:''):'Your hike'):AG[t.src];}
function siteOf(u){return window.WxSiteName?window.WxSiteName(u):/onxmaps\.com/.test(u)?'onX':/trailforks\.com/.test(u)?'Trailforks':'AllTrails';}
var MINE_KEY='wx-mytrails',DATA=null;
// average grade of a mile of climb: one orange ramp, light to dark (downhill/flat miles stay grey)
var GR=[{max:8,k:'Easy',r:'<8%',c:'#FCD5AE'},{max:15,k:'Medium',r:'8–15%',c:'#F59A55'},
  {max:22,k:'Hard',r:'15–22%',c:'#D9580F'},{max:1e9,k:'Strenuous',r:'22%+',c:'#8A3107'}];
function gradeOf(g){g=Math.round(g);   // classify the number shown, so label and colour agree
  if(g<1)return null;for(var k=0;k<GR.length;k++)if(g<GR[k].max)return GR[k];}
function decodeInts(str){var i=0,v=0,out=[];while(i<str.length){var b,sh=0,r=0;
  do{b=str.charCodeAt(i++)-63;r|=(b&31)<<sh;sh+=5;}while(b>=32);v+=r&1?~(r>>1):r>>1;out.push(v);}return out;}
function fmt(n){return n==null?'\u2013':Math.round(n).toLocaleString('en-US');}
function esc(s){return String(s).replace(/[&<>"]/g,function(ch){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[ch];});}
function decode(str){var i=0,lat=0,lng=0,out=[];while(i<str.length){for(var k=0;k<2;k++){var b,sh=0,v=0;
  do{b=str.charCodeAt(i++)-63;v|=(b&31)<<sh;sh+=5;}while(b>=32);var d=v&1?~(v>>1):v>>1;if(k)lng+=d;else lat+=d;}
  out.push([lng/1e5,lat/1e5]);}return out;}
function encode(pts){var out='',pl=0,pn=0;function put(v){v=v<0?~(v<<1):v<<1;while(v>=0x20){out+=String.fromCharCode((0x20|(v&31))+63);v>>=5;}out+=String.fromCharCode(v+63);}
  pts.forEach(function(p){var a=Math.round(p.lat*1e5),b=Math.round(p.lon*1e5);put(a-pl);put(b-pn);pl=a;pn=b;});return out;}
function meta(t){return t.mi.toFixed(1)+' mi \u00B7 '+(t.gain==null?'':fmt(t.gain)+'\u2032 gain \u00B7 ')
  +(t.act==='mtb'&&t.loss!=null?fmt(t.loss)+'\u2032 descent \u00B7 ':'')+(t.hi==null?'':fmt(t.hi)+'\u2032 top');}
function readMine(){return window.WxMine.list();}
// ---------- your trails: trails.json in the PRIVATE repo aaronmaddenjk/wx-trails (owner, 2026-10-08; it was the
// public repo's "trails" branch before), so every device (phone, other laptops) and every republish sees them.
// Reading and saving both need the GitHub key pasted once per browser ("Connect GitHub" in the Trails panel),
// a fine-grained key with Contents read/write on wx-trails. Without it this browser shows only its own copy;
// a key that can't see wx-trails shows an error instead of an empty list. This browser keeps a copy in
// localStorage: the list shows instantly and works offline. `synced` marks a copy that came from GitHub,
// so a trail removed on another device disappears here too; unsynced ones are this browser's own and
// are uploaded once it's connected (that's how trails saved before connecting move over). ----------
window.WxMine=(function(){
  var REPO='aaronmaddenjk/wx-trails',BR='main',API='https://api.github.com/repos/'+REPO+'/contents/trails.json',KEY='wx-gh-token';
  var list=localGet(),loading=null,subs=[],err='';
  var NOREPO='your GitHub key can’t see the private wx-trails repo: on GitHub, edit the key and add wx-trails (Contents: Read and write)';
  function localGet(){try{return JSON.parse(localStorage.getItem(MINE_KEY)||'[]')||[];}catch(e){return[];}}
  function localSet(a){try{localStorage.setItem(MINE_KEY,JSON.stringify(a));return true;}catch(e){return false;}}
  function key(m){return m.link||m.p;}
  function token(){try{return localStorage.getItem(KEY)||'';}catch(e){return'';}}
  function hdr(raw){var h={Accept:raw?'application/vnd.github.raw+json':'application/vnd.github+json'};if(token())h.Authorization='Bearer '+token();return h;}
  function b64(s){var u=new TextEncoder().encode(s),out='';for(var i=0;i<u.length;i+=0x8000)out+=String.fromCharCode.apply(null,u.subarray(i,i+0x8000));return btoa(out);}
  function strip(a){return a.map(function(m){var o=Object.assign({},m);delete o.synced;return o;});}
  function fire(){subs.forEach(function(f){try{f(list);}catch(e){}});}
  async function pull(){   // -> {items, sha}; private repo, so only with a key
    if(!token())throw new Error('nokey');
    var r=await fetch(API+'?ref='+BR,{headers:hdr(),cache:'no-store'});
    if(r.status===404){   // no trails.json yet - or a key that can't see the repo (GitHub says 404 for both)
      var rr=await fetch('https://api.github.com/repos/'+REPO,{headers:hdr(),cache:'no-store'});
      if(!rr.ok)throw new Error(NOREPO);return{items:[],sha:null};}
    if(r.status===401)throw new Error('GitHub didn’t accept the key (expired?): reconnect in Map → Trails');
    if(!r.ok)throw new Error('GitHub said '+r.status);
    var j=await r.json(),txt=j.content&&j.encoding==='base64'
      ?new TextDecoder().decode(Uint8Array.from(atob(j.content.replace(/\s/g,'')),function(c){return c.charCodeAt(0);}))
      :await (await fetch(API+'?ref='+BR,{headers:hdr(true),cache:'no-store'})).text();   // over 1 MB: the raw form
    return{items:JSON.parse(txt||'[]'),sha:j.sha};}
  async function push(fn,msg){   // read, change, write; retried if another device saved in between
    for(var k=0;k<3;k++){var g=await pull();
      var items=fn(g.items.slice()),body={message:msg,content:b64(JSON.stringify(items)),branch:BR};if(g.sha)body.sha=g.sha;
      var r=await fetch(API,{method:'PUT',headers:Object.assign(hdr(),{'Content-Type':'application/json'}),body:JSON.stringify(body)});
      if(r.ok)return items;
      if(r.status===404)throw new Error(NOREPO);
      if(r.status===401||r.status===403)throw new Error('GitHub refused the key ('+r.status+'): reconnect in Map → Trails');
      if(r.status!==409&&r.status!==422)throw new Error('GitHub said '+r.status);}
    throw new Error('another device kept saving at the same moment; try again');}
  function merge(cloud){var inC={};cloud.forEach(function(m){inC[key(m)]=1;});
    var own=localGet().filter(function(m){return!inC[key(m)]&&!m.synced;});
    list=cloud.map(function(m){return Object.assign({},m,{synced:true});}).concat(own);localSet(list);return own;}
  function load(){   // GitHub's list (plus this browser's own unsynced trails, uploaded when connected)
    if(!loading)loading=(async function(){
      try{var own=merge((await pull()).items);
        if(own.length&&token())merge(await push(function(c){var h={};c.forEach(function(m){h[key(m)]=1;});
          return c.concat(strip(own.filter(function(m){return!h[key(m)];})));},'Trails: add '+own.length+' saved in a browser'));
        err='';}
      catch(e){err=e.message==='nokey'?'':e.message;}   // this browser's copy stays as it was
      loading=null;fire();return list;})();
    return loading;}
  async function save(m){   // add or replace one trail: here at once, on GitHub when connected
    var k=key(m);list=list.filter(function(x){return key(x)!==k;}).concat([m]);var ok=localSet(list);fire();
    if(!token())return{local:ok,cloud:false};
    try{merge(await push(function(c){return c.filter(function(x){return key(x)!==k;}).concat(strip([m]));},'Trails: '+m.name));fire();return{local:ok,cloud:true};}
    catch(e){return{local:ok,cloud:false,error:e.message};}}
  async function remove(k){
    if(!token()&&list.some(function(x){return key(x)===k&&x.synced;}))throw new Error('Connect GitHub (below) to remove it from every device');
    if(token())merge(await push(function(c){return c.filter(function(x){return key(x)!==k;});},'Trails: remove'));
    list=list.filter(function(x){return key(x)!==k;});localSet(list);fire();}
  async function file(name){   // another JSON file in the private repo (pnw1000.json); null if it isn't there
    if(!token())throw new Error('nokey');
    var r=await fetch('https://api.github.com/repos/'+REPO+'/contents/'+name+'?ref='+BR,{headers:hdr(true),cache:'no-store'});
    if(r.status===404)return null;if(!r.ok)throw new Error('GitHub said '+r.status);return r.json();}
  async function connect(tok){   // check the key can write to the repo before keeping it
    var r=await fetch('https://api.github.com/repos/'+REPO,{headers:{Accept:'application/vnd.github+json',Authorization:'Bearer '+tok}});
    if(!r.ok)throw new Error(r.status===401?'GitHub didn’t accept that key':r.status===404?NOREPO:'GitHub said '+r.status);
    var j=await r.json();if(j.permissions&&!j.permissions.push)throw new Error('that key can read but not write: give it Contents → Read and write');
    localStorage.setItem(KEY,tok);return load();}
  return{list:function(){return list;},load:load,save:save,remove:remove,connect:connect,key:key,file:file,error:function(){return err;},
    connected:function(){return!!token();},disconnect:function(){try{localStorage.removeItem(KEY);}catch(e){}fire();},
    on:function(f){subs.push(f);}};
})();
// ---------- PNW 1000: pnw1000.json in the same private repo (tools/pnw1000/publish.py writes it) ----------
// [{id, name, section, rank, type: out|loop, blurb, mi (round trip), gain, hi, lo, p (polyline), prof}]
window.WxP1K=(function(){var list=[],p=null,subs=[];
  function fire(){subs.forEach(function(f){try{f(list);}catch(e){}});}
  function load(){if(!p)p=window.WxMine.file('pnw1000.json').then(function(d){list=Array.isArray(d)?d:[];fire();return list;},
    function(){p=null;return list;});return p;}
  return{load:load,list:function(){return list;},on:function(f){subs.push(f);},
    use:function(d){list=d||[];p=Promise.resolve(list);fire();}};   // use(): a list handed in directly (testing)
})();
// a trail's line as GPX text: pts = one line [[lon,lat],...] or several (each its own segment)
function gpxText(name,pts){var x=function(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});};
  var parts=pts.length&&Array.isArray(pts[0][0])?pts:[pts];
  return '<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="Oregon Weather dashboard (OSM data \u00A9 OpenStreetMap contributors, ODbL)" xmlns="http://www.topografix.com/GPX/1/1">\n<trk><name>'+x(name)+'</name>'+
    parts.map(function(seg){return '<trkseg>'+seg.map(function(q){return '<trkpt lat="'+q[1].toFixed(6)+'" lon="'+q[0].toFixed(6)+'"/>';}).join('')+'</trkseg>';}).join('')+'</trk>\n</gpx>\n';}
function gpxName(name){return (name.replace(/[^A-Za-z0-9 ._-]+/g,'').trim().replace(/\s+/g,'-')||'trail')+'.gpx';}
function gpxSave(name,text){var a=document.createElement('a');a.href=URL.createObjectURL(new Blob([text],{type:'application/gpx+xml'}));
  a.download=gpxName(name);document.body.appendChild(a);a.click();setTimeout(function(){URL.revokeObjectURL(a.href);a.remove();},1000);}
// the browser saves a trail's GPX
window.WxGPX=function(name,pts){gpxSave(name,gpxText(name,pts));};
// "Send to Garmin" (owner, 2026-12-13): Garmin only lets approved companies push courses into an account, so this hands
// the GPX over: the phone's share sheet when the browser allows .gpx files, else it saves the file. Chrome's canShare()
// says yes to .gpx but share() then refuses it, so a refusal (anything but the person closing the sheet) also saves;
// and on a computer it saves the file and opens Garmin Connect's Courses page to import it. A hint says what's next.
function wxHint(msg){var h=document.getElementById('wx-hint');
  if(!h){h=document.createElement('div');h.id='wx-hint';h.setAttribute('role','status');document.body.appendChild(h);}
  h.innerHTML=msg;h.hidden=false;clearTimeout(wxHint.t);wxHint.t=setTimeout(function(){h.hidden=true;},11000);}
window.WxGarmin=function(name,pts){
  var text=gpxText(name,pts),fname=gpxName(name),touch=window.matchMedia&&matchMedia('(pointer:coarse)').matches,file=null;
  try{file=new File([text],fname,{type:'application/gpx+xml'});}catch(e){}
  function save(){gpxSave(name,text);
  if(touch)wxHint('<b>'+fname+'</b> saved. Open it from your downloads with a Garmin app (e.g. Garmin Explore), '
    +'or import it at <a href="https://connect.garmin.com/modern/courses" target="_blank" rel="noopener">Garmin Connect \u2192 Courses</a>; it syncs to your watch.');
  else{window.open('https://connect.garmin.com/modern/courses','_blank','noopener');
    wxHint('<b>'+fname+'</b> saved. In Garmin Connect\u2019s Courses page (just opened): <b>Import</b> \u2192 choose the file \u2192 save, '
      +'then <b>Send to Device</b>.');}}
  if(touch&&file&&navigator.canShare&&navigator.canShare({files:[file]}))
    navigator.share({files:[file],title:name}).catch(function(e){if(!e||e.name!=='AbortError')save();});
  else save();};
function allTrails(bb){   // AllTrails' explore map on this area (its search box doesn't take a URL query)
  var px=Math.max(0.01,(bb[2]-bb[0])*0.25),py=Math.max(0.008,(bb[3]-bb[1])*0.25),f=function(v){return v.toFixed(4);};
  return 'https://www.alltrails.com/explore?b_tl_lat='+f(bb[3]+py)+'&b_tl_lng='+f(bb[0]-px)+'&b_br_lat='+f(bb[1]-py)+'&b_br_lng='+f(bb[2]+px);}
// Only your trails are drawn (owner, 2026-10-04): the public trail set (explorer/trails.json, USGS / OPRD /
// ODF / Metro) is no longer built or loaded; the base is empty and mineRows() fills it.
function loadData(){if(!DATA)DATA=Promise.resolve({fields:['name','num','src','mi','uses','gain','hi','lo','line','branches','diff','prof'],trails:[]});return DATA;}

window.TrailsLayer=function(map,opt){
  var P=opt.panel||null,tip=opt.tip,T=[],on=false,ready=null,sel=-1,hov=-1;
  var $=function(id){return P?P.querySelector('#'+id):null;};
  function trail(r,ix,i){var parts=[decode(r[ix.line])].concat((r[ix.branches]||[]).map(decode)),bb=[180,90,-180,-90];
    parts.forEach(function(p){p.forEach(function(q){if(q[0]<bb[0])bb[0]=q[0];if(q[1]<bb[1])bb[1]=q[1];if(q[0]>bb[2])bb[2]=q[0];if(q[1]>bb[3])bb[3]=q[1];});});
    var t={i:i,name:r[ix.name],num:r[ix.num]||'',src:r[ix.src],mi:r[ix.mi],uses:r[ix.uses]||'',gain:r[ix.gain],hi:r[ix.hi],lo:r[ix.lo],
      diff:ix.diff!=null?r[ix.diff]:null,line:r[ix.line],parts:parts,bb:bb,ok:true,
      prof:ix.prof!=null?r[ix.prof]:'',link:r[12]||'',act:r[13]||'',dif:r[14]||'',loss:r[15]==null?null:r[15],
      blurb:r[16]||'',rank:r[17]||null,pid:r[18]||'',ptype:r[19]||''};
    // your trails: [12] source page, [13] hike | mtb, [14] Trailforks difficulty, [15] descent (ft);
    // PNW 1000: [16] blurb, [17] rank in its area, [18] id, [19] out | loop
    t.lc=(t.name+' '+t.num).toLowerCase();return t;}
  function mineRows(){return readMine().map(function(m){var mtb=m.act==='mtb';   // act: hike | mtb (older entries: hike)
    var loss=m.loss!=null?m.loss:window.WxDescent?window.WxDescent(m.prof||[]):null;   // older entries: from the profile
    return[m.name,'','mine',m.mi,mtb?'b':'h',m.gain,m.hi,m.lo,m.p,[],null,m.prof||[],m.link||'',mtb?'mtb':'hike',m.dif||'',loss];});}
  function p1kRows(){return window.WxP1K.list().map(function(h){
    return[h.name,'','p1k',h.mi,'h',h.gain,h.hi,h.lo,h.p,[],null,h.prof||[],'','hike','',null,h.blurb||'',h.rank||null,h.id,h.type];});}
  function features(){return{type:'FeatureCollection',features:T.map(function(t){return{type:'Feature',geometry:{type:'MultiLineString',coordinates:t.parts},
    properties:{i:t.i,lc:t.lc,src:t.src,act:t.act,dif:t.dif,mi:t.mi,gain:t.gain==null?-1:t.gain,hi:t.hi==null?-1:t.hi,
      b:t.uses.indexOf('b')>=0?1:0,r:t.uses.indexOf('r')>=0?1:0,m:t.uses.indexOf('m')>=0?1:0}};})};}
  function build(d){var ix={};d.fields.forEach(function(f,k){ix[f]=k;});
    var rows=d.trails.concat(mineRows()).concat(p1kRows());T=rows.map(function(r,i){return trail(r,ix,i);});}
  function addLayers(){
    map.addSource('trl',{type:'geojson',data:features(),tolerance:0.6});
    var before=opt.beforeId,mine=['==',['get','src'],'mine'],own=['match',['get','src'],['mine','p1k'],true,false];   // zoom must be the top-level input
    var w=['interpolate',['linear'],['zoom'],5,['case',own,0.9,0.5],9,['case',own,2.1,1.3],14,['case',own,4.8,3]];
    map.addLayer({id:'trl-line',type:'line',source:'trl',layout:{'line-join':'round','line-cap':'round',visibility:'none'},
      paint:{'line-color':['case',['==',['get','src'],'p1k'],P1K_C,['all',mine,['==',['get','act'],'mtb']],['match',['get','dif'],'green',DIF.green.c,'blue',DIF.blue.c,'black',DIF.black.c,'dblack',DIF.dblack.c,'access',DIF.access.c,MTB_C],
        mine,HIKE_C,'#1F3A52'],'line-width':w,'line-opacity':0.85}},before);   // your MTB trails by difficulty, your hikes raspberry
    map.addLayer({id:'trl-hover',type:'line',source:'trl',filter:['==',['get','i'],-1],layout:{'line-join':'round','line-cap':'round',visibility:'none'},
      paint:{'line-color':'#525D45','line-width':['interpolate',['linear'],['zoom'],5,2,14,5],'line-opacity':0.55}},before);
    map.addLayer({id:'trl-sel-case',type:'line',source:'trl',filter:['==',['get','i'],-1],layout:{'line-join':'round','line-cap':'round',visibility:'none'},
      paint:{'line-color':'#fff','line-width':['interpolate',['linear'],['zoom'],5,4,14,9]}},before);
    map.addLayer({id:'trl-sel',type:'line',source:'trl',filter:['==',['get','i'],-1],layout:{'line-join':'round','line-cap':'round',visibility:'none'},
      paint:{'line-color':'#525D45','line-width':['interpolate',['linear'],['zoom'],5,2.5,14,5.5]}},before);
    map.addLayer({id:'trl-hit',type:'line',source:'trl',layout:{visibility:'none'},paint:{'line-color':'#000','line-opacity':0,'line-width':14}},before);
    // the spot under the pointer on the selected trail's elevation profile
    map.addSource('trl-pt',{type:'geojson',data:{type:'FeatureCollection',features:[]}});
    map.addLayer({id:'trl-pt',type:'circle',source:'trl-pt',layout:{visibility:'none'},
      paint:{'circle-radius':6,'circle-color':'#525D45','circle-stroke-color':'#fff','circle-stroke-width':2}});
    // a click on a trail selects it; a click on empty map clears the selection
    map.on('click',function(e){if(!on)return;var f=map.queryRenderedFeatures(e.point,{layers:['trl-hit']})[0];
      if(f)select(f.properties.i,false);else deselect();});
    map.on('moveend',function(){if(on)list();});}
  function vis(v){['trl-line','trl-hover','trl-sel-case','trl-sel','trl-hit','trl-pt'].forEach(function(id){if(map.getLayer(id))map.setLayoutProperty(id,'visibility',v?'visible':'none');});}

  // ---------- filters (the panel's controls; without a panel everything shows) ----------
  function crit(){var c={uses:[]};if(!P)return c;
    c.q=$('ex-q').value.trim().toLowerCase();c.src=$('ex-src').value;
    var l=$('ex-len').value,g=$('ex-gain').value,h=$('ex-hi').value;
    if(l){l=l.split(',');c.len=[+l[0],+l[1]];}if(g){g=g.split(',');c.gain=[+g[0],+g[1]];}if(h)c.hi=+h;
    P.querySelectorAll('.ex-chips [aria-pressed=true]').forEach(function(b){c.uses.push(b.dataset.use);});return c;}
  function match(t,c){
    if(c.q&&t.lc.indexOf(c.q)<0)return false;
    if(c.src&&(c.src.indexOf('mine-')===0?(t.src!=='mine'||t.act!==c.src.slice(5)):t.src!==c.src))return false;
    if(c.len&&(t.mi<c.len[0]||t.mi>=c.len[1]))return false;
    if(c.gain&&(t.gain==null||t.gain<c.gain[0]||t.gain>=c.gain[1]))return false;
    if(c.hi&&(t.hi==null||t.hi<c.hi))return false;
    for(var i=0;i<c.uses.length;i++){var u=c.uses[i];if(u==='nm'){if(t.uses.indexOf('m')>=0)return false;}else if(t.uses.indexOf(u)<0)return false;}
    return true;}
  function mapFilter(c){var f=['all'];
    if(c.q)f.push(['in',c.q,['get','lc']]);if(c.src)f.push(c.src.indexOf('mine-')===0?['all',['==',['get','src'],'mine'],['==',['get','act'],c.src.slice(5)]]:['==',['get','src'],c.src]);
    if(c.len)f.push(['>=',['get','mi'],c.len[0]],['<',['get','mi'],c.len[1]]);
    if(c.gain)f.push(['>=',['get','gain'],c.gain[0]],['<',['get','gain'],c.gain[1]]);
    if(c.hi)f.push(['>=',['get','hi'],c.hi]);
    c.uses.forEach(function(u){f.push(u==='nm'?['==',['get','m'],0]:['==',['get',u],1]);});return f;}
  function apply(){var c=crit(),f=mapFilter(c);['trl-line','trl-hit'].forEach(function(l){if(map.getLayer(l))map.setFilter(l,f);});
    T.forEach(function(t){t.ok=match(t,c);});list();}

  // ---------- the panel: trails in view, the selected trail ----------
  function list(){if(!P||!T.length)return;var b=map.getBounds(),w=b.getWest(),e=b.getEast(),s=b.getSouth(),n=b.getNorth(),all=0,rows=[];
    T.forEach(function(t){if(!t.ok)return;all++;if(t.bb[2]<w||t.bb[0]>e||t.bb[3]<s||t.bb[1]>n)return;rows.push(t);});
    var k=$('ex-sort').value;
    rows.sort(k==='name'?function(a,b){return a.name.localeCompare(b.name);}:function(a,b){return (b[k]==null?-1:b[k])-(a[k]==null?-1:a[k]);});
    $('ex-count').innerHTML='<b>'+all.toLocaleString('en-US')+'</b> match';
    $('ex-inview').innerHTML='<b>'+rows.length.toLocaleString('en-US')+'</b> in view';
    var html=rows.slice(0,150).map(function(t){return '<li data-i="'+t.i+'" class="'+(t.i===sel?'sel ':'')+(t.src==='mine'||t.src==='p1k'?'mine':'')+'"'+(t.src==='mine'||t.src==='p1k'?' style="--mc:'+mineCol(t)+'"':'')+'><div class="n">'+esc(t.name)+
      (t.num?' <span>#'+esc(t.num)+'</span>':'')+'</div><div class="m">'+meta(t)+' \u00B7 '+agOf(t)+'</div></li>';}).join('');
    if(rows.length>150)html+='<li class="more">Zoom in to see the other '+(rows.length-150).toLocaleString('en-US')+'</li>';
    if(!rows.length)html='<li class="more">'+(all?'None of them in view. Zoom out to find them.':'None saved yet. Save one from AllTrails, onX or Trailforks with the extension, or add a GPX.')+'</li>';
    $('ex-list').innerHTML=html;}
  function deselect(){if(sel<0)return;sel=-1;
    ['trl-sel','trl-sel-case'].forEach(function(l){if(map.getLayer(l))map.setFilter(l,['==',['get','i'],-1]);});
    if(map.getSource('trl-pt'))map.getSource('trl-pt').setData({type:'FeatureCollection',features:[]});
    if(P){$('ex-card').hidden=true;P.querySelectorAll('.ex-list li.sel').forEach(function(li){li.classList.remove('sel');});}}
  function select(i,fly){var t=T[i];if(!t)return;sel=i;
    ['trl-sel','trl-sel-case'].forEach(function(l){map.setFilter(l,['==',['get','i'],i]);});
    if(fly)map.fitBounds([[t.bb[0],t.bb[1]],[t.bb[2],t.bb[3]]],{padding:90,maxZoom:14,pitch:50,duration:900});
    if(!P){if(window.openTrailForecast&&opt.onPick)opt.onPick(t);return;}
    var uses=t.uses.split('').filter(function(u){return USE[u];}).map(function(u){return '<span>'+USE[u]+'</span>';}).join('');
    if(t.diff)uses+='<span>'+esc(t.diff)+'</span>';
    var card=$('ex-card'),own=t.src==='mine'||t.src==='p1k';card.className='ex-card'+(own?' mine':'');card.style.setProperty('--mc',own?mineCol(t):'');
    card.innerHTML='<button class="ex-x" type="button" aria-label="Close">×</button><h3>'+esc(t.name)+'</h3><div class="ex-sub">'+(t.num?'Trail #'+esc(t.num)+' \u00B7 ':'')+agOf(t)+'</div>'+
      (t.blurb?'<p class="ex-blurb">'+esc(t.blurb)+'</p>':'')+
      '<div class="ex-stats"><div>'+(t.ptype==='out'?'Round trip':'Length')+'<b>'+t.mi.toFixed(1)+' mi</b></div><div>Gain<b>'+fmt(t.gain)+'\u2032</b></div>'+
      (t.act==='mtb'&&t.loss!=null?'<div>Descent<b>'+fmt(t.loss)+'\u2032</b></div>':'<div>High<b>'+fmt(t.hi)+'\u2032</b></div>')+'<div>Low<b>'+fmt(t.lo)+'\u2032</b></div></div>'+
      '<div class="ex-prof"></div>'+(uses?'<div class="ex-uses">'+uses+'</div>':'')+
      '<div class="ex-acts"><button class="ex-go" type="button">Forecast this trail</button>'+
      (own?'<button class="ex-garmin" type="button" title="Save the route as a GPX course for your Garmin">Send to Garmin</button>':'')+
      (t.src==='p1k'?'<button class="ex-del ex-gpx" type="button">Download GPX</button><span class="ex-credit">Route: \u00A9 OpenStreetMap contributors</span>':
       t.src==='mine'?(t.link?'<a target="_blank" rel="noopener" href="'+esc(t.link)+'">'+siteOf(t.link)+' \u2197</a>':'')+
        '<button class="ex-del" type="button">Remove</button>':'<a target="_blank" rel="noopener" href="'+allTrails(t.bb)+'">Nearby hikes on AllTrails \u2197</a>')+'</div>';
    card.hidden=false;
    chart(card.querySelector('.ex-prof'),t);
    if(t.src==='mine'&&!(t.prof&&t.prof.length))backfill(t,card);
    card.querySelector('.ex-go').onclick=function(){if(window.openTrailForecast)window.openTrailForecast(t.line,t.name+(t.num&&t.name.indexOf(t.num)<0?' (#'+t.num+')':''),t.link||'',t.src==='p1k'&&t.ptype==='out');};
    var del=card.querySelector('.ex-del:not(.ex-gpx)');if(del)del.onclick=function(){removeMine(t,del);};
    var gx=card.querySelector('.ex-gpx');if(gx)gx.onclick=function(){window.WxGPX(t.name,t.parts[0]);};
    var gm=card.querySelector('.ex-garmin');if(gm)gm.onclick=function(){window.WxGarmin(t.name,t.parts);};
    card.querySelector('.ex-x').onclick=deselect;
    P.querySelectorAll('.ex-list li.sel').forEach(function(li){li.classList.remove('sel');});
    var li=P.querySelector('.ex-list li[data-i="'+i+'"]');if(li)li.classList.add('sel');}
  // ---------- the selected trail's elevation profile, each mile coloured by its average grade ----------
  function lineMiles(p){var m=0;for(var i=1;i<p.length;i++){var a=p[i-1],b=p[i],la=(a[1]+b[1])/2*Math.PI/180;
    m+=Math.hypot((b[0]-a[0])*Math.cos(la),b[1]-a[1])*69.093;}return m;}
  function pointAt(p,mi){var m=0;for(var i=1;i<p.length;i++){var a=p[i-1],b=p[i],la=(a[1]+b[1])/2*Math.PI/180,
    s=Math.hypot((b[0]-a[0])*Math.cos(la),b[1]-a[1])*69.093;if(m+s>=mi){var f=s?(mi-m)/s:0;return[a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f];}m+=s;}
    return p[p.length-1];}
  function chart(el,t){var e=typeof t.prof==='string'?(t.prof?decodeInts(t.prof):[]):(t.prof||[]);
    if(e.length<2){el.innerHTML='';return;}
    var n=e.length,L=lineMiles(t.parts[0]),xs=e.map(function(_,i){return i===n-1?L:Math.min(i*0.1,L);});
    var W=300,H=128,pl=36,pr=6,pt=14,pb=16,lo=Math.min.apply(null,e),hi=Math.max.apply(null,e),span=Math.max(hi-lo,80);
    var y0=lo-span*0.04,y1=hi+span*0.14,X=function(v){return pl+v/L*(W-pl-pr);},Y=function(v){return H-pb-(v-y0)/(y1-y0)*(H-pt-pb);};
    var segs=[],svg='';
    for(var m=0;m*10<n-1;m++){var i0=m*10,i1=Math.min((m+1)*10,n-1),dx=xs[i1]-xs[i0];if(dx<0.05)continue;
      var g=(e[i1]-e[i0])/(dx*5280)*100,c=gradeOf(g),poly=[X(xs[i0])+','+(H-pb)];
      for(var i=i0;i<=i1;i++)poly.push(X(xs[i]).toFixed(1)+','+Y(e[i]).toFixed(1));poly.push(X(xs[i1])+','+(H-pb));
      segs.push({m:m,i0:i0,i1:i1,g:g,c:c});
      svg+='<polygon points="'+poly.join(' ')+'" fill="'+(c?c.c:'#E7E9EE')+'" stroke="var(--card)" stroke-width="1"/>';}
    svg+='<path d="M'+e.map(function(v,i){return X(xs[i]).toFixed(1)+','+Y(v).toFixed(1);}).join('L')+'" fill="none" stroke="var(--ink)" stroke-width="1.4" stroke-linejoin="round"/>';
    segs.forEach(function(s){if(!s.c||X(xs[s.i1])-X(xs[s.i0])<20)return;var top=Math.max.apply(null,e.slice(s.i0,s.i1+1));
      svg+='<text x="'+((X(xs[s.i0])+X(xs[s.i1]))/2).toFixed(1)+'" y="'+(Y(top)-4).toFixed(1)+'" text-anchor="middle">'+Math.round(s.g)+'%</text>';});
    svg+='<line x1="'+pl+'" x2="'+(W-pr)+'" y1="'+(H-pb)+'" y2="'+(H-pb)+'" stroke="var(--line)"/>'+
      '<text class="ax" x="'+(pl-4)+'" y="'+(Y(hi)+3).toFixed(1)+'" text-anchor="end">'+fmt(hi)+'′</text>'+
      '<text class="ax" x="'+(pl-4)+'" y="'+(Y(lo)+3).toFixed(1)+'" text-anchor="end">'+fmt(lo)+'′</text>'+
      '<text class="ax" x="'+pl+'" y="'+(H-3)+'">0</text><text class="ax" x="'+(W-pr)+'" y="'+(H-3)+'" text-anchor="end">'+L.toFixed(1)+' mi</text>'+
      '<line class="cur" x1="0" x2="0" y1="'+pt+'" y2="'+(H-pb)+'" stroke="var(--ink)" stroke-width="1" visibility="hidden"/>'+
      '<circle class="cur" r="3.5" fill="#525D45" stroke="var(--card)" stroke-width="1.5" visibility="hidden"/>'+
      '<rect x="'+pl+'" y="0" width="'+(W-pl-pr)+'" height="'+H+'" fill="transparent"/>';
    el.innerHTML='<div class="ex-prof-t">Elevation profile <span>from the low end · grade per mile of climb</span></div>'+
      '<svg viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Elevation profile of '+esc(t.name)+'">'+svg+'</svg>'+
      '<div class="ex-ptip" hidden></div><div class="ex-leg">'+GR.map(function(g){return '<span><i style="background:'+g.c+'"></i>'+g.k+' <em>'+g.r+'</em></span>';}).join('')+'</div>';
    var sv=el.querySelector('svg'),line=sv.querySelector('line.cur'),dot=sv.querySelector('circle.cur'),tipEl=el.querySelector('.ex-ptip');
    function at(ev){var r=sv.getBoundingClientRect(),vx=(ev.clientX-r.left)/r.width*W,mi=Math.max(0,Math.min(L,(vx-pl)/(W-pl-pr)*L));
      var i=Math.min(n-1,Math.round(mi/0.1)),v=e[i],s=segs.find(function(s){return i>=s.i0&&i<=s.i1&&(i<s.i1||s===segs[segs.length-1]);});
      line.setAttribute('x1',X(xs[i]));line.setAttribute('x2',X(xs[i]));dot.setAttribute('cx',X(xs[i]));dot.setAttribute('cy',Y(v));
      line.setAttribute('visibility','visible');dot.setAttribute('visibility','visible');
      tipEl.innerHTML='<b>'+xs[i].toFixed(1)+' mi</b> · '+fmt(v)+'′'+(s?' · mile '+(s.m+1)+': '+(s.g>=0?'':'−')+Math.abs(Math.round(s.g))+'% '+(s.c?s.c.k.toLowerCase():s.g<0?'downhill':'flat'):'');
      tipEl.hidden=false;
      var p=pointAt(t.parts[0],xs[i]);if(map.getSource('trl-pt'))map.getSource('trl-pt').setData({type:'Point',coordinates:p});}
    function off(){line.setAttribute('visibility','hidden');dot.setAttribute('visibility','hidden');tipEl.hidden=true;
      if(map.getSource('trl-pt'))map.getSource('trl-pt').setData({type:'FeatureCollection',features:[]});}
    // touch: tap or drag along the profile; it stays after the finger lifts (a tap elsewhere clears it)
    sv.addEventListener('pointermove',at);sv.addEventListener('pointerdown',at);
    sv.addEventListener('pointerleave',function(e){if(e.pointerType==='mouse')off();});
    window._exProfOff=off;   // one page-wide listener for all the profiles drawn over time
    if(!window._exProfDoc){window._exProfDoc=1;document.addEventListener('pointerdown',function(e){
      if(window._exProfOff&&!(e.target.closest&&e.target.closest('.ex-prof svg')))window._exProfOff();});}}
  // your trails saved before profiles existed: measure once (a few Mapbox terrain tiles), store, draw
  async function backfill(t,card){var box=card.querySelector('.ex-prof'),W=window.WxTrail;if(!W||!W.profile)return;
    box.innerHTML='<div class="ex-prof-t">Elevation profile <span>measuring…</span></div>';
    try{var pts=t.parts[0].map(function(q){return{lat:q[1],lon:q[0]};}),dense=await W.fillElevation(pts);
      t.prof=W.profile(dense);
      var m=readMine().find(function(x){return x.p===t.line&&(x.link||'')===t.link;});
      if(m){m=Object.assign({},m,{prof:t.prof});delete m.synced;window.WxMine.save(m);}
      if(sel===t.i)chart(box,t);}
    catch(e){box.innerHTML='<div class="ex-prof-t">Elevation profile <span>unavailable right now</span></div>';}}
  function refresh(){loadData().then(function(d){if(!map.getSource('trl'))return;build(d);map.getSource('trl').setData(features());apply();});}

  // ---------- your GPX trails (this browser only) ----------
  async function addGPX(file){var lab=P.querySelector('.ex-add'),keep=lab.lastChild.textContent;
    lab.classList.add('busy');lab.lastChild.textContent=' Reading '+file.name+'\u2026';
    try{var W=window.WxTrail;if(!W)throw new Error('the trail engine isn\u2019t loaded');
      var g=W.parseGPX(await file.text()),name=g.name||file.name.replace(/\.gpx$/i,'');
      var pts=await W.fillElevation(g.pts.map(function(p){return{lat:p.lat,lon:p.lon,ele:p.ele};})),st=W.trailStats(pts);
      var step=Math.max(1,Math.ceil(g.pts.length/1500)),keepPts=g.pts.filter(function(p,i){return i%step===0||i===g.pts.length-1;});
      var res=await window.WxMine.save({name:name,p:encode(keepPts),mi:Math.round(st.km*0.621371*10)/10,gain:Math.round(st.gain*3.28084),
        hi:Math.round(pts[st.hi].ele*3.28084),lo:Math.round(pts[st.lo].ele*3.28084),prof:W.profile?W.profile(pts):[],added:Date.now()});
      if(!res.local&&!res.cloud)throw new Error('this browser won\u2019t store it (private window or storage full)');
      if(res.error)syncMsg('Saved in this browser only for now: '+res.error);
      loadData().then(function(d){build(d);map.getSource('trl').setData(features());apply();
        var k=T.findIndex(function(x){return x.src==='mine'&&x.name===name;});select(k<0?T.length-1:k,true);});
    }catch(e){lab.lastChild.textContent=' Couldn\u2019t add it: '+(e.message||e);setTimeout(function(){lab.lastChild.textContent=keep;},5000);lab.classList.remove('busy');return;}
    lab.classList.remove('busy');lab.lastChild.textContent=keep;}
  async function removeMine(t,btn){var m=readMine().find(function(x){return x.p===t.line&&(x.link||'')===t.link;});if(!m)return;
    btn.disabled=true;btn.textContent='Removing…';
    try{await window.WxMine.remove(window.WxMine.key(m));}catch(e){btn.disabled=false;btn.textContent='Remove';syncMsg(e.message);return;}
    sel=-1;$('ex-card').hidden=true;['trl-sel','trl-sel-case'].forEach(function(l){map.setFilter(l,['==',['get','i'],-1]);});refresh();}
  // the sync line under "+ Add your GPX": connected, or how to connect this browser
  var GH_NEW='https://github.com/settings/personal-access-tokens/new';
  function syncUI(){var el=$('ex-sync');if(!el)return;
    el.innerHTML=window.WxMine.connected()
      ?(window.WxMine.error()?'<span class="ex-err">GitHub: '+esc(window.WxMine.error())+'</span> <button type="button" data-a="off">Disconnect</button>'
        :'<span class="ex-ok">☁ Saving to GitHub (private) · every device sees your trails</span> <button type="button" data-a="off">Disconnect</button>')
      :'Your trails are private. To see and save them in this browser, <button type="button" data-a="how">connect GitHub</button>'
        +'<div class="ex-how" hidden><ol><li><a target="_blank" rel="noopener" href="'+GH_NEW+'">Create a GitHub key ↗</a>: any name, expiration up to a year, '
        +'<b>Only select repositories</b> → wx-trails, <b>Repository permissions</b> → Contents → <b>Read and write</b>. Generate, copy.</li>'
        +'<li>Paste it here (kept in this browser only):</li></ol><div class="ex-keyrow"><input type="password" autocomplete="off" placeholder="github_pat_…" aria-label="GitHub key">'
        +'<button type="button" data-a="save">Connect</button></div></div>';}
  function syncMsg(t){var el=$('ex-sync');if(!el)return;var n=el.querySelector('.ex-msg');if(!n){n=document.createElement('div');n.className='ex-msg';el.appendChild(n);}n.textContent=t;}

  if(P){
    P.querySelectorAll('select').forEach(function(s){s.addEventListener('change',function(){if(!T.length)return;if(s.id==='ex-sort')list();else apply();});});
    var qt;$('ex-q').addEventListener('input',function(){clearTimeout(qt);qt=setTimeout(function(){if(T.length)apply();},200);});
    P.querySelectorAll('.ex-chips button').forEach(function(b){b.addEventListener('click',function(){
      b.setAttribute('aria-pressed',b.getAttribute('aria-pressed')==='true'?'false':'true');if(T.length)apply();});});
    $('ex-list').addEventListener('click',function(e){var li=e.target.closest('li[data-i]');if(li)select(+li.dataset.i,true);});
    $('ex-gpx').addEventListener('change',function(){var f=this.files[0];this.value='';if(f)addGPX(f);});
    syncUI();
    $('ex-sync').addEventListener('click',async function(e){var b=e.target.closest('button[data-a]');if(!b)return;var a=b.dataset.a,el=$('ex-sync');
      if(a==='how'){el.querySelector('.ex-how').hidden=false;el.querySelector('input').focus();}
      else if(a==='off'){window.WxMine.disconnect();syncUI();}
      else if(a==='save'){var v=el.querySelector('input').value.trim();if(!v)return;b.disabled=true;b.textContent='Checking…';
        try{await window.WxMine.connect(v);syncUI();syncMsg('Connected. Any trails saved only in this browser were added to GitHub.');}
        catch(err){b.disabled=false;b.textContent='Connect';syncMsg(err.message);}}});
    // another tab (the extension's forecast) saved a trail: fetch the list again
    window.addEventListener('storage',function(e){if(e.key===MINE_KEY&&ready)window.WxMine.load();});
  }
  // GitHub's list arrived or changed: redraw
  window.WxMine.on(function(){syncUI();if(ready)ready.then(refresh);});
  window.WxP1K.on(function(){if(ready)ready.then(refresh);});

  return{
    show:function(v){on=v;if(P){P.hidden=!v;P.parentNode.classList.toggle('trl',v);setTimeout(function(){map.resize();},0);}
      if(v&&!ready){ready=loadData().then(function(d){build(d);addLayers();apply();}).catch(function(){if(P)$('ex-count').textContent='Trail data isn\u2019t available in this build.';});
        window.WxMine.load();window.WxP1K.load();}
      if(ready)ready.then(function(){vis(on);if(on)list();});
      if(!v&&tip)tip.hidden=true;},
    // the map's mousemove: a trail under the pointer gets the tip (return true), else the weather does
    hover:function(e){if(!on||!map.getLayer('trl-hit'))return false;
      var f=map.queryRenderedFeatures(e.point,{layers:['trl-hit']})[0];
      if(!f){if(hov!==-1){hov=-1;map.setFilter('trl-hover',['==',['get','i'],-1]);map.getCanvas().style.cursor='';}return false;}
      var t=T[f.properties.i];if(hov!==t.i){hov=t.i;map.setFilter('trl-hover',['==',['get','i'],t.i]);}
      map.getCanvas().style.cursor='pointer';
      if(tip){tip.innerHTML='<b>'+esc(t.name)+'</b> \u00B7 '+meta(t);tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;}
      return true;}
  };
};
})();
"""


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    n = build(os.path.join(ROOT, "docs"), os.environ.get("MAPBOX_TOKEN"))
    print(f"{n} trails")
