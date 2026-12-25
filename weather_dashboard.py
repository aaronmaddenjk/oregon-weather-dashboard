"""
Oregon weather dashboard — generates docs/index.html.

Ported from weather_notebook_original.txt (Databricks). Removed:
  - the "Interactive Mapbox Explorer" cell (exploratory tool, not needed here)
  - the final "Export Notebook as Text File" cell (Databricks WorkspaceClient only)
  - the "7-Day AI Forecast Summary" card (called a Databricks-hosted Llama
    endpoint via mlflow.deployments, which doesn't exist outside Databricks)
  - all displayHTML(...) calls — we build strings and write a file instead

Data: ECMWF IFS HRES 9 km base, NOAA NBM temp/wind/gusts (replaced Meteoblue),
HRRR for today, WeatherNext 2 ensemble for predictability — all via Open-Meteo,
no keys needed. Only MAPBOX_TOKEN is required.

Run locally:
    pip install -r requirements.txt
    cp .env.example .env   # fill in your real keys
    python weather_dashboard.py
"""
import html
import itertools
import json
import shutil
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import copy
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

import http_cache
import widgets
http_cache.install()  # local runs reuse API responses for 3 h; off in GitHub Actions

import nws
import region
import snow_model
import verification
import fires
import smoke
import webcams
import snowpack
import trail_live
import trail_explorer
import sections
import tides
from snow_model import new_snow_in, rh_from_dew


def sun_times(lat, lon, day, tz):
    """(sunrise, sunset) as local datetimes for a date, NOAA's solar equations (~1 min)."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
           + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(dec)) - math.tan(la) * math.tan(dec)))
    midnight = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo("UTC"))
    rise = midnight + timedelta(minutes=720 - 4 * (lon + ha) - eqt)
    sset = midnight + timedelta(minutes=720 - 4 * (lon - ha) - eqt)
    return rise.astimezone(ZoneInfo(tz)), sset.astimezone(ZoneInfo(tz))


def moon_phase(when):
    """(name, emoji, illuminated fraction) from the mean synodic month."""
    days = (when.astimezone(ZoneInfo("UTC")) - datetime(2000, 1, 6, 18, 14, tzinfo=ZoneInfo("UTC"))).total_seconds() / 86400
    age = days % 29.530588
    frac = (1 - math.cos(2 * math.pi * age / 29.530588)) / 2
    names = [(1.85, "New moon", "\U0001F311"), (5.54, "Waxing crescent", "\U0001F312"), (9.23, "First quarter", "\U0001F313"),
             (12.92, "Waxing gibbous", "\U0001F314"), (16.61, "Full moon", "\U0001F315"), (20.30, "Waning gibbous", "\U0001F316"),
             (23.99, "Last quarter", "\U0001F317"), (27.68, "Waning crescent", "\U0001F318"), (99, "New moon", "\U0001F311")]
    for lim, name, em in names:
        if age < lim:
            return name, em, frac


def feels_like(t_f, wind_mph, dew_f=None):
    """'Feels like' (°F) the way the NWS gives it: wind chill at 50°F and below with wind over
    3 mph, heat index at 80°F and up, otherwise the air temperature."""
    if t_f is None:
        return None
    v = wind_mph or 0
    if t_f <= 50 and v > 3:
        return 35.74 + 0.6215 * t_f - 35.75 * v ** 0.16 + 0.4275 * t_f * v ** 0.16
    if t_f >= 80 and dew_f is not None:
        rh = rh_from_dew(t_f, dew_f)
        hi = 0.5 * (t_f + 61 + (t_f - 68) * 1.2 + rh * 0.094)   # the NWS simple form first...
        if hi >= 80:   # ...then the Rothfusz regression, as the NWS does
            hi = (-42.379 + 2.04901523 * t_f + 10.14333127 * rh - 0.22475541 * t_f * rh - 0.00683783 * t_f ** 2
                  - 0.05481717 * rh ** 2 + 0.00122874 * t_f ** 2 * rh + 0.00085282 * t_f * rh ** 2
                  - 0.00000199 * t_f ** 2 * rh ** 2)
        return max(t_f, hi)
    return t_f

load_dotenv()  # no-op in CI; GitHub Actions injects env vars directly

MAPBOX_TOKEN = os.environ["MAPBOX_TOKEN"]

OUTPUT_PATH = "docs/index.html"
FETCH_WORKERS = 4  # locations fetched in parallel; kept low to stay polite to Open-Meteo's rate limits


def nbm_overlay(h, lat, lon, ev, days):
    """Overwrite temp/wind/gusts in an hourly forecast dict with NOAA's National Blend
    of Models (2.5 km, statistically calibrated against observations). Replaces the
    old Meteoblue MOS overlay. Leaves `h` untouched for any hour NBM doesn't cover."""
    keys = ["temperature_2m", "wind_speed_10m", "wind_gusts_10m"]
    try:
        nb = requests.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": lat, "longitude": lon, "hourly": keys, "models": "ncep_nbm_conus",
            "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "timezone": "auto",
            "forecast_days": days, **ev}, timeout=30).json().get("hourly", {})
    except Exception as exc:
        print(f"  WARNING: NBM unavailable ({exc}) - keeping ECMWF temp/wind")
        return
    idx = {t: i for i, t in enumerate(nb.get("time", []))}
    for i, t in enumerate(h["time"]):
        j = idx.get(t)
        if j is None:
            continue
        for k in keys:
            v = (nb.get(k) or [None] * (j + 1))[j]
            if v is not None:
                h[k][i] = v


def ensemble_predictability(lat, lon, days):
    """Per-day predictability (0-100, keyed "YYYY-MM-DD") from Google DeepMind's
    WeatherNext 2 64-member ensemble: how tightly the members agree on the day's
    high temperature (55%) and on whether it rains (45%). {} if unavailable."""
    try:
        d = requests.get("https://ensemble-api.open-meteo.com/v1/ensemble", params={
            "latitude": lat, "longitude": lon, "hourly": ["temperature_2m", "precipitation"],
            "models": "google_weathernext2_ensemble", "temperature_unit": "fahrenheit",
            "precipitation_unit": "inch", "timezone": "auto", "forecast_days": days}, timeout=30).json()
        h = d["hourly"]
    except Exception as exc:
        print(f"  WARNING: WeatherNext ensemble unavailable ({exc}) - no predictability badges")
        return {}
    t_keys = [k for k in h if k.startswith("temperature_2m")]
    p_keys = [k for k in h if k.startswith("precipitation")]
    by_day = {}
    for i, t in enumerate(h["time"]):
        by_day.setdefault(t[:10], []).append(i)
    out = {}
    for day, ix in by_day.items():
        highs = [max(v for v in (h[k][i] for i in ix) if v is not None) for k in t_keys
                 if any(h[k][i] is not None for i in ix)]
        totals = [sum(h[k][i] or 0 for i in ix) for k in p_keys]
        if len(highs) < 2 or not totals:
            continue
        mean = sum(highs) / len(highs)
        sd = (sum((x - mean) ** 2 for x in highs) / len(highs)) ** 0.5
        temp_score = min(1, max(0, 1 - (sd - 1) / 6))          # 1°F spread -> 1, 7°F -> 0
        wet = sum(p >= 0.02 for p in totals) / len(totals)
        rain_score = abs(wet - 0.5) * 2                           # all agree -> 1, 50/50 split -> 0
        out[day] = round(100 * (0.55 * temp_score + 0.45 * rain_score) / 5) * 5
    return out


PROFILE_ELEVS_M = list(range(0, 4501, 150))  # elevation ladder for the 3D map layers

# ---- Base forecast: NWS, with our model blend as the fallback / background challenger ----

def merge_qpf(nws_pt, blend_series):
    """Hourly precip {time: in}: the NWS forecasters' QPF wherever they have it, our blend
    for any hour they don't (e.g. past the end of their 7-day grid)."""
    out = dict(blend_series or {})
    for t, v in ((nws_pt or {}).get("hourly") or {}).items():
        if "qpf_in" in v:
            out[t] = v["qpf_in"]
    return out


def nws_overlay(h, n, tshift):
    """Put the NWS forecast onto an Open-Meteo-style hourly dict for one location.
    tshift(time) is the °F to add to the NWS grid-box temperature to get this spot's
    (box elevation -> real elevation); dew point moves with it, keeping the depression."""
    if not n:
        return
    nh = n["hourly"]
    for i, t in enumerate(h["time"]):
        v = nh.get(t)
        if not v:
            continue
        if "temp_f" in v:
            s = tshift(t)
            h["temperature_2m"][i] = v["temp_f"] + s
            if "dew_f" in v:
                h["dew_point_2m"][i] = v["dew_f"] + s
        for key, col in (("wind_mph", "wind_speed_10m"), ("gust_mph", "wind_gusts_10m"), ("pop", "precipitation_probability"),
                         ("sky", "cloud_cover"), ("qpf_in", "precipitation")):
            if key in v and col in h:
                h[col][i] = v[key]


CLOUD_LAYERS = ("cloud_cover_low", "cloud_cover_mid", "cloud_cover_high")


def harmonize_clouds(h, alt=None):
    """Make the cloud-layer rows agree with the sky cover shown. The total is the NWS sky cover
    (nws_overlay), the layers come from ECMWF (or HRRR today), and on their own they often disagree
    (layers empty under a partly cloudy sky). Each hour the layers are scaled together until they
    add up to the total (random overlap: 1 - (1-low)(1-mid)(1-high)), keeping the model's split
    between low, mid and high. When ECMWF has no layers at all, the split is borrowed from `alt`
    ({time: (low, mid, high)}, Open-Meteo's best-match US models); if nobody has any, they stay
    empty and the Base row says Few / Scattered / Cloudy."""
    def total(v, k):
        p = 1.0
        for x in v:
            p *= 1 - min(1.0, k * x)
        return 1 - p
    for i, t in enumerate(h["time"]):
        sky = h["cloud_cover"][i]
        if sky is None:
            continue
        v = [(h[k][i] or 0) / 100 for k in CLOUD_LAYERS]
        if total(v, 1) < 0.05 and alt and t in alt:
            v = [(x or 0) / 100 for x in alt[t]]
        if total(v, 1) < 0.05:
            continue
        target, lo, hi = min(sky, 100) / 100, 0.0, 100.0
        for _ in range(40):   # total() rises with k: bisect for the scale that hits the sky cover
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if total(v, mid) < target else (lo, mid)
        for k, x in zip(CLOUD_LAYERS, v):
            h[k][i] = round(min(1.0, hi * x) * 100)


def alt_layers(hourly):
    """{time: (low, mid, high)} from an Open-Meteo hourly block that asked for the cloud layers."""
    if not hourly or "cloud_cover_low" not in hourly:
        return {}
    return {t: tuple(hourly[k][i] for k in CLOUD_LAYERS) for i, t in enumerate(hourly["time"])}


# ---- Mountain snow model: physics + blend weights live in snow_model.py ----

def blended_qpf(points, days):
    """Hourly precipitation (in) per point {time: inches}, blended across the
    (SNOTEL-verified) model weights in snow_model."""
    per_model = {}
    for m in snow_model.DEFAULT_WEIGHTS:
        try:
            d = requests.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": ",".join(str(p["lat"]) for p in points),
                "longitude": ",".join(str(p["lon"]) for p in points),
                "hourly": "precipitation", "models": m, "precipitation_unit": "inch",
                "timezone": "auto", "forecast_days": days}, timeout=60).json()
            locs = d if isinstance(d, list) else [d]
            per_model[m] = [dict(zip(l["hourly"]["time"], l["hourly"]["precipitation"])) for l in locs]
        except Exception:
            continue  # a missing model just drops out of the blend
    out = []
    for pi in range(len(points)):
        series = {}
        for t in sorted({t for m in per_model for t, v in per_model[m][pi].items() if v is not None}):
            series[t] = snow_model.blend({m: per_model[m][pi].get(t) for m in per_model})
        out.append(series)
    return out


def elevation_profile(waypoints, qpf, days=7, nws_pts=None, frame_hours=region.FRAME_HOURS):
    """Forecast across a ladder of elevations at the summit, which moves each mountain
    waypoint's temperature and wind to its own elevation - the same calculation as the Map tab (region.vertical_profile: NBM at the surface
    joined to GFS upper-air temperature/humidity/wind), evaluated at the mountain
    itself. One refinement over the Map's 25 km cells: precipitation is the blended
    QPF at each waypoint, interpolated by elevation between them, so the high-res
    models' own orographic gradient carries through. Returns per-day highs, new snow
    and gusts per level, or None."""
    n = len(PROFILE_ELEVS_M)
    pk = waypoints[0]
    nws_pts = nws_pts or [None] * len(waypoints)
    try:
        # surface = the summit's NWS grid box (forecasters' temperature/humidity/wind), GFS aloft
        times, H, z_s, G = region.point_inputs(pk["lat"], pk["lon"], days, nws_point=nws_pts[0])
        wp_elev = requests.get("https://api.open-meteo.com/v1/elevation", params={
            "latitude": ",".join(str(w["lat"]) for w in waypoints),
            "longitude": ",".join(str(w["lon"]) for w in waypoints)}, timeout=30).json()["elevation"]
    except Exception as exc:
        print(f"  WARNING: elevation profile unavailable ({exc}) - no map layers")
        return None

    order = sorted(range(len(waypoints)), key=lambda i: wp_elev[i])

    def qpf_at(i, z):
        # precip at elevation z: linear between the waypoints above/below, clamped at the ends
        t = times[i]
        vals = [(wp_elev[k], qpf[k].get(t) or 0) for k in order]
        if z <= vals[0][0]:
            return vals[0][1]
        for (z0, p0), (z1, p1) in zip(vals, vals[1:]):
            if z <= z1:
                return p0 + (p1 - p0) * (z - z0) / (z1 - z0) if z1 > z0 else p1
        return vals[-1][1]

    def crossing_ft(vals, target):
        # elevation (ft) where vals first reach `target` going up the ladder, interpolated
        for i, v in enumerate(vals):
            if v is None:
                continue
            prev = vals[i - 1] if i else None
            hit = v <= target if target == 32 else v >= target
            if hit:
                if i == 0 or prev is None or prev == v:
                    return round(PROFILE_ELEVS_M[i] * 3.28084)
                f = (target - prev) / (v - prev)
                return round((PROFILE_ELEVS_M[i - 1] + f * (PROFILE_ELEVS_M[i] - PROFILE_ELEVS_M[i - 1])) * 3.28084)
        return None

    # probe each waypoint's real elevation, and each waypoint's NWS grid-box elevation
    box_elev = [p["elev_m"] if p else z for p, z in zip(nws_pts, wp_elev)]
    prof = region.vertical_profile(times, H, z_s, G, qpf_at, PROFILE_ELEVS_M, probes=list(wp_elev) + box_elev,
                                   frame_hours=frame_hours)
    nw = len(waypoints)
    # °F to add to a waypoint's NWS box temperature to get its real elevation, hour by hour
    tshift = [{t: prof["probe_temp"][k][t] - prof["probe_temp"][nw + k][t] for t in prof["probe_temp"][k]}
              for k in range(nw)]
    by_day = OrderedDict()
    for i, t in enumerate(times):
        by_day.setdefault(t[:10], []).append(i)
    out = {"elev_m": PROFILE_ELEVS_M, "summit_m": wp_elev[0], "days": [], "total_snow": [0.0] * n,
           # hourly wind at each waypoint's elevation, for the forecast tables (not sent to the page)
           "_wp_wind": prof["probe_wind"][:nw], "_wp_gust": prof["probe_gust"][:nw], "_wp_tshift": tshift,
           "_wp_temp": prof["probe_temp"][:nw]}
    for di, label in enumerate(prof["labels"]):
        day_p = sum(qpf_at(i, wp_elev[0]) for i in by_day[prof["dates"][di]])
        for li in range(n):
            out["total_snow"][li] += prof["snow"][di][li]
        out["days"].append({
            "label": label,
            "high": [round(v, 1) for v in prof["hi"][di]],
            "snow": [round(v, 2) for v in prof["snow"][di]],
            "gust": [round(v) for v in prof["gust"][di]],
            "precip_in": round(day_p, 2),
            "freeze_ft": crossing_ft(prof["hi"][di], 32),
            "snow_level_ft": crossing_ft(prof["sfrac"][di], 0.5) if day_p >= 0.02 else None,
        })
    out["total_snow"] = [round(v, 2) for v in out["total_snow"]]
    # snapshots at every level (3-hourly; hourly for Mt Hood): temperature and gust at the hour, snow since midnight
    tz = ZoneInfo("America/Los_Angeles")
    out["frames"] = {
        "ts": [[int(datetime.strptime(f"{d} {hr:02d}", "%Y-%m-%d %H").replace(tzinfo=tz).timestamp() * 1000)
                for hr in frame_hours] for d in prof["dates"]],
        "temp": [[[round(v, 1) for v in fr] for fr in day] for day in prof["f_temp"]],
        "gust": [[[round(v) for v in fr] for fr in day] for day in prof["f_gust"]],
        "snow": [[[round(v, 2) for v in fr] for fr in day] for day in prof["f_snow"]],
        "day_snow": [[round(v, 2) for v in day] for day in prof["snow"]]}
    return out


# ---- Air quality / smoke: one regional grid, shown on the overview + 3D maps ----
AQ_BOUNDS = region.BOUNDS                  # all of Oregon + Washington (Map tab, trail maps)
AQ_STEP = 0.4                              # matches the CAMS global grid Open-Meteo serves here


def aqi_grid(days=4):
    """Daily-max US AQI on a regular lat/lon grid (rows north->south, like image rows),
    from Open-Meteo's air-quality API (CAMS, includes wildfire smoke). None on failure."""
    w, s, e, n = AQ_BOUNDS
    lons = [round(w + i * AQ_STEP, 2) for i in range(int(round((e - w) / AQ_STEP)) + 1)]
    lats = [round(n - j * AQ_STEP, 2) for j in range(int(round((n - s) / AQ_STEP)) + 1)]
    pts = [(la, lo) for la in lats for lo in lons]
    try:
        d = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", params={
            "latitude": ",".join(str(p[0]) for p in pts), "longitude": ",".join(str(p[1]) for p in pts),
            "hourly": "us_aqi", "timezone": "America/Los_Angeles", "forecast_days": days}, timeout=90).json()
        locs = d if isinstance(d, list) else [d]
        times = locs[0]["hourly"]["time"]
    except Exception as exc:
        print(f"  WARNING: air-quality grid unavailable ({exc}) - no AQI layer")
        return None
    by_day = OrderedDict()
    for i, t in enumerate(times):
        by_day.setdefault(t[:10], []).append(i)
    out = []
    for di, (date, ix) in enumerate(by_day.items()):
        vals, frames = [], [[] for _ in region.FRAME_HOURS]
        for l in locs:
            a = l["hourly"]["us_aqi"]
            v = [a[i] for i in ix if a[i] is not None]
            vals.append(round(max(v)) if v else None)
            at_hour = {int(times[i][11:13]): a[i] for i in ix}
            for f, hr in enumerate(region.FRAME_HOURS):   # 3-hourly snapshots for the Map tab
                frames[f].append(None if at_hour.get(hr) is None else round(at_hour[hr]))
        dt = datetime.strptime(date, "%Y-%m-%d")
        out.append({"label": "Today" if di == 0 else f"{dt:%a} {dt.day}", "aqi": vals, "frames": frames})
    h = AQ_STEP / 2
    return {"nx": len(lons), "ny": len(lats), "lat0": lats[0], "lon0": lons[0], "step": AQ_STEP,
            "coords": [[w - h, n + h], [e + h, n + h], [e + h, s - h], [w - h, s - h]], "days": out}


# Shared by every map: paints the grid into a tiny canvas that Mapbox stretches with
# linear resampling, so 45 km cells read as a smooth haze field rather than blocks.
AQ_JS = r"""
window.AQ=__AQ__;
window.AQL=(function(){
  if(!window.AQ)return null;
  var AQ=window.AQ, cache={};
  // EPA AQI colours; clean air stays nearly transparent so smoke is what stands out
  var S=[[0,[0,200,0,0.06]],[50,[0,200,0,0.16]],[75,[245,225,0,0.30]],[125,[255,126,0,0.42]],[175,[235,20,20,0.50]],[250,[143,63,151,0.55]],[350,[126,0,35,0.60]]];
  function c(v){if(v<=S[0][0])return S[0][1];for(var i=1;i<S.length;i++){if(v<=S[i][0]){var f=(v-S[i-1][0])/(S[i][0]-S[i-1][0]),p=S[i-1][1],q=S[i][1];return [0,1,2,3].map(function(k){return p[k]+(q[k]-p[k])*f;});}}return S[S.length-1][1];}
  // h: index into the day's 3-hourly frames, or undefined/null for the day's worst hour
  function vals(d,h){return (h==null||!AQ.days[d].frames)?AQ.days[d].aqi:AQ.days[d].frames[h];}
  function image(d,h,strong){   // strong: every cell at 0.6 alpha (the Cities map's Air quality shading)
    var key=d+'-'+(h==null?'day':h)+(strong?'s':'');if(cache[key])return cache[key];
    var cv=document.createElement('canvas');cv.width=AQ.nx;cv.height=AQ.ny;
    var x=cv.getContext('2d'),im=x.createImageData(AQ.nx,AQ.ny),v=vals(d,h);
    for(var i=0;i<v.length;i++){var k=c(v[i]==null?0:v[i]);im.data[i*4]=k[0];im.data[i*4+1]=k[1];im.data[i*4+2]=k[2];im.data[i*4+3]=Math.round((strong?0.6:k[3])*255);}
    x.putImageData(im,0,0);return cache[key]=cv.toDataURL();
  }
  function at(lat,lon,d,h){var j=Math.min(AQ.ny-1,Math.max(0,Math.round((AQ.lat0-lat)/AQ.step))),i=Math.min(AQ.nx-1,Math.max(0,Math.round((lon-AQ.lon0)/AQ.step)));return vals(d,h)[j*AQ.nx+i];}
  function cat(v){return v<=50?'Good':v<=100?'Moderate':v<=150?'Unhealthy for sensitive groups':v<=200?'Unhealthy':v<=300?'Very unhealthy':'Hazardous';}
  function legend(d,lat,lon,place,h,hlabel){
    var v=at(lat,lon,d,h);
    return '<b>Air quality</b> · '+AQ.days[d].label+(h==null?' (worst hour)':' · '+hlabel)
      +'<div class="lyr-bar" style="background:linear-gradient(90deg,#00e400 0%,#00e400 12%,#ffff00 25%,#ff7e00 42%,#ff0000 58%,#8f3f97 80%,#7e0023 100%)"></div>'
      +'<div class="lyr-ticks"><span>0</span><span>100</span><span>200</span><span>300+ AQI</span></div>'
      +'<div class="lyr-note">'+(v==null?'No data here':place+': AQI '+v+' · '+cat(v))+'</div>';
  }
  function attach(map,before){
    map.addSource('aq',{type:'image',url:image(0),coordinates:AQ.coords});
    map.addLayer({id:'aq',type:'raster',source:'aq',layout:{visibility:'none'},paint:{'raster-resampling':'linear','raster-fade-duration':0}},before);
  }
  function show(map,d,on,h,strong){
    if(!map.getLayer('aq'))return;
    map.setLayoutProperty('aq','visibility',on?'visible':'none');
    if(on)map.getSource('aq').updateImage({url:image(d,h,strong),coordinates:AQ.coords});
  }
  function worst(d,h){   // the region's worst cell for a day / frame, so the legend can point at the smoke
    var v=vals(d,h),bi=-1;for(var i=0;i<v.length;i++)if(v[i]!=null&&(bi<0||v[i]>v[bi]))bi=i;
    return bi<0?null:{v:v[bi],lat:AQ.lat0-Math.floor(bi/AQ.nx)*AQ.step,lon:AQ.lon0+(bi%AQ.nx)*AQ.step};
  }
  return {legend:legend,attach:attach,show:show,at:at,cat:cat,worst:worst,days:AQ.days.length};
})();
"""


# Map tab: full-region explorer. Each pixel is coloured from the 4 surrounding forecast
# cells, evaluated at that pixel's own elevation (read from Mapbox terrain-RGB tiles), so
# freezing lines, snow lines and wind exposure follow the real terrain.
# ---- WxRadar: smooth radar for any Mapbox map (owner, 2026-10-26: "very smooth outlines, like Google Weather").
# Live NEXRAD (IEM n0q tiles: now and every 5 min back to 50 min) and NOAA HRRR forecast radar (IEM REFP tiles, by
# run): each frame's zoom-7 tiles over OR/WA are stitched on one canvas, softened (two box-blur passes on premultiplied
# colour, ~1.5 km) and given a smooth edge, then drawn as one canvas source with linear resampling. Frames are
# processed once (ImageBitmap cache, newest 16). Used by the Map tab (RegionLayers) and the Cities map.
RADAR_JS = r"""
window.WxRadar=(function(){
var Z=7,N=1<<Z;
function tx(lon){return Math.floor((lon+180)/360*N);}
function ty(lat){var r=lat*Math.PI/180;return Math.floor((1-Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2*N);}
function lonOf(x){return x/N*360-180;}
function latOf(y){var n=Math.PI-2*Math.PI*y/N;return 180/Math.PI*Math.atan(0.5*(Math.exp(n)-Math.exp(-n)));}
var X0=tx(-125.4),X1=tx(-116.0),Y0=ty(49.6),Y1=ty(41.4),W=(X1-X0+1)*256,H=(Y1-Y0+1)*256;
var COORDS=[[lonOf(X0),latOf(Y0)],[lonOf(X1+1),latOf(Y0)],[lonOf(X1+1),latOf(Y1+1)],[lonOf(X0),latOf(Y1+1)]];
var META='https://mesonet.agron.iastate.edu/data/gis/images/4326/hrrr/refd_1080.json',RUN=null,runP=null;
function run(){
  if(RUN&&Date.now()-RUN.checked<10*60000)return Promise.resolve(RUN);
  return runP||(runP=fetch(META,{cache:'no-store'}).then(function(r){return r.json();}).then(function(j){
    var t=Date.parse(j.model_init_utc);if(!isNaN(t))RUN={init:t,stamp:j.model_init_utc.replace(/[-:TZ]/g,'').slice(0,12),checked:Date.now()};
    runP=null;return RUN;}).catch(function(){runP=null;return RUN;}));}
function slot(){return Math.floor(Date.now()/300000);}   // live frames refresh every 5 minutes
function url(f,x,y){return f.kind==='obs'
  ?'https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913'+(f.off?'-m'+String(f.off).padStart(2,'0')+'m':'')+'/'+Z+'/'+x+'/'+y+'.png?b='+slot()
  :'https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/hrrr::REFP-F'+String(f.min).padStart(4,'0')+'-'+f.stamp+'/'+Z+'/'+x+'/'+y+'.png';}
function key(f){return f.kind==='obs'?'o'+f.off+'@'+slot():'h'+f.min+'@'+f.stamp;}
function tile(u){return new Promise(function(res){var i=new Image();i.crossOrigin='anonymous';
  i.onload=function(){res(i);};i.onerror=function(){res(null);};i.src=u;});}
function blur(a,w,h,r){   // separable box blur of premultiplied RGBA (Float32), in place
  var t=new Float32Array(a.length),d=2*r+1,x,y,i,o,s0,s1,s2,s3;
  for(y=0;y<h;y++){var row=y*w;s0=s1=s2=s3=0;
    for(x=-r;x<=r;x++){i=(row+Math.min(w-1,Math.max(0,x)))*4;s0+=a[i];s1+=a[i+1];s2+=a[i+2];s3+=a[i+3];}
    for(x=0;x<w;x++){o=(row+x)*4;t[o]=s0/d;t[o+1]=s1/d;t[o+2]=s2/d;t[o+3]=s3/d;
      var ia=(row+Math.min(w-1,x+r+1))*4,ib=(row+Math.max(0,x-r))*4;
      s0+=a[ia]-a[ib];s1+=a[ia+1]-a[ib+1];s2+=a[ia+2]-a[ib+2];s3+=a[ia+3]-a[ib+3];}}
  for(x=0;x<w;x++){s0=s1=s2=s3=0;
    for(y=-r;y<=r;y++){i=(Math.min(h-1,Math.max(0,y))*w+x)*4;s0+=t[i];s1+=t[i+1];s2+=t[i+2];s3+=t[i+3];}
    for(y=0;y<h;y++){o=(y*w+x)*4;a[o]=s0/d;a[o+1]=s1/d;a[o+2]=s2/d;a[o+3]=s3/d;
      var ja=(Math.min(h-1,y+r+1)*w+x)*4,jb=(Math.max(0,y-r)*w+x)*4;
      s0+=t[ja]-t[jb];s1+=t[ja+1]-t[jb+1];s2+=t[ja+2]-t[jb+2];s3+=t[ja+3]-t[jb+3];}}}
var CACHE={},ORDER=[];
function frame(f){
  var k=key(f);if(CACHE[k])return CACHE[k];
  CACHE[k]=(async function(){
    var cv=document.createElement('canvas');cv.width=W;cv.height=H;
    var g=cv.getContext('2d',{willReadFrequently:true}),jobs=[];
    for(var x=X0;x<=X1;x++)for(var y=Y0;y<=Y1;y++)(function(x,y){
      jobs.push(tile(url(f,x,y)).then(function(i){if(i)g.drawImage(i,(x-X0)*256,(y-Y0)*256);}));})(x,y);
    await Promise.all(jobs);
    var im=g.getImageData(0,0,W,H),px=im.data,n=W*H,a=new Float32Array(n*4),i;
    for(i=0;i<n;i++){var al=px[i*4+3]/255;a[i*4]=px[i*4]*al;a[i*4+1]=px[i*4+1]*al;a[i*4+2]=px[i*4+2]*al;a[i*4+3]=al;}
    blur(a,W,H,2);blur(a,W,H,2);
    for(i=0;i<n;i++){var A=a[i*4+3];if(A<0.03){px[i*4+3]=0;continue;}
      var e=A<0.14?0:A>0.42?1:(A-0.14)/0.28;e=e*e*(3-2*e);   // a smooth, rounded edge where the softened echo was ~1/4 covered
      px[i*4]=a[i*4]/A;px[i*4+1]=a[i*4+1]/A;px[i*4+2]=a[i*4+2]/A;px[i*4+3]=e*255;}
    g.putImageData(im,0,0);
    return window.createImageBitmap?createImageBitmap(cv):cv;})();
  ORDER.push(k);while(ORDER.length>16)delete CACHE[ORDER.shift()];
  return CACHE[k];}
// timeline(hours): live frames back to 50 min, then HRRR forecast frames (15 min apart for 6 h, then hourly)
function timeline(hours){return run().then(function(R){var now=Date.now(),out=[],end=now+hours*3600000;
  for(var o=50;o>=0;o-=5)out.push({kind:'obs',off:o,t:now-o*60000});
  if(R){var m=Math.max(15,Math.ceil((now-R.init)/900000)*15);
    while(m<=1080){var t=R.init+m*60000;if(t>end)break;if(t>now)out.push({kind:'hrrr',min:m,stamp:R.stamp,t:t});
      if(t-now<6*3600000)m+=15;else m=Math.floor(m/60)*60+60;}}
  return out;});}
function make(map,before){
  var cv=document.createElement('canvas');cv.width=W;cv.height=H;var g=cv.getContext('2d'),want=null;
  function ensure(){if(map.getSource('wxradar'))return;
    map.addSource('wxradar',{type:'canvas',canvas:cv,coordinates:COORDS,animate:false});
    map.addLayer({id:'wxradar',type:'raster',source:'wxradar',paint:{'raster-opacity':0.85,'raster-resampling':'linear','raster-fade-duration':0}},before);}
  function paint(bm){g.clearRect(0,0,W,H);if(bm)g.drawImage(bm,0,0);
    var src=map.getSource('wxradar');if(src){src.play();map.once('render',function(){src.pause();});map.triggerRepaint();}}
  return {
    show:function(f){
      if(!f){want=null;if(map.getLayer('wxradar'))map.setLayoutProperty('wxradar','visibility','none');return Promise.resolve();}
      var k=want=key(f);ensure();map.setLayoutProperty('wxradar','visibility','visible');
      return frame(f).then(function(bm){if(want===k)paint(bm);});},
    preload:function(f){if(f&&(f.kind==='obs'||f.kind==='hrrr'))frame(f);},
    timeline:timeline};}
make.run=run;make.timeline=timeline;
return make;})();
"""


REGION_JS = r"""
(function(){
var R=__DATA__, TOKEN='__TOKEN__', FIRES=__FIRES__, SMOKE=__SMOKE__;
if(!R){window.initRegionMap=function(){document.getElementById('regionmap').innerHTML='<p class="acc-empty" style="padding:20px">Region data was unavailable for this build.</p>';};return;}
function dec(s,T){var b=atob(s),u=new Uint8Array(b.length);for(var i=0;i<b.length;i++)u[i]=b.charCodeAt(i);return new T(u.buffer);}
var IDX=dec(R.index,Int16Array),TMP=dec(R.temp,Int8Array),SNW=dec(R.snow,Uint16Array),GST=dec(R.gust,Uint8Array),
    CLD=R.cloud?dec(R.cloud,Uint8Array):null;
var L=R.levels.length,D=R.days.length,LS=R.levels[1]-R.levels[0];
var RAMP={
  temp:{a:0.62,lo:-20,hi:100,step:0.5,S:[[-10,[75,44,127]],[5,[90,79,176]],[20,[79,127,201]],[29,[140,195,234]],[32,[250,252,255]],[35,[189,227,214]],[45,[124,196,122]],[60,[233,201,90]],[75,[242,154,59]],[90,[224,64,47]]],
        title:'Daily high',ticks:['-10°','32°','60°','90°F'],blo:-10,bhi:90},
  snow:{a:1,lo:0,hi:40,step:0.1,S:[[0,[255,255,255,0]],[0.1,[190,220,250,0.35]],[1,[150,195,245,0.6]],[3,[95,150,230,0.72]],[6,[60,100,210,0.8]],[12,[90,60,190,0.84]],[24,[150,50,170,0.88]]],
        title:'New snow',ticks:['0″','6″','12″','24″+'],blo:0,bhi:24},
  gust:{a:1,lo:0,hi:120,step:0.5,S:[[0,[255,255,255,0]],[12,[255,255,255,0]],[20,[250,232,150,0.42]],[30,[250,190,80,0.58]],[40,[240,130,50,0.68]],[55,[215,55,45,0.76]],[70,[150,40,120,0.8]],[90,[75,20,85,0.85]]],
        title:'Wind gusts on exposed terrain',ticks:['0','30','60','90 mph'],blo:0,bhi:90}
};
function mix(S,v,a){if(v<=S[0][0])return pick(S[0][1],a);for(var i=1;i<S.length;i++){if(v<=S[i][0]){var f=(v-S[i-1][0])/(S[i][0]-S[i-1][0]),p=pick(S[i-1][1],a),q=pick(S[i][1],a);return [0,1,2,3].map(function(k){return p[k]+(q[k]-p[k])*f;});}}return pick(S[S.length-1][1],a);}
function pick(c,a){return [c[0],c[1],c[2],c.length>3?c[3]:a];}
var LUT={};
function lut(l){if(LUT[l])return LUT[l];var r=RAMP[l],n=Math.round((r.hi-r.lo)/r.step)+1,t=new Uint8ClampedArray(n*4);
  for(var i=0;i<n;i++){var c=mix(r.S,r.lo+i*r.step,r.a);t[i*4]=c[0];t[i*4+1]=c[1];t[i*4+2]=c[2];t[i*4+3]=Math.round(c[3]*255);}return LUT[l]=t;}
// ---- RegionWash(kind): a soft, low-resolution picture of the grid at ground level, for the Cities
// map (one pixel per 25 km cell, stretched and smoothed by the map). kind: 'temp' (now), 'wind'
// (gusts now), 'rain' (next 24 h). Returns {url, coords, title, ticks, bar} or null. ----
var CEL=R.celev?dec(R.celev,Int16Array):null,WFR={},WNF=R.frame_hours.length;
var RAIN_S=[[0,[120,180,230,0]],[0.01,[150,200,240,0.25]],[0.1,[90,160,225,0.5]],[0.25,[50,120,210,0.62]],[0.5,[40,80,190,0.7]],[1,[90,50,170,0.76]],[2,[130,40,140,0.8]]];
function washFrame(d){if(!WFR[d])WFR[d]=fetch(R.frame_files[d]).then(function(r){return r.json();}).then(function(j){
  return{t:dec(j.t,Int8Array),g:dec(j.g,Uint8Array),p:j.p?dec(j.p,Uint16Array):null};}).catch(function(){delete WFR[d];return null;});return WFR[d];}
window.RegionWash=async function(kind){
  if(!CEL)return null;
  var now=Date.now(),d0=-1,f0=-1;   // the 3-hourly frame nearest now
  for(var d=0;d<D&&d0<0;d++)for(var f=0;f<WNF;f++)if(R.frame_ts[d][f]>=now-90*60000){d0=d;f0=f;break;}
  if(d0<0)return null;
  var fr=await washFrame(d0);if(!fr)return null;
  var rain=null;
  if(kind==='rain'){rain=new Float32Array(IDX.length);var need=8,d1=d0,f1=f0,got=[];   // the next 8 frames = 24 h
    while(need>0&&d1<D){var o=await washFrame(d1);if(!o||!o.p)break;got.push({o:o,f:f1});need--;f1++;if(f1>=WNF){f1=0;d1++;}}
    got.forEach(function(x){for(var c=0;c<rain.length;c++)rain[c]+=x.o.p[c*WNF+x.f]/100;});}
  var cv=document.createElement('canvas');cv.width=R.nx;cv.height=R.ny;
  var g=cv.getContext('2d'),im=g.createImageData(R.nx,R.ny),px=im.data;
  for(var gi=0;gi<R.nx*R.ny;gi++){var c=IDX[gi];if(c<0)continue;
    var fz=Math.max(0,Math.min(L-1,CEL[c]/LS)),i0=fz|0,i1=i0<L-1?i0+1:i0,t=fz-i0,b=(c*WNF+f0)*L,k;
    if(kind==='rain')k=mix(RAIN_S,rain[c],1);
    else if(kind==='wind')k=mix(RAMP.gust.S,fr.g[b+i0]+(fr.g[b+i1]-fr.g[b+i0])*t,1);
    else k=mix(RAMP.temp.S,fr.t[b+i0]+(fr.t[b+i1]-fr.t[b+i0])*t,0.55);
    px[gi*4]=k[0];px[gi*4+1]=k[1];px[gi*4+2]=k[2];px[gi*4+3]=Math.round(k[3]*255);}
  g.putImageData(im,0,0);
  function bar(S,lo,hi){var st=[];for(var i=0;i<=10;i++){var c2=mix(S,lo+(hi-lo)*i/10,0.9);st.push('rgba('+c2.slice(0,3).map(Math.round).join(',')+','+Math.max(0.15,c2[3])+') '+i*10+'%');}return 'linear-gradient(90deg,'+st.join(',')+')';}
  var L_={temp:{title:'Temperature now',ticks:['20°','40°','60°','80°F'],bar:bar(RAMP.temp.S,20,80)},
          wind:{title:'Wind gusts now',ticks:['0','20','40','60 mph'],bar:bar(RAMP.gust.S,0,60)},
          rain:{title:'Rain, next 24 h',ticks:['0','0.25','0.5','1″+'],bar:bar(RAIN_S,0,1)}}[kind];
  return{url:cv.toDataURL(),coords:CLD_COORDS_W,title:L_.title,ticks:L_.ticks,bar:L_.bar,t:R.frame_ts[d0][f0]};};
var CLD_COORDS_W=[[R.lon0-R.dlon/2,R.lat0+R.dlat/2],[R.lon0+(R.nx-0.5)*R.dlon,R.lat0+R.dlat/2],
                  [R.lon0+(R.nx-0.5)*R.dlon,R.lat0-(R.ny-0.5)*R.dlat],[R.lon0-R.dlon/2,R.lat0-(R.ny-0.5)*R.dlat]];
// RegionLayers(opt): a map with the Map tab's layers and controls. opt = {wrap (holds the
// .lyr-ctl / .lyr-leg / .rmap-tip / .rmap-busy controls), container, bounds, fit, maxBounds,
// onLoad(map)}. Used by the Map tab and the Trail Forecast tab; the decoded data above is shared.
window.RegionLayers=function(opt){
var Q=function(sel){return opt.wrap.querySelector(sel);},map=null,fireOn=false,trl=null,trlOn=false;
// st.d: day index (or 'total' for the 7-day snow total); st.h: null = whole day (high /
// total / peak), 0..7 = one of the 3-hourly frames. Both are driven by the time slider.
var st={l:'temp',d:0,h:null},NF=R.frame_hours.length,FR={},FRD={},cur=null,smode='cum';
function frames(d){   // one day's 3-hourly fields, fetched the first time they're viewed
  if(!FR[d])FR[d]=fetch(R.frame_files[d]).then(function(r){if(!r.ok)throw new Error(r.status);return r.json();})
    .then(function(j){return FRD[d]={d:d,t:dec(j.t,Int8Array),g:dec(j.g,Uint8Array),s:dec(j.s,Uint16Array),
                              c:j.c?dec(j.c,Uint8Array):null,p:j.p?dec(j.p,Uint16Array):null};})
    .catch(function(){delete FR[d];return null;});
  return FR[d];}

// ---- snow windows (Hourly mode): cumulative from now, or the 24 h ending at the slider time ----
// S(d,f) = snow from the start of day 0 through frame f of day d: whole days from the
// daily totals, plus that day's since-midnight amount at the frame.
function daySnow(c,d,i0,i1,t){var b=(c*(D+1)+d)*L;return (SNW[b+i0]+(SNW[b+i1]-SNW[b+i0])*t)/10;}
function S(c,d,f,i0,i1,t){var s=0;for(var k=0;k<d;k++)s+=daySnow(c,k,i0,i1,t);
  var o=FRD[d],b=(c*NF+f)*L;return o?s+(o.s[b+i0]+(o.s[b+i1]-o.s[b+i0])*t)/10:s;}
function snowWindow(c,fz){var i0=fz|0,i1=i0<L-1?i0+1:i0,t=fz-i0,end=S(c,st.d,st.h,i0,i1,t);
  if(smode==='24h')return st.d>0?end-S(c,st.d-1,st.h,i0,i1,t):end;
  var s0=TL[0]||{d:0,h:0};return Math.max(0,end-S(c,s0.d,s0.h,i0,i1,t));}
function snowDays(){   // frame files the current snow window needs
  if(st.l!=='snow'||st.h===null)return [];
  return [st.d,smode==='24h'?Math.max(0,st.d-1):(TL[0]?TL[0].d:0)];}

// ---- the time slider: one timeline per layer/mode, rebuilt when either changes ----
// hourly: every 3-hourly frame from now on; daily: one step per day; radar: the observed NEXRAD
// radar for the last 50 min (5-min steps, ending now), then HRRR's simulated radar hourly for its
// 18 h, then the model's own 3-hourly precipitation.
var TL=[],ti=0,mode='hourly',total=false,HR=null;
var WHEN=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',weekday:'short',day:'numeric',hour:'numeric'});
function when(t,withHour){   // "Thu 24, 2 PM" (Pacific time)
  var p={};WHEN.formatToParts(new Date(t)).forEach(function(x){p[x.type]=x.value;});
  return p.weekday+' '+p.day+(withHour?', '+p.hour+' '+p.dayPeriod:'');}
function buildTL(){
  var now=Date.now(),out=[],maxD=(st.l==='aq'&&window.AQL)?Math.min(D,window.AQL.days):D;
  if(st.l==='smoke'){
    if(SMOKE)SMOKE.times.forEach(function(t,k){if(t>=now-90*60000)out.push({kind:'smoke',k:k,t:t});});
    return out;}
  if(st.l==='radar'){
    obsFresh();for(var o=50;o>=0;o-=5)out.push({kind:'obs',off:o,t:now-o*60000});
    // forecast radar right after "now" (owner: it fell apart past the live frames - HRRR was hourly only, so
    // the first forecast frame was up to an hour away): 15-minute HRRR frames for the first 6 hours, then hourly
    if(HR){var m=Math.max(15,Math.ceil((now-HR.init)/900000)*15);
      while(m<=1080){var t=HR.init+m*60000;if(t>now)out.push({kind:'hrrr',min:m,t:t});
        if(t-now<6*3600000)m+=15;else m=Math.floor(m/60)*60+60;}}
    var last=out.length?out[out.length-1].t:now-2*3600000;
    for(var d=0;d<D;d++)for(var f=0;f<NF;f++)if(R.frame_ts[d][f]>last)out.push({kind:'model',d:d,h:f,t:R.frame_ts[d][f]});
  }else if(mode==='daily'){
    for(var d2=0;d2<maxD;d2++)out.push({d:d2,h:null,t:R.frame_ts[d2][0]});
  }else{
    for(var d3=0;d3<maxD;d3++)for(var f3=0;f3<NF;f3++)if(R.frame_ts[d3][f3]>=now-90*60000)out.push({d:d3,h:f3,t:R.frame_ts[d3][f3]});
  }
  return out;}
function retime(){   // rebuild the timeline, staying as close as possible to the current time
  var t=TL[ti]?TL[ti].t:Date.now();TL=buildTL();ti=0;
  var best=Infinity;TL.forEach(function(f,i){var dd=Math.abs(f.t-t);if(dd<best){best=dd;ti=i;}});
  var s=Q('.lyr-time input[type=range]');s.max=Math.max(0,TL.length-1);s.value=ti;}
function cellVal(c,fz){var i0=fz|0,i1=i0<L-1?i0+1:i0,t=fz-i0,b;
  if(st.l==='snow'&&st.h!==null)return snowWindow(c,fz);
  if(st.h!==null&&cur&&cur.d===st.d){b=(c*NF+st.h)*L;
    var A=st.l==='temp'?cur.t:cur.g;return A[b+i0]+(A[b+i1]-A[b+i0])*t;}
  if(st.l==='temp'){b=(c*D+st.d)*L;return TMP[b+i0]+(TMP[b+i1]-TMP[b+i0])*t;}
  if(st.l==='gust'){b=(c*D+st.d)*L;return GST[b+i0]+(GST[b+i1]-GST[b+i0])*t;}
  b=(c*(D+1)+(st.d==='total'?D:st.d))*L;return (SNW[b+i0]+(SNW[b+i1]-SNW[b+i0])*t)/10;}
// ---- cloud cover: a 2D field (no elevation), drawn as one small stretched image ----
function cloudVal(c){if(st.h!==null&&cur&&cur.d===st.d&&cur.c)return cur.c[c*NF+st.h];return CLD?CLD[c*D+st.d]:0;}
function cloudAt(lon,lat){
  var gy=(R.lat0-lat)/R.dlat,gx=(lon-R.lon0)/R.dlon,y0=Math.floor(gy),x0=Math.floor(gx),ty=gy-y0,tx=gx-x0,s=0,ws=0;
  for(var dy=0;dy<2;dy++){var y=y0+dy;if(y<0||y>=R.ny)continue;for(var dx=0;dx<2;dx++){var x=x0+dx;if(x<0||x>=R.nx)continue;
    var c=IDX[y*R.nx+x];if(c<0)continue;var w=(dy?ty:1-ty)*(dx?tx:1-tx);if(w<=0)continue;s+=w*cloudVal(c);ws+=w;}}
  return ws>0?s/ws:null;}
function cloudColor(v){var f=Math.max(0,Math.min(1,v/100));   // thin: pale haze -> overcast: grey-blue deck
  return [Math.round(236-86*f),Math.round(239-81*f),Math.round(244-72*f),Math.round(255*Math.pow(f,1.3)*0.78)];}
function cloudImage(){
  var cv2=document.createElement('canvas');cv2.width=R.nx;cv2.height=R.ny;
  var g=cv2.getContext('2d'),im=g.createImageData(R.nx,R.ny),px=im.data;
  for(var gi=0;gi<R.nx*R.ny;gi++){var c=IDX[gi];if(c<0)continue;var k=cloudColor(cloudVal(c));px[gi*4]=k[0];px[gi*4+1]=k[1];px[gi*4+2]=k[2];px[gi*4+3]=k[3];}
  g.putImageData(im,0,0);return cv2.toDataURL();}
var CLD_COORDS=[[R.lon0-R.dlon/2,R.lat0+R.dlat/2],[R.lon0+(R.nx-0.5)*R.dlon,R.lat0+R.dlat/2],
                [R.lon0+(R.nx-0.5)*R.dlon,R.lat0-(R.ny-0.5)*R.dlat],[R.lon0-R.dlon/2,R.lat0-(R.ny-0.5)*R.dlat]];
async function drawClouds(){
  if(!map||!map.getLayer('cld'))return;
  if(st.l!=='cloud'){map.setLayoutProperty('cld','visibility','none');return;}
  cur=st.h===null?null:await frames(st.d);
  map.getSource('cld').updateImage({url:cloudImage(),coordinates:CLD_COORDS});
  map.setLayoutProperty('cld','visibility','visible');}

// ---- smoke forecast (NOAA HRRR-Smoke guidance): hourly grayscale PNGs, one byte per pixel on a
// log scale, coloured here. Two fields: near-surface (ug/m3, what you breathe) and the whole
// column overhead (mg/m2: haze, dim sun, red sunsets) ----
var kmode='sfc';
var SMK={
  sfc:{S:[[0,[200,190,175,0]],[2,[200,190,175,0]],[5,[196,186,170,0.3]],[9,[205,180,130,0.45]],[20,[220,160,90,0.58]],[35.5,[215,115,60,0.68]],[55.5,[195,60,45,0.76]],[125.5,[140,30,70,0.82]],[225.5,[85,20,85,0.86]]],
       unit:'µg/m³',title:'Near-surface smoke',max:300,
       cat:function(v){return v<=9?'Good':v<=35.4?'Moderate':v<=55.4?'Unhealthy for sensitive groups':v<=125.4?'Unhealthy':v<=225.4?'Very unhealthy':'Hazardous';},
       note:'Smoke at breathing level · categories are the EPA’s PM2.5 levels'},
  vert:{S:[[0,[175,175,180,0]],[1,[175,175,180,0]],[3,[170,170,175,0.28]],[8,[165,160,150,0.42]],[20,[170,140,105,0.55]],[50,[160,105,70,0.66]],[120,[120,70,50,0.76]],[250,[75,45,40,0.84]]],
       unit:'mg/m²',title:'Smoke overhead (whole sky)',max:300,
       cat:function(v){return v<2?'Clear skies':v<8?'Light haze':v<25?'Hazy':v<60?'Smoky skies':v<150?'Thick smoke':'Very thick smoke';},
       note:'All the smoke in the sky: haze, dim sun, red sunsets · can be heavy aloft while the air below is clean'}};
var SLUT={},SIMG={};
function smokeVal(b){return Math.pow(2,b/SMOKE.q)-1;}
function slut(k){if(SLUT[k])return SLUT[k];var t=new Uint8ClampedArray(256*4);
  for(var b=0;b<256;b++){var c=mix(SMK[k].S,smokeVal(b),1);t[b*4]=c[0];t[b*4+1]=c[1];t[b*4+2]=c[2];t[b*4+3]=Math.round(c[3]*255);}return SLUT[k]=t;}
function smokeFrame(k,i){   // {g: grayscale bytes, url: coloured image, worst: {v,lon,lat}}, loaded once per file
  var key=k+i;if(SIMG[key])return SIMG[key];var f=SMOKE.files[k][i];if(!f)return Promise.resolve(null);
  return SIMG[key]=new Promise(function(res){var img=new Image();
    img.onload=function(){var w=SMOKE.w,h=SMOKE.h,c=document.createElement('canvas');c.width=w;c.height=h;var g=c.getContext('2d');g.drawImage(img,0,0);
      var im=g.getImageData(0,0,w,h),px=im.data,gray=new Uint8Array(w*h),t=slut(k),wi=0;
      for(var p=0;p<w*h;p++){var b=px[p*4];gray[p]=b;if(b>gray[wi])wi=p;px[p*4]=t[b*4];px[p*4+1]=t[b*4+1];px[p*4+2]=t[b*4+2];px[p*4+3]=t[b*4+3];}
      g.putImageData(im,0,0);
      var ll=smokeLL(wi%w,Math.floor(wi/w));res({g:gray,url:c.toDataURL(),worst:{v:smokeVal(gray[wi]),lon:ll[0],lat:ll[1]}});};
    img.onerror=function(){delete SIMG[key];res(null);};img.src=f;});}
function smokeLL(x,y){var B=SMOKE.bounds,m0=merc(B[0],B[3]),m1=merc(B[2],B[1]);return [B[0]+(x+0.5)/SMOKE.w*(B[2]-B[0]),latOf(m0[1]+(y+0.5)/SMOKE.h*(m1[1]-m0[1]))];}
function smokeAt(lon,lat,fr){var B=SMOKE.bounds,m0=merc(B[0],B[3]),m1=merc(B[2],B[1]),p=merc(lon,lat);
  var x=Math.floor((p[0]-m0[0])/(m1[0]-m0[0])*SMOKE.w),y=Math.floor((p[1]-m0[1])/(m1[1]-m0[1])*SMOKE.h);
  if(!fr||x<0||y<0||x>=SMOKE.w||y>=SMOKE.h)return null;return smokeVal(fr.g[y*SMOKE.w+x]);}
var smokeCur=null;
async function drawSmoke(){
  if(!map||!map.getLayer('smk'))return;
  var f=TL[ti];
  if(st.l!=='smoke'||!f||f.kind!=='smoke'){map.setLayoutProperty('smk','visibility','none');smokeCur=null;return;}
  var want=kmode+f.k,fr=await smokeFrame(kmode,f.k);
  if(!TL[ti]||kmode+TL[ti].k!==want)return;   // the slider moved on while this frame loaded
  smokeCur=fr;legend();
  if(!fr){map.setLayoutProperty('smk','visibility','none');return;}
  map.getSource('smk').updateImage({url:fr.url,coordinates:SMOKE.coords});
  map.setLayoutProperty('smk','visibility','visible');
  var nx=TL[ti+1];if(nx&&nx.kind==='smoke')smokeFrame(kmode,nx.k);}   // preload the next hour for smooth playback

// ---- forecast radar ----
// First 18 h: NOAA HRRR simulated radar with precipitation type (REFP: rain / mix / snow),
// live tiles from the Iowa Environmental Mesonet for the latest HRRR run.
var HRRR_META='https://mesonet.agron.iastate.edu/data/gis/images/4326/hrrr/refd_1080.json',sym=null;
function hrrrInit(){return fetch(HRRR_META,{cache:'no-store'}).then(function(r){return r.json();}).then(function(j){
  var t=Date.parse(j.model_init_utc);if(isNaN(t))return;
  var stamp=j.model_init_utc.replace(/[-:TZ]/g,'').slice(0,12);
  if(HR&&HR.stamp!==stamp&&map)map.getStyle().layers.forEach(function(l){if(l.id.slice(0,2)==='hr'){map.removeLayer(l.id);map.removeSource(l.id);}});   // a newer run: its own tiles
  HR={init:t,stamp:stamp,checked:Date.now()};}).catch(function(){if(HR)HR.checked=Date.now()-8*60000;});}   // (keep the run we have; try again soon)
function hrrrFresh(){   // radar on: make sure we're on the latest run (checked within 10 min)
  if(HR&&Date.now()-HR.checked<10*60000)return;
  var was=HR&&HR.stamp;hrrrInit().then(function(){if(st.l==='radar'&&(!was||(HR&&HR.stamp!==was))){retime();apply();}});}
function hrrrEnsure(min){
  var id='hr'+min;if(!HR||map.getLayer(id))return;
  map.addSource(id,{type:'raster',tileSize:256,attribution:'Forecast radar: NOAA HRRR via Iowa Environmental Mesonet',
    tiles:['https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/hrrr::REFP-F'+String(min).padStart(4,'0')+'-'+HR.stamp+'/{z}/{x}/{y}.png']});
  map.addLayer({id:id,type:'raster',source:id,paint:{'raster-opacity':0,'raster-fade-duration':0}},sym);}
// live + HRRR frames are drawn by WxRadar (smoothed); model frames by the pixel colouring below
var RAD=null;
function radarFrame(f){return !f?null:f.kind==='obs'?{kind:'obs',off:f.off}:f.kind==='hrrr'&&HR?{kind:'hrrr',min:f.min,stamp:HR.stamp}:null;}
function hrrrShow(frame){   // frame: the timeline entry to show, or null to hide
  if(!map||!window.WxRadar)return;
  if(!RAD)RAD=window.WxRadar(map,sym);
  var f=radarFrame(frame);RAD.show(f);
  if(f)[TL[ti+1],TL[ti+2]].forEach(function(n){RAD.preload(radarFrame(n));});}   // neighbours preload for smooth playback
// ---- observed radar ----
// NEXRAD base-reflectivity composite (N0Q) from the Iowa Environmental Mesonet: now and every 5 min
// back to 50 min ago. Live tiles, so it needs no build; a new 5-min slot starts fresh layers.
var OBS_B=null;
function obsFresh(){var b=Math.floor(Date.now()/300000);if(b===OBS_B||!map)return;OBS_B=b;
  map.getStyle().layers.forEach(function(l){if(l.id.slice(0,2)==='nx'){map.removeLayer(l.id);map.removeSource(l.id);}});}
function obsEnsure(off){
  var id='nx'+off;if(off<0||off>50||map.getLayer(id))return;
  map.addSource(id,{type:'raster',tileSize:256,attribution:'Radar: NOAA NEXRAD via Iowa Environmental Mesonet',
    tiles:['https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913'+(off?'-m'+String(off).padStart(2,'0')+'m':'')+'/{z}/{x}/{y}.png?b='+OBS_B]});
  map.addLayer({id:id,type:'raster',source:id,paint:{'raster-opacity':0,'raster-fade-duration':0}},sym);}
function obsShow(frame){}   // (WxRadar draws the live frames too: hrrrShow)
// NEXRAD reflectivity (dBZ) in the N0Q tiles' colours, for the legend
var DBZ=[[5,'#04E9E7'],[15,'#019FF4'],[25,'#02FD02'],[35,'#FDF802'],[45,'#FD9500'],[55,'#FD0000'],[65,'#F800FD']];
// Beyond 18 h: the model's own 3-hourly precipitation drawn radar-style, in the same
// rain / mix / snow colours as HRRR's, decided by each pixel's elevation-adjusted temperature.
var RAIN=[[0.004,[214,239,208]],[0.02,[160,217,155]],[0.05,[115,196,118]],[0.1,[64,170,93]],[0.2,[34,138,68]],[0.35,[245,215,80]],[0.5,[240,130,50]],[1,[205,40,40]]],
    SNOWR=[[0.004,[205,232,244]],[0.02,[140,200,224]],[0.05,[78,166,196]],[0.1,[50,120,190]],[0.2,[60,72,172]],[0.4,[112,52,160]]],
    MIXR=[[0.004,[252,214,196]],[0.05,[252,194,170]],[0.2,[232,140,120]],[0.5,[200,90,90]]];
var RLUT={};
function rlut(k){if(RLUT[k])return RLUT[k];var S={rain:RAIN,snow:SNOWR,mix:MIXR}[k],t=new Uint8ClampedArray(501*4);
  for(var i=0;i<=500;i++){var c=mix(S,i*0.002,0.85);t[i*4]=c[0];t[i*4+1]=c[1];t[i*4+2]=c[2];t[i*4+3]=Math.round((i*0.002<0.02?0.6:0.85)*255);}
  return RLUT[k]=t;}
function ptype(T){return T<=31?'snow':T<34?'mix':'rain';}

function valueAt(lon,lat,z,get){   // get(cell, fractional level); defaults to the current layer
  get=get||cellVal;
  var gy=(R.lat0-lat)/R.dlat,gx=(lon-R.lon0)/R.dlon,y0=Math.floor(gy),x0=Math.floor(gx),ty=gy-y0,tx=gx-x0,
      fz=Math.max(0,Math.min(L-1,(z-R.levels[0])/LS)),s=0,ws=0;
  for(var dy=0;dy<2;dy++){var y=y0+dy;if(y<0||y>=R.ny)continue;var wy=dy?ty:1-ty;
    for(var dx=0;dx<2;dx++){var x=x0+dx;if(x<0||x>=R.nx)continue;var c=IDX[y*R.nx+x];if(c<0)continue;
      var w=wy*(dx?tx:1-tx);if(w<=0)continue;s+=w*get(c,fz);ws+=w;}}
  return ws>0?s/ws:null;}
// the model "radar" frames need the frame's precipitation (in / 3 h) and its temperature at elevation
function framePrecip(c){return cur&&cur.p?cur.p[c*NF+st.h]/100:0;}
function frameTemp(c,fz){var i0=fz|0,i1=i0<L-1?i0+1:i0,t=fz-i0,b=(c*NF+st.h)*L;return cur.t[b+i0]+(cur.t[b+i1]-cur.t[b+i0])*t;}

// ---- elevation tiles for colouring pixels: AWS Terrain Tiles (free, no token, so this
// doesn't count against Mapbox usage). 256 px "terrarium" PNGs, cached as Int16 metres.
var TS_PX=256,DEM={},DEMQ=[];
function dem(z,x,y){var k=z+'/'+x+'/'+y;if(DEM[k])return DEM[k];
  DEM[k]=new Promise(function(res){var img=new Image();img.crossOrigin='anonymous';
    img.onload=function(){var c=document.createElement('canvas');c.width=c.height=TS_PX;var g=c.getContext('2d');g.drawImage(img,0,0,TS_PX,TS_PX);
      var d=g.getImageData(0,0,TS_PX,TS_PX).data,e=new Int16Array(TS_PX*TS_PX);
      for(var i=0;i<e.length;i++)e[i]=Math.round(d[i*4]*256+d[i*4+1]+d[i*4+2]/256-32768);res(e);};
    img.onerror=function(){res(null);};
    img.src='https://s3.amazonaws.com/elevation-tiles-prod/terrarium/'+z+'/'+x+'/'+y+'.png';});
  DEMQ.push(k);if(DEMQ.length>120)delete DEM[DEMQ.shift()];
  return DEM[k];}
function merc(lon,lat){var r=lat*Math.PI/180;return [(lon+180)/360,(1-Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2];}
var lastDem=null;
function elevAt(ll){   // metres at a lng/lat: the last render's AWS tiles, else Mapbox's terrain
  var p=merc(ll.lng,ll.lat);
  if(lastDem){var fx=p[0]*lastDem.n,fy=p[1]*lastDem.n,tx=Math.floor(fx),ty=Math.floor(fy),t=lastDem.T[ty*65536+tx];
    if(t)return t[Math.min(TS_PX-1,Math.floor((fy-ty)*TS_PX))*TS_PX+Math.min(TS_PX-1,Math.floor((fx-tx)*TS_PX))];}
  var z=map.queryTerrainElevation(ll,{exaggerated:false});return z===undefined?null:z;}
function latOf(y){var n=Math.PI-2*Math.PI*y;return 180/Math.PI*Math.atan(0.5*(Math.exp(n)-Math.exp(-n)));}

var cv=document.createElement('canvas'),busy=false,again=false,busyEl,tip,ctl,leg;
async function render(){
  // nothing to draw into until the style (and our overlay source) has loaded - e.g. if
  // Mapbox refuses the token - or while the map is hidden and has no size
  if(!map||!map.getSource('wxr')||!map.getCanvas().clientWidth)return;
  var mradar=st.l==='radar'&&TL[ti]&&TL[ti].kind==='model';
  var wx_on=st.l==='temp'||st.l==='snow'||st.l==='gust'||mradar;
  if(!wx_on){map.setLayoutProperty('wxr','visibility','none');return;}
  if(busy){again=true;return;}busy=true;busyEl.hidden=false;
  try{
    cur=st.h===null?null:await frames(st.d);
    await Promise.all(snowDays().map(frames));   // snow windows can span several days' files
    if(st.h!==null&&!cur){busyEl.textContent='Hourly data unavailable';return;}
    busyEl.textContent='Updating…';
    var b=map.getBounds(),W0=Math.max(b.getWest(),R.bounds[0]),E0=Math.min(b.getEast(),R.bounds[2]),S0=Math.max(b.getSouth(),R.bounds[1]),N0=Math.min(b.getNorth(),R.bounds[3]);
    if(W0>=E0||S0>=N0){map.setLayoutProperty('wxr','visibility','none');return;}
    var p0=merc(W0,N0),p1=merc(E0,S0),wx=p1[0]-p0[0],wy=p1[1]-p0[1];
    var W=Math.min(960,Math.round(map.getCanvas().clientWidth*0.9)),H=Math.round(W*wy/wx);
    if(H>960){H=960;W=Math.max(8,Math.round(H*wx/wy));}H=Math.max(8,H);
    var z=Math.max(4,Math.min(13,Math.ceil(Math.log2(W/wx/TS_PX)))),n=Math.pow(2,z);
    var tx0=Math.floor(p0[0]*n),tx1=Math.floor(p1[0]*n),ty0=Math.floor(p0[1]*n),ty1=Math.floor(p1[1]*n),keys=[],jobs=[];
    for(var ty=ty0;ty<=ty1;ty++)for(var tx=tx0;tx<=tx1;tx++){keys.push(ty*65536+tx);jobs.push(dem(z,tx,ty));}
    var got=await Promise.all(jobs),T={};keys.forEach(function(k,i){T[k]=got[i];});
    lastDem={T:T,n:n};   // hover reads elevation from the same tiles the colours came from
    var r=mradar?null:RAMP[st.l],tab=mradar?null:lut(st.l),nlut=tab?tab.length/4:0;
    cv.width=W;cv.height=H;var g=cv.getContext('2d'),im=g.createImageData(W,H),px=im.data;
    for(var j=0;j<H;j++){var my=p0[1]+(j+0.5)/H*wy,lat=latOf(my),fy=my*n,tyy=Math.floor(fy),py=Math.min(TS_PX-1,Math.floor((fy-tyy)*TS_PX));
      for(var i=0;i<W;i++){var mx=p0[0]+(i+0.5)/W*wx,fx=mx*n,txx=Math.floor(fx),t=T[tyy*65536+txx];if(!t)continue;
        var e=t[py*TS_PX+Math.min(TS_PX-1,Math.floor((fx-txx)*TS_PX))];if(e<=1)continue;   // sea
        var o=(j*W+i)*4,lon=mx*360-180,li,rt;
        if(mradar){   // precip rate (in/h) from the cells around; rain/mix/snow from temperature at this elevation
          var rate=valueAt(lon,lat,0,framePrecip);if(rate===null||(rate/=3)<0.004)continue;
          rt=rlut(ptype(valueAt(lon,lat,e,frameTemp)));li=Math.min(500,Math.round(rate/0.002))*4;
          px[o]=rt[li];px[o+1]=rt[li+1];px[o+2]=rt[li+2];px[o+3]=rt[li+3];continue;}
        var v=valueAt(lon,lat,e);if(v===null)continue;
        li=Math.max(0,Math.min(nlut-1,Math.round((v-r.lo)/r.step)))*4;
        px[o]=tab[li];px[o+1]=tab[li+1];px[o+2]=tab[li+2];px[o+3]=tab[li+3];}}
    g.putImageData(im,0,0);
    map.getSource('wxr').updateImage({url:cv.toDataURL(),coordinates:[[W0,N0],[E0,N0],[E0,S0],[W0,S0]]});
    map.setLayoutProperty('wxr','visibility','visible');
  }finally{busy=false;busyEl.hidden=true;if(again){again=false;render();}}
}
function legend(){
  if(st.l==='none'){leg.hidden=true;return;}
  var f=TL[ti],day=st.d==='total'?'Next 7 days':(f?when(f.t,st.h!==null||st.l==='radar'):'');
  if(st.l==='radar'&&f&&f.kind==='obs'){
    leg.innerHTML='<b>Live radar</b> · '+(f.off?f.off+' min ago':'now')
      +'<div class="lyr-bar" style="background:linear-gradient(90deg,'+DBZ.map(function(d){return d[1];}).join(',')+')"></div>'
      +'<div class="lyr-ticks"><span>Light</span><span>Moderate</span><span>Heavy</span></div>'
      +'<div class="lyr-note">Observed: NOAA NEXRAD radar composite, every 5 minutes. Slide right for the forecast.</div>';
    leg.hidden=false;return;}
  if(st.l==='radar'){
    var grad=function(S){return 'linear-gradient(90deg,'+S.map(function(s){return 'rgb('+s[1].join(',')+')';}).join(',')+')';};
    var hrrr=f&&f.kind==='hrrr';
    leg.innerHTML='<b>'+(hrrr?'Forecast radar':'Forecast precipitation')+'</b> · '+day
      +'<div class="lyr-pt"><span>Rain</span><div class="lyr-bar" style="background:'+grad(RAIN)+'"></div></div>'
      +'<div class="lyr-pt"><span>Mix</span><div class="lyr-bar" style="background:'+grad(MIXR)+'"></div></div>'
      +'<div class="lyr-pt"><span>Snow</span><div class="lyr-bar" style="background:'+grad(SNOWR)+'"></div></div>'
      +'<div class="lyr-ticks"><span></span><span>Light</span><span>Heavy</span></div>'
      +'<div class="lyr-note">'+(hrrr?'NOAA HRRR simulated radar, every 15 min for 6 h then hourly \u00b7 run of '+when(HR.init,true)
        :'Model precipitation blend, 3-hourly'+(HR?' (HRRR radar covers the first 18 h)':''))+'</div>';
    leg.hidden=false;return;}
  if(st.l==='smoke'){
    var K=SMK[kmode],L2=Math.log2(K.max+1),stops=[];for(var q=0;q<=20;q++){var v=Math.pow(2,q/20*L2)-1,c=mix(K.S,v,1);stops.push('rgba('+Math.round(c[0])+','+Math.round(c[1])+','+Math.round(c[2])+','+Math.max(0.12,c[3]).toFixed(2)+') '+(q*5)+'%');}
    var tk=[0,0.25,0.5,0.75,1].map(function(q){var v=Math.pow(2,q*L2)-1;return '<span>'+(v<10?v.toFixed(0):Math.round(v/5)*5)+(q===1?'+ '+K.unit:'')+'</span>';}).join('');
    var wv=smokeCur&&smokeCur.worst;
    leg.innerHTML='<b>'+K.title+'</b> · '+(f?when(f.t,true):'')+'<div class="lyr-bar" style="background:linear-gradient(90deg,'+stops.join(',')+')"></div><div class="lyr-ticks">'+tk+'</div>'
      +(wv&&wv.v>=(kmode==='sfc'?9:8)?'<div class="lyr-where">Worst: '+Math.round(wv.v)+' '+K.unit+' · '+K.cat(wv.v)+' <button class="lyr-go" data-go="'+wv.lon+','+wv.lat+'">Show</button></div>'
        :'<div class="lyr-note">'+(kmode==='sfc'?'Clean air across the region':'Clear skies across the region')+'</div>')
      +'<div class="lyr-src">'+K.note+' · NOAA smoke forecast</div>';
    leg.hidden=false;return;}
  if(st.l==='cloud'){
    var cb='linear-gradient(90deg,'+[0,25,50,75,100].map(function(v){var k=cloudColor(v);return 'rgba('+k[0]+','+k[1]+','+k[2]+','+Math.max(0.12,k[3]/255).toFixed(2)+') '+v+'%';}).join(',')+')';
    leg.innerHTML='<b>'+(st.h===null?'Cloud cover (day average)':'Cloud cover')+'</b> · '+day
      +'<div class="lyr-bar" style="background:'+cb+'"></div><div class="lyr-ticks"><span>Clear</span><span>50%</span><span>Overcast</span></div>'
      +'<div class="lyr-note">Hover the map for values at any spot</div>';
    leg.hidden=false;return;}
  if(st.l==='aq'){
    if(!window.AQL){leg.hidden=true;return;}
    // point at the worst air in the region - clean air is drawn nearly transparent, so
    // smoke at the edge of the view is otherwise easy to miss
    var w=window.AQL.worst(st.d,st.h),hl=st.h===null?'':when(f.t,true).split(', ').pop();
    leg.innerHTML=window.AQL.legend(st.d,w?w.lat:45.52,w?w.lon:-122.68,'Worst in region',st.h,hl)
      +(w&&w.v>50?'<div class="lyr-where">near '+w.lat.toFixed(1)+'°N '+Math.abs(w.lon).toFixed(1)+'°W <button class="lyr-go" data-go="'+w.lon+','+w.lat+'">Show</button></div>':'');
    leg.hidden=false;return;}
  var r=RAMP[st.l],stops=r.S.filter(function(s){return s[0]>=r.blo&&s[0]<=r.bhi;});
  var title=st.h===null?r.title:{temp:'Temperature',gust:'Wind gusts on exposed terrain',
    snow:smode==='24h'?'New snow, 24 h ending':'New snow since '+(TL[0]?when(TL[0].t,true):'now')+' →'}[st.l];
  var bar='linear-gradient(90deg,'+stops.map(function(s){var c=mix(r.S,s[0],Math.max(r.a,0.9));return 'rgba('+Math.round(c[0])+','+Math.round(c[1])+','+Math.round(c[2])+','+Math.max(0.25,c[3]).toFixed(2)+') '+((s[0]-r.blo)/(r.bhi-r.blo)*100).toFixed(1)+'%';}).join(',')+')';
  leg.innerHTML='<b>'+title+'</b> · '+day+'<div class="lyr-bar" style="background:'+bar+'"></div><div class="lyr-ticks">'+r.ticks.map(function(t){return '<span>'+t+'</span>';}).join('')+'</div><div class="lyr-note">Hover the map for values at any spot</div>';
  leg.hidden=false;
}
function apply(){
  var f=TL[ti],radar=st.l==='radar'||st.l==='smoke',totalOn=total&&st.l==='snow'&&mode==='daily';
  st.d=totalOn?'total':(f?f.d:0);st.h=f&&f.h!==undefined?f.h:null;
  ctl.querySelectorAll('[data-l]').forEach(function(b){b.classList.toggle('active',b.dataset.l===st.l);});
  ctl.querySelectorAll('[data-mode]').forEach(function(b){b.classList.toggle('active',b.dataset.mode===(radar?'hourly':mode));b.disabled=radar;});
  var tb=ctl.querySelector('[data-total]');tb.hidden=!(st.l==='snow'&&mode==='daily');tb.classList.toggle('active',totalOn);
  var sm=ctl.querySelector('.lyr-smode');sm.hidden=!(st.l==='snow'&&mode==='hourly');
  sm.querySelectorAll('[data-smode]').forEach(function(b){b.classList.toggle('active',b.dataset.smode===smode);});
  var km=ctl.querySelector('.lyr-kmode');if(km){km.hidden=st.l!=='smoke';
    km.querySelectorAll('[data-kmode]').forEach(function(b){b.classList.toggle('active',b.dataset.kmode===kmode);});}
  ctl.querySelector('.lyr-time').hidden=st.l==='none';
  var s=Q('.lyr-time input[type=range]');s.disabled=totalOn;s.value=ti;
  Q('.lyr-rtime').textContent=totalOn?'Next 7 days':f&&f.kind==='obs'?(f.off?'Live radar, '+f.off+' min ago':'Live radar, now'):f?when(f.t,mode==='hourly'||radar)+(f.kind==='hrrr'?' · HRRR':''):'';
  hrrrShow(st.l==='radar'?f:null);obsShow(st.l==='radar'?f:null);
  drawClouds();
  drawSmoke();
  tip.hidden=true;   // its text belongs to the previous layer/time until the mouse moves
  legend();
  if(window.AQL&&map)window.AQL.show(map,st.d==='total'?0:st.d,st.l==='aq',st.h);
  render();
}
// play: step along the timeline
var timer=null,playBtn;
function play(on){
  if(timer){clearInterval(timer);timer=null;}
  playBtn.textContent=on?'❚❚ Pause':'▶ Play';playBtn.classList.toggle('active',on);
  if(!on)return;
  if(total){total=false;}
  timer=setInterval(function(){ti=(ti+1)%Math.max(1,TL.length);apply();},1100);
}
function fireTip(e){
  if(!fireOn||!map.getLayer('fire-fill'))return false;
  var f=map.queryRenderedFeatures(e.point,{layers:['fire-fill','fire-dot']})[0];if(!f)return false;
  var p=f.properties,pct=(p.pct===null||p.pct===undefined||p.pct==='null')?'containment not reported':p.pct+'% contained';
  tip.innerHTML='<b>'+p.name+'</b> · '+Number(p.acres).toLocaleString('en-US')+' acres · '+pct+'<br><span style="opacity:.75">Perimeter mapped '+p.updated+'</span>';
  tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;return true;
}
function hover(e){
  if(trl&&trl.hover(e))return;   // a trail under the pointer takes the tip
  if(fireTip(e))return;
  if(st.l==='none'||(st.l==='radar'&&TL[ti]&&(TL[ti].kind==='hrrr'||TL[ti].kind==='obs'))){tip.hidden=true;return;}
  if(st.l==='radar'){   // model precipitation frames: rate and type at this spot
    var ze=elevAt(e.lngLat);if(ze===null||!cur){tip.hidden=true;return;}
    var rr=valueAt(e.lngLat.lng,e.lngLat.lat,0,framePrecip);rr=rr===null?0:rr/3;
    var ty=ptype(valueAt(e.lngLat.lng,e.lngLat.lat,ze,frameTemp));
    tip.innerHTML='<b>'+Math.round(ze*3.28084).toLocaleString('en-US')+'′</b> · '+(rr<0.004?'Dry':({rain:'Rain',mix:'Mix',snow:'Snow'})[ty]+' '+rr.toFixed(2)+'″/h water');
    tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;return;}
  if(st.l==='smoke'){var sv=smokeAt(e.lngLat.lng,e.lngLat.lat,smokeCur);if(sv===null){tip.hidden=true;return;}
    var K2=SMK[kmode];tip.innerHTML=(kmode==='sfc'?'Surface smoke ':'Smoke overhead ')+'<b>'+(sv<10?sv.toFixed(1):Math.round(sv))+' '+K2.unit+'</b> · '+K2.cat(sv);
    tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;return;}
  if(st.l==='cloud'){var cc=cloudAt(e.lngLat.lng,e.lngLat.lat);if(cc===null){tip.hidden=true;return;}
    tip.innerHTML='Cloud cover <b>'+Math.round(cc)+'%</b>';tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;return;}
  var z=elevAt(e.lngLat);
  if(z===null||z===undefined||z<=1){tip.hidden=true;return;}
  var ft=Math.round(z*3.28084).toLocaleString('en-US')+'′',txt;
  if(st.l==='aq'){var a=window.AQL&&window.AQL.at(e.lngLat.lat,e.lngLat.lng,st.d,st.h);txt=a==null?'No data':'AQI '+a+' · '+window.AQL.cat(a);}
  else{var v=valueAt(e.lngLat.lng,e.lngLat.lat,z);if(v===null){tip.hidden=true;return;}
    var day=st.h===null;
    txt=st.l==='temp'?(day?'High ':'')+Math.round(v)+'°F'
       :st.l==='snow'?'New snow '+v.toFixed(v<1?1:0)+'″'+(day?'':smode==='24h'?' in 24 h':' from now')
       :(day?'Peak gusts ~':'Gusts ~')+Math.round(v)+' mph';}
  tip.innerHTML='<b>'+ft+'</b> · '+txt;tip.style.left=e.point.x+'px';tip.style.top=e.point.y+'px';tip.hidden=false;
}
  busyEl=Q('.rmap-busy');tip=Q('.rmap-tip');ctl=Q('.lyr-ctl');leg=Q('.lyr-leg');
  mapboxgl.accessToken=TOKEN;
  map=new mapboxgl.Map(Object.assign({container:opt.container,style:'mapbox://styles/mapbox/outdoors-v12',projection:'mercator',maxPitch:70,
    bounds:opt.bounds,fitBoundsOptions:opt.fit},opt.maxBounds?{maxBounds:opt.maxBounds}:{}));
  map.addControl(new mapboxgl.NavigationControl({visualizePitch:true}),'top-right');
  map.on('load',function(){
    map.addSource('mapbox-dem',{type:'raster-dem',url:'mapbox://mapbox.mapbox-terrain-dem-v1',tileSize:512});
    map.setTerrain({source:'mapbox-dem',exaggeration:1.4});
    map.getStyle().layers.some(function(l){if(l.type==='symbol'){sym=l.id;return true;}});
    var blank=document.createElement('canvas');blank.width=blank.height=1;
    map.addSource('wxr',{type:'image',url:blank.toDataURL(),coordinates:[[R.bounds[0],R.bounds[3]],[R.bounds[2],R.bounds[3]],[R.bounds[2],R.bounds[1]],[R.bounds[0],R.bounds[1]]]});
    map.addLayer({id:'wxr',type:'raster',source:'wxr',paint:{'raster-fade-duration':0,'raster-resampling':'linear'}},sym);
    map.addSource('cld',{type:'image',url:blank.toDataURL(),coordinates:CLD_COORDS});
    map.addLayer({id:'cld',type:'raster',source:'cld',layout:{visibility:'none'},paint:{'raster-fade-duration':0,'raster-resampling':'linear'}},sym);
    if(window.AQL)window.AQL.attach(map,sym);
    if(SMOKE){map.addSource('smk',{type:'image',url:blank.toDataURL(),coordinates:SMOKE.coords});
      map.addLayer({id:'smk',type:'raster',source:'smk',layout:{visibility:'none'},paint:{'raster-fade-duration':0,'raster-resampling':'linear'}},sym);}
    if(FIRES){   // active wildfire perimeters (NIFC), an overlay that sits on top of any layer
      var pts={type:'FeatureCollection',features:FIRES.features.map(function(f){return{type:'Feature',properties:f.properties,geometry:{type:'Point',coordinates:[f.properties.lon,f.properties.lat]}};})};
      map.addSource('fires',{type:'geojson',data:FIRES,attribution:'Fire perimeters: NIFC WFIGS'});
      map.addSource('fire-pts',{type:'geojson',data:pts});
      map.addLayer({id:'fire-fill',type:'fill',source:'fires',layout:{visibility:'none'},paint:{'fill-color':'#E4572E','fill-opacity':0.38}},sym);
      map.addLayer({id:'fire-line',type:'line',source:'fires',layout:{visibility:'none'},paint:{'line-color':'#A8261B','line-width':['interpolate',['linear'],['zoom'],6,0.8,11,2]}},sym);
      // zoomed out, perimeters are specks: a dot per fire until they're big enough to see
      map.addLayer({id:'fire-dot',type:'circle',source:'fire-pts',maxzoom:8.5,layout:{visibility:'none'},
        paint:{'circle-color':'#E4572E','circle-radius':['interpolate',['linear'],['get','acres'],10,3.5,100000,8],'circle-stroke-color':'#fff','circle-stroke-width':1.5}});
      map.addLayer({id:'fire-name',type:'symbol',source:'fire-pts',minzoom:6.5,layout:{visibility:'none','text-field':['get','name'],'text-size':11,
        'text-font':['DIN Pro Medium','Arial Unicode MS Regular'],'text-offset':[0,1.1],'text-anchor':'top','text-optional':true},
        paint:{'text-color':'#8A1F14','text-halo-color':'#fff','text-halo-width':1.4}});
    }
    retime();apply();
    hrrrInit().then(function(){if(st.l==='radar'){retime();apply();}});   // HRRR run time, for the radar timeline
    setInterval(function(){if(st.l==='radar'&&!document.hidden)hrrrFresh();},10*60000);
    document.addEventListener('visibilitychange',function(){if(!document.hidden&&st.l==='radar')hrrrFresh();});
    if(opt.onLoad)opt.onLoad(map);
    // the Map tab (the one with the trail panel) opens with your trails on - hikes first (owner)
    if(opt.trailPanel&&!trlOn){var tb=ctl.querySelector('[data-trails]');if(tb)tb.click();}
    if(opt.trailPanel){   // the Map tab after a refresh: the layer and view you had
      var sl=WxState.get('mlayer'),lb=sl&&sl!==st.l&&ctl.querySelector('[data-l="'+sl+'"]');if(lb)lb.click();
      var mv=WxState.get('mview');if(mv&&mv.c)map.jumpTo({center:mv.c,zoom:mv.z,pitch:mv.p||0,bearing:mv.b||0});
      map.on('moveend',function(){var c=map.getCenter();
        WxState.set('mview',{c:[+c.lng.toFixed(4),+c.lat.toFixed(4)],z:+map.getZoom().toFixed(2),p:Math.round(map.getPitch()),b:Math.round(map.getBearing())});});}
  });
  map.on('moveend',render);
  map.on('mousemove',hover);
  map.getCanvas().addEventListener('mouseleave',function(){tip.hidden=true;});
  playBtn=ctl.querySelector('[data-tplay]');
  leg.addEventListener('click',function(ev){var b=ev.target.closest('[data-go]');if(!b)return;
    var p=b.dataset.go.split(',').map(Number);map.flyTo({center:p,zoom:Math.max(map.getZoom(),7.5),pitch:0,duration:1200});});
  Q('.lyr-time input[type=range]').addEventListener('input',function(){play(false);ti=+this.value;apply();});
  ctl.addEventListener('click',function(ev){var b=ev.target.closest('button');if(!b||b.disabled)return;
    if(b.dataset.tplay!==undefined){play(!timer);return;}
    if(b.dataset.trails!==undefined){trlOn=!trlOn;b.classList.toggle('active',trlOn);b.setAttribute('aria-pressed',trlOn);
      if(window.TrailsLayer){trl=trl||window.TrailsLayer(map,{panel:opt.trailPanel,tip:tip,beforeId:sym});trl.show(trlOn);}return;}
    if(b.dataset.fires!==undefined){fireOn=!fireOn;b.classList.toggle('active',fireOn);b.setAttribute('aria-pressed',fireOn);
      ['fire-fill','fire-line','fire-dot','fire-name'].forEach(function(id){if(map.getLayer(id))map.setLayoutProperty(id,'visibility',fireOn?'visible':'none');});return;}
    if(b.dataset.l){st.l=b.dataset.l;if(st.l==='none')play(false);if(st.l==='radar')hrrrFresh();retime();if(opt.trailPanel)WxState.set('mlayer',st.l);}
    if(b.dataset.mode){mode=b.dataset.mode;total=false;retime();}
    if(b.dataset.total!==undefined){total=!total;play(false);}
    if(b.dataset.smode){smode=b.dataset.smode;}
    if(b.dataset.kmode){kmode=b.dataset.kmode;}
    apply();});
  // remove(): drop the map and the controls' listeners (a fresh instance can reuse the controls)
  return{map:map,remove:function(){play(false);map.remove();[ctl,leg].forEach(function(n){n.replaceWith(n.cloneNode(true));});}};
};
window.REGION_BOUNDS=R.bounds;
window.initRegionMap=function(){
  window.regionMap=window.RegionLayers({wrap:document.getElementById('regionmap').parentNode,container:'regionmap',
    trailPanel:document.getElementById('ex-side'),
    // top padding keeps northern Washington clear of the layer / day / time controls
    bounds:[[R.bounds[0],R.bounds[1]],[R.bounds[2],R.bounds[3]]],fit:{padding:{top:130,bottom:20,left:20,right:20}},
    maxBounds:[[R.bounds[0]-4,R.bounds[1]-3],[R.bounds[2]+4,R.bounds[3]+3]]}).map;   // handy for debugging from the console
};
})();
"""


def pred_badge(pct):
    if pct is None:
        return ""
    tier, col = ("High", "#6BBF68") if pct >= 70 else ("Medium", "#FAA21B") if pct >= 40 else ("Low", "#ED1E29")
    return (f'<div class="pb" title="Predictability {pct}% ({tier}): how closely Google WeatherNext 2\'s '
            f'64 ensemble runs agree on this day\'s high and on rain"><i style="background:{col}"></i>{pct}%</div>')


def day_label(dt):
    # strftime("%a %-d") — "%-d" isn't supported on Windows
    return f"{dt:%a} {dt.day}".upper()


# ---------------------------------------------------------------------------
# Shared forecast helpers
# ---------------------------------------------------------------------------
def cloud_base_display(cb_m, c_low, c_mid, c_high, cloud_pct, temp_f, dew_f, vis_m, elev_ft):
    c_low=c_low or 0; c_mid=c_mid or 0; c_high=c_high or 0
    if cloud_pct<10: return "Clear"
    if cloud_pct<20 and c_low<10 and c_mid<15 and c_high<20: return "Few"
    # total cover is the NWS sky cover, the layers are ECMWF's: when the layers show nothing there's
    # no cloud to put a base under, so don't guess one from the dew point (owner saw bases under
    # empty cloud rows)
    if max(c_low, c_mid, c_high) <= 5:
        return "Few" if cloud_pct < 25 else "Scattered" if cloud_pct < 50 else "Cloudy"
    alt_ft=None; spread=max(0,temp_f-dew_f)
    if vis_m is not None and vis_m<1000 and c_low>10:
        alt_ft=max(0,(spread/4.4)*1000)+elev_ft
        if alt_ft<elev_ft+50: return "Fog"
    elif cb_m is not None and c_low>15: alt_ft=cb_m*3.28084+elev_ft
    elif c_low>15: alt_ft=(spread/4.4)*1000+elev_ft
    elif c_mid>15 and c_mid>=c_high: alt_ft=15000
    elif c_high>15: alt_ft=28000
    elif cloud_pct>=20:
        if cb_m is not None and c_low>10: alt_ft=cb_m*3.28084+elev_ft
        elif c_mid>5: alt_ft=15000
        elif c_high>5: alt_ft=28000
        else: alt_ft=(spread/4.4)*1000+elev_ft
    else: return "--"
    if alt_ft is None: return "--"
    if alt_ft<1000: return f"{int(round(alt_ft,-1))}\u2032"
    if alt_ft<10000: return f"{int(round(alt_ft,-2)):,}\u2032"
    return f"{int(round(alt_ft/1000))}k\u2032"

# ---- Condition icons: one SVG sprite, referenced via <use> everywhere ----
_CLOUD = "M7 18h10a4 4 0 0 0 0-8 5.5 5.5 0 0 0-10.6 1.5A3.3 3.3 0 0 0 7 18z"

def _sun(cx, cy, r, r1, r2):
    rays = "".join(
        f'<line x1="{cx + r1*math.cos(a):.2f}" y1="{cy + r1*math.sin(a):.2f}" '
        f'x2="{cx + r2*math.cos(a):.2f}" y2="{cy + r2*math.sin(a):.2f}"/>'
        for a in (i * math.pi / 4 for i in range(8)))
    return (f'<g stroke="#F29A0E" stroke-width="1.6" stroke-linecap="round">{rays}</g>'
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="#FAA21B"/>')

def _cloud(tf="", dark=False):
    fill, stroke = ("#D5D9E0", "#7D8392") if dark else ("#EEF0F4", "#9196A5")
    return (f'<path d="{_CLOUD}" transform="{tf}" fill="{fill}" stroke="{stroke}" '
            f'stroke-width="1.5" stroke-linejoin="round"/>')

def _drops(xs, y=18):
    return "".join(f'<line x1="{x}" y1="{y}" x2="{x-1}" y2="{y+3.5}" stroke="#4FB1BE" '
                   f'stroke-width="1.8" stroke-linecap="round"/>' for x in xs)

def _flakes(pts):
    out = ""
    for x, y in pts:
        out += (f'<g stroke="#7A5A99" stroke-width="1.3" stroke-linecap="round">'
                f'<line x1="{x-1.5}" y1="{y}" x2="{x+1.5}" y2="{y}"/>'
                f'<line x1="{x-.8}" y1="{y-1.3}" x2="{x+.8}" y2="{y+1.3}"/>'
                f'<line x1="{x-.8}" y1="{y+1.3}" x2="{x+.8}" y2="{y-1.3}"/></g>')
    return out

WX_SYMBOLS = {
    "clear":   ("Clear",         _sun(12, 12, 4.2, 6.6, 9)),
    "mostly":  ("Mostly sunny",  _sun(10, 10, 3.6, 5.8, 7.8) + _cloud("translate(9 9) scale(.6)")),
    "partly":  ("Partly cloudy", _sun(8, 7.5, 3, 4.8, 6.4) + _cloud("translate(1 3)")),
    "cloudy":  ("Cloudy",        _cloud("translate(0 1)")),
    "showers": ("Showers",       _sun(7.5, 6, 2.6, 4.2, 5.6) + _cloud("translate(1 -2)") + _drops([10, 15])),
    "rain":    ("Rain",          _cloud("translate(0 -2)", dark=True) + _drops([8, 12, 16])),
    "snow":    ("Snow",          _cloud("translate(0 -2)") + _flakes([(8, 19.5), (12, 21.5), (16, 19.5)])),
    "pdrop":   ("Chance of precipitation", '<path d="M12 3.5c3 4 5.5 7 5.5 10a5.5 5.5 0 0 1-11 0c0-3 2.5-6 5.5-10z" '
                                 'fill="currentColor" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>'),
    "wind":    ("Windy",         '<g fill="none" stroke="#6F7FD1" stroke-width="1.8" stroke-linecap="round">'
                                 '<path d="M3 9h11a2.5 2.5 0 1 0-2.5-2.5"/><path d="M3 13h15a2.8 2.8 0 1 1-2.8 2.8"/>'
                                 '<path d="M3 17h6"/></g>'),
}
# Row-label icons: single-color line drawings (stroke follows CSS `color`)
ROW_ICONS = {
    "temp":  '<path d="M10 4.5a2 2 0 0 1 4 0v9a4 4 0 1 1-4 0z"/><path d="M12 9v7.5"/>',
    "cloud": f'<path d="{_CLOUD}" transform="translate(0 1)"/>',
    "base":  '<path d="M3 20h18"/><path d="M12 19V8.5M8.5 12 12 8.5l3.5 3.5"/><path d="M4 5h3M10.5 5h3M17 5h3"/>',
    "wind":  '<path d="M3 9h11a2.5 2.5 0 1 0-2.5-2.5"/><path d="M3 13h15a2.8 2.8 0 1 1-2.8 2.8"/><path d="M3 17h6"/>',
    "chance": '<path d="M3 12a9 9 0 0 1 18 0z"/><path d="M12 12v6.5a2 2 0 0 1-4 0"/><path d="M12 3v-.5"/>',
    "drop":  '<path d="M12 3.5c3 4 5.5 7 5.5 10a5.5 5.5 0 0 1-11 0c0-3 2.5-6 5.5-10z"/>',
    "aqi":   '<path d="M3 8c2-1.5 4-1.5 6 0s4 1.5 6 0 4-1.5 6 0"/><path d="M3 12.5c2-1.5 4-1.5 6 0s4 1.5 6 0 4-1.5 6 0"/><path d="M3 17c2-1.5 4-1.5 6 0s4 1.5 6 0 4-1.5 6 0"/>',
    "eye":   '<path d="M2.5 12S6 6 12 6s9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z"/><circle cx="12" cy="12" r="2.6"/>',
    "depth": '<path d="M9 3v15.5M9 7h3M9 10.5h3M9 14h3"/><path d="M3 21c3-3.5 15-3.5 18 0"/>',
    "flake": '<path d="M12 3v18M4.2 7.5l15.6 9M4.2 16.5l15.6-9"/><path d="M10 4.5 12 6l2-1.5M10 19.5 12 18l2 1.5"/>',
    # navigation + header chrome
    "city":  '<path d="M3 21h18"/><path d="M5 21V10l5-3v14"/><path d="M10 21V4h9v17"/><path d="M13.5 8h2M13.5 11.5h2M13.5 15h2"/>',
    "peak":  '<path d="M2.5 20 9 8.5l3.5 6 2.5-4L21.5 20z"/><path d="M7.2 11.7 9 10.5l1.6 1.4"/>',
    "lift":  '<path d="M2.5 4.5l19 5"/><path d="M12 7v5.5"/><path d="M7.5 12.5h9"/><path d="M8.5 12.5v4.5h7v-4.5"/>',
    "chev":  '<path d="M6 9l6 6 6-6"/>',
    "target": '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/><circle cx="12" cy="12" r="1" fill="currentColor"/>',
    "map":   '<path d="M3 6.5 9 4l6 2.5 6-2.5v13.5L15 20l-6-2.5L3 20z"/><path d="M9 4v13.5M15 6.5V20"/>',
    "compass": '<circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2 5-5 2 2-5z"/>',
    "areas": '<rect x="3.5" y="3.5" width="7" height="7" rx="1.2"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.2"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.2"/><path d="m14 17.2 2.2 2.3 4.3-4.6"/>',
    "route": '<circle cx="6" cy="18.5" r="2"/><circle cx="18" cy="5.5" r="2"/><path d="M8 18.5h6.5a3 3 0 0 0 0-6h-5a3 3 0 0 1 0-6H16"/>',
}
WX_DEFS = ('<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>'
           + "".join(f'<symbol id="wx-{k}" viewBox="0 0 24 24">{body}</symbol>' for k, (_, body) in WX_SYMBOLS.items())
           + "".join(f'<symbol id="ri-{k}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
                     f'stroke-linecap="round" stroke-linejoin="round">{body}</symbol>' for k, body in ROW_ICONS.items())
           + '</defs></svg>')

def ri(name):
    return f'<svg class="rl" aria-hidden="true"><use href="#ri-{name}"/></svg>'

def condition_icon(ents):
    """Icon for a span of forecast entries (a day, or today so far).
    Precip beats sky; a wind mark is added when it's windy."""
    clouds = sum(e["clouds"] for e in ents) / len(ents)
    chance = max(e["precip"] for e in ents)
    rain = sum(e["precip_in"] for e in ents)
    snow = sum(e["snow_in"] for e in ents)
    if snow >= 0.2: kind = "snow"
    elif rain >= 0.1 and chance >= 50: kind = "rain"
    elif rain >= 0.02 and chance >= 30: kind = "showers"
    elif clouds < 10: kind = "clear"
    elif clouds < 40: kind = "mostly"
    elif clouds < 75: kind = "partly"
    else: kind = "cloudy"
    windy = max(e["wind"] for e in ents) >= 20 or max(e["gust"] for e in ents) >= 35
    label = WX_SYMBOLS[kind][0] + (" \u00B7 Windy" if windy else "")
    out = f'<svg class="wx"><use href="#wx-{kind}"/></svg>'
    if windy:
        out += '<svg class="wx wx-wind"><use href="#wx-wind"/></svg>'
    return f'<span class="wxi" role="img" aria-label="{label}" title="{label}">{out}</span>'

def precip_icon(p):
    # Filled drop that deepens with probability; 0% is a faint outline so columns stay aligned
    lvl = 0 if p == 0 else 1 if p < 30 else 2 if p < 60 else 3
    return f'<svg class="pd pd{lvl}"><use href="#wx-pdrop"/></svg>'

def cloud_puff(pct):
    # Soft blurred blob; neighbours bleed together into a continuous cloud field (Windy-style)
    if not pct or pct <= 5: return ""
    f = min(pct, 100) / 100
    r, g, b = (round(200 - 90*f), round(204 - 88*f), round(212 - 82*f))
    return f'<i class="cf" style="background:rgba({r},{g},{b},{0.25 + 0.65*f:.2f})"></i>'
def temp_bg(t):
    if t>=80: return "#ED1E29"
    if t>=70: return "#FAA21B"
    if t>=50: return "#6BBF68"
    if t>=35: return "#4FB1BE"
    return "#368994"
def wind_color(w):
    if w>=30: return "#ED1E29"
    if w>=20: return "#FAA21B"
    return "var(--ink)"
# US EPA AQI categories and their official colors (as used by AirNow / NWS)
AQI_CATS = [(50, "Good", "#00E400"), (100, "Moderate", "#FFFF00"),
            (150, "Unhealthy for sensitive groups", "#FF7E00"), (200, "Unhealthy", "#FF0000"),
            (300, "Very unhealthy", "#8F3F97"), (float("inf"), "Hazardous", "#7E0023")]
def aqi_html(val):
    # Category dot + plain number; the number only goes bold once air is actually unhealthy
    if val is None: return '<span style="color:var(--zero);">·</span>'
    name, col = next((n, c) for top, n, c in AQI_CATS if val <= top)
    num = f"<b>{val:.0f}</b>" if val > 100 else f"{val:.0f}"
    return f'<span title="AQI {val:.0f} · {name}"><span class="aqd" style="background:{col}"></span>{num}</span>'

def _base_ft(label, elev_m):
    """The table's Base text ("2,200′", "15k′", "Fog") as a number for the cloud chart (ft MSL / 100),
    so chart and table always agree; Clear / Few / Scattered / Cloudy have no base: None."""
    if not label:
        return None
    if label == "Fog":
        return round((elev_m or 0) * 3.28084 / 100)
    t = label.replace("′", "").replace(",", "")
    if t in ("15k", "28k"):   # the table's stand-ins for "mid cloud only" / "high cloud only", not a measured base
        return None
    try:
        return round(float(t[:-1]) * 10) if t.endswith("k") else round(float(t) / 100)
    except ValueError:
        return None


def hour_cols(h, n, bm, aq, now, elev_m, snow_obs=None):
    """Every forecast hour from now on for one spot, packed as columns for the page (the day-click
    charts): temp, feels, wind, gust, dir (degrees from), sky, p (in x1000), s (snow in x100),
    ty (one letter per hour: . r m s), pop, th (thunder %), aqi, uv, vis (mi x10), sl (snow level, ft/100).
    With snow_obs (SNOTEL depths near a volcano, snowpack.observed_depths) it also runs the snow
    depth estimate at this spot's elevation: sd (in x10) per hour. Returns (cols, depth_now_in)."""
    T = h["time"]
    nh = (n or {}).get("hourly", {})
    bi = {t: i for i, t in enumerate(bm.get("time", []))}
    ai = {t: i for i, t in enumerate(aq.get("time", []))}
    start = now.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00")
    ix = [i for i, t in enumerate(T) if t >= start]
    keys = ("temp", "feels", "wind", "gust", "dir", "sky", "p", "s", "pop", "th", "aqi", "uv", "vis", "sl",
            "cl", "cm", "ch", "cb")   # cloud layers (%, harmonized to the NWS sky) and cloud base (ft MSL / 100)
    c = {k: [] for k in keys}
    c["t0"] = T[ix[0]] if ix else start
    ty = ""
    depth = snowpack.initial_profile([elev_m or 0], snow_obs)[0] if snow_obs is not None else None
    settle, melt = snowpack.SETTLE_PER_STEP ** (1 / 3), snowpack.MELT_IN_PER_F / 3   # the 3-hourly rates, per hour
    sd, depth_now = [], depth

    def r(v, k=1):
        return None if v is None else round(v * k)

    def om(key, t):
        j = bi.get(t)
        return None if j is None else (bm.get(key) or [None] * (j + 1))[j]
    for i in ix:
        t = T[i]
        v = nh.get(t, {})
        tf, df = h["temperature_2m"][i], h["dew_point_2m"][i]
        p_h = (h.get("precipitation") or [0] * len(T))[i] or 0
        s_h, f_h = new_snow_in(p_h, tf, rh_from_dew(tf, df) if tf is not None and df is not None else None)
        w = h["wind_speed_10m"][i]
        c["temp"].append(r(tf)); c["feels"].append(r(feels_like(tf, w, df)))
        c["wind"].append(r(w)); c["gust"].append(r(h["wind_gusts_10m"][i]))
        c["dir"].append(r(v.get("wdir", om("wind_direction_10m", t))))
        c["sky"].append(r(h["cloud_cover"][i])); c["p"].append(r(p_h, 1000)); c["s"].append(r(s_h, 100))
        ty += "." if p_h < 0.005 else ("s" if f_h >= 0.8 else "m" if f_h > 0.2 else "r")
        c["pop"].append(r(h["precipitation_probability"][i])); c["th"].append(r(v.get("thunder")))
        j = ai.get(t)
        c["aqi"].append(r(aq["us_aqi"][j]) if j is not None and j < len(aq.get("us_aqi", [])) else None)
        c["uv"].append(r(om("uv_index", t)))
        vm = (h.get("visibility") or [None] * len(T))[i]
        c["vis"].append(None if vm is None else round(min(vm / 1609.34, 10) * 10))
        c["sl"].append(r(v.get("snowlvl_ft"), 0.01))
        cl, cm, ch = (h.get(k, [None] * len(T))[i] for k in CLOUD_LAYERS)
        c["cl"].append(r(cl)); c["cm"].append(r(cm)); c["ch"].append(r(ch))
        c["cb"].append(_base_ft(cloud_base_display((h.get("cloud_base") or [None] * len(T))[i], cl, cm, ch,
                                                   h["cloud_cover"][i] or 0, tf, df, vm, (elev_m or 0) * 3.28084), elev_m))
        if depth is not None:
            depth = max(0.0, (depth + s_h) * settle - max(0.0, (tf or 32) - 32) * melt)
            sd.append(round(depth * 10))
    c["ty"] = ty
    if depth is not None:
        c["sd"] = sd
    return c, depth_now


# ---------- the Cities forecast table (owner, 2026-10-06): one column per day, only what reads at a glance -
# the high/low as a range bar on a shared scale (so the week's trend shows, numbers riding the bar ends),
# chance of rain as a small fill bar, the amount, and wind gusts. Cloud layers, base and AQI live in the
# charts. cityTable() in CITY_JS draws the same markup for a searched town. ----------
CY_CSS = r"""
.cy-tbl { border-collapse:separate; border-spacing:0; }
.cy-tbl th { min-width:0; width:84px; white-space:normal; line-height:1.25; padding:9px 10px 9px 0; vertical-align:middle; font-size:12px; color:var(--mut); }
.cy-tbl td.dsum { min-width:70px; padding:9px 5px; vertical-align:middle; border-left:1px solid var(--soft); }
.cy-tbl tr + tr td.dsum, .cy-tbl tr + tr th { border-top:1px solid var(--soft); }
.cy-tbl td.wkd { background:var(--card2); }
.cy-tbl td.dsel { background:var(--accbg); }
.cy-tbl .dh { white-space:nowrap; }
.cy-tbl .dh b { font-size:12.5px; font-weight:800; letter-spacing:.05em; text-transform:uppercase; color:var(--ink); }
.cy-tbl .dh span { font-size:12.5px; font-weight:600; color:var(--mut2); }
.cy-tbl .dh .tt { display:block; width:fit-content; margin:3px auto 0; color:#fff; font-size:9px; font-weight:700; letter-spacing:.03em; }
.cy-art { display:flex; flex-direction:column; align-items:center; min-height:54px; margin:2px 0 0; }
.cy-art svg { width:68px; height:54px; overflow:visible; }
.cy-lab { font-size:10.5px; font-weight:600; color:var(--mut); white-space:nowrap; margin-top:1px; }
.cy-art .wx-fall { animation:wxfall 1.3s linear infinite; }
.cy-art .wx-blow { stroke-dasharray:14 14; animation:wxblow 2.2s ease-in-out infinite; }
@media (prefers-reduced-motion:reduce) { .cy-art * { animation:none !important; } }
.cy-plot { position:relative; height:96px; margin:20px auto 20px; width:44px; }
.cy-plot::before { content:""; position:absolute; left:50%; top:0; bottom:0; width:10px; margin-left:-5px; border-radius:5px; background:var(--soft); }
.cy-rng { position:absolute; left:50%; width:10px; margin-left:-5px; border-radius:5px; min-height:6px; }
.cy-rng b, .cy-rng em { position:absolute; left:50%; transform:translateX(-50%); font-variant-numeric:tabular-nums; white-space:nowrap; line-height:1; }
.cy-rng b { bottom:calc(100% + 4px); font-size:16px; font-weight:800; color:var(--ink); }
.cy-rng em { top:calc(100% + 4px); font-style:normal; font-size:13px; font-weight:600; color:var(--mut2); }
.cy-pop { display:flex; flex-direction:column; align-items:center; gap:4px; }
.cy-pop span { font-size:13.5px; font-weight:700; color:var(--rainink); font-variant-numeric:tabular-nums; }
.cy-pbar { width:52px; height:6px; border-radius:3px; background:var(--soft); overflow:hidden; }
.cy-pbar i { display:block; height:100%; border-radius:3px; background:#0E9AAE; }
.cy-pop.z span { color:var(--zero); font-weight:600; }
.cy-amt { font-size:14px; font-weight:700; font-variant-numeric:tabular-nums; }
.cy-amt.rain { color:var(--rainink); }
.cy-amt.snow { color:var(--snowink); }
.cy-amt small { display:block; font-size:10.5px; font-weight:600; color:var(--mut2); }
.cy-amt.none { color:var(--zero); font-weight:600; }
.cy-g { font-size:16px; font-weight:800; font-variant-numeric:tabular-nums; }
.cy-u { font-size:10.5px; font-weight:600; color:var(--mut2); margin-left:2px; }
.cy-w { font-size:11px; color:var(--mut2); margin-top:2px; font-variant-numeric:tabular-nums; }
"""


def gust_color(g):
    return "#D11A24" if g >= 45 else "#D9730D" if g >= 30 else "var(--ink)"


def cy_temp(hi, lo, t_lo, t_hi):
    """The day's high-low as a bar on the week's scale; the numbers ride the bar's ends."""
    top = (t_hi - hi) / (t_hi - t_lo) * 100
    bot = (lo - t_lo) / (t_hi - t_lo) * 100
    return (f'<div class="cy-plot"><div class="cy-rng" style="top:{top:.1f}%;bottom:{bot:.1f}%;'
            f'background:linear-gradient({temp_bg(hi)},{temp_bg(lo)})"><b>{hi:.0f}\u00b0</b><em>{lo:.0f}\u00b0</em></div></div>')


def cy_pop(p):
    p = round(p or 0)
    return (f'<div class="cy-pop{" z" if p == 0 else ""}"><div class="cy-pbar"><i style="width:{p}%;opacity:{0.35 + 0.65 * p / 100:.2f}"></i></div>'
            f'<span>{p}%</span></div>')


def cy_amt(rain, snow):
    if snow >= 0.05:
        return f'<div class="cy-amt snow">{snow:.1f}\u2033<small>snow</small></div>'
    if rain >= 0.005:
        return f'<div class="cy-amt rain">{rain:.2f}\u2033</div>'
    return '<div class="cy-amt none">\u2014</div>'


def cy_gust(g, w):
    return f'<span class="cy-g" style="color:{gust_color(g)}">{g:.0f}</span><span class="cy-u">mph</span><div class="cy-w">wind {w:.0f}</div>'


def _ent_hour(s):
    """'2pm' -> 14 (the table entries' time label)."""
    m = re.match(r"(\d+)(am|pm)", s or "")
    return int(m.group(1)) % 12 + (12 if m.group(2) == "pm" else 0) if m else 12


def cy_art(d):
    """A placeholder the page draws the day's weather art into (cyArt in CITY_JS)."""
    wx = json.dumps({"sky": round(d["sky"]), "r": round(d["rt"], 2), "s": round(d["st"], 1), "pop": round(d["mp"] or 0), "g": round(d["mg"] or 0)})
    return f"<div class=\"cy-art\" role=\"img\" data-wx='{wx}'></div>"


def city_rows(cd, uid):
    t_lo = min(d["lo"] for d in cd) - 3
    t_hi = max(d["hi"] for d in cd) + 3
    R = {"time": "", "temp": "", "pop": "", "amt": "", "gust": ""}
    for di, d in enumerate(cd):
        dd = datetime.strptime(d["dk"], "%Y-%m-%d")
        wk = " wkd" if dd.weekday() >= 5 else ""
        td = f'<td class="d{di} dsum{wk}" data-d="{di}" onclick="wxDay(\'{uid}\',{di})" title="Show this day in the charts">'
        tt = ' <span class="tt">TODAY</span>' if di == 0 else ""
        R["time"] += td + f'<div class="dh"><b>{dd:%a}</b> <span>{dd.day}</span>{tt}</div>{cy_art(d)}</td>'
        R["temp"] += td + cy_temp(d["hi"], d["lo"], t_lo, t_hi) + "</td>"
        R["pop"] += td + cy_pop(d["mp"]) + "</td>"
        R["amt"] += td + cy_amt(d["rt"], d["st"]) + "</td>"
        R["gust"] += td + cy_gust(d["mg"], d["mw"]) + "</td>"
    return R


def city_labels():
    return [("time", ""), ("temp", ri("temp") + "High / low"), ("pop", ri("chance") + "Chance of rain"),
            ("amt", ri("drop") + "Rain / snow"), ("gust", ri("wind") + "Wind gusts")]


def render_hike_forecast(waypoints, hike_name, uid, profile=None, qpf=None, nws_pts=None, snow_obs=None, city=False):
    """Returns (full_html, summary): the 7-day tables, and the first waypoint's today plus
    every waypoint's next 24 hours (for the chart panels) and all its hours (hour_cols, for the
    day-click charts). `profile` (from elevation_profile) moves temperature and wind to each
    waypoint's elevation; `qpf` (one series per waypoint) replaces ECMWF/HRRR precipitation;
    `snow_obs` (volcanoes) adds the estimated snow depth, a table row and the `sd` column."""
    c_lat=sum(w["lat"] for w in waypoints)/len(waypoints)
    c_lon=sum(w["lon"] for w in waypoints)/len(waypoints)
    pred={}   # (the WeatherNext predictability badges are gone, owner 2026-10-09)
    url="https://api.open-meteo.com/v1/forecast"
    all_fc=[]
    for wi,wp in enumerate(waypoints):
        lat,lon=wp["lat"],wp["lon"]
        pe=requests.get("https://api.open-meteo.com/v1/elevation",params={"latitude":lat,"longitude":lon}).json().get("elevation",[None])[0]
        ev={"elevation":pe} if pe is not None else {}
        d=requests.get(url,params={"latitude":lat,"longitude":lon,"hourly":["temperature_2m","dew_point_2m","cloud_cover","cloud_cover_low","cloud_cover_mid","cloud_cover_high","cloud_base","visibility","wind_speed_10m","wind_gusts_10m","precipitation","snowfall"],"temperature_unit":"fahrenheit","precipitation_unit":"inch","wind_speed_unit":"mph","timezone":"auto","forecast_days":7,"models":"ecmwf_ifs",**ev}).json()
        h=d["hourly"];tz=d.get("timezone","UTC");now=datetime.now(ZoneInfo(tz)).replace(tzinfo=None);elev_ft=d.get("elevation",0)*3.28084
        bm=requests.get(url,params={"latitude":lat,"longitude":lon,"hourly":["precipitation_probability","cloud_cover_low","cloud_cover_mid","cloud_cover_high","uv_index","wind_direction_10m"],"timezone":"auto","forecast_days":7,**ev}).json().get("hourly",{})
        h["precipitation_probability"]=bm.get("precipitation_probability",[0]*len(h["time"]))
        tr=requests.get(url,params={"latitude":lat,"longitude":lon,"hourly":["temperature_2m","dew_point_2m"],"temperature_unit":"fahrenheit","timezone":"auto","forecast_days":7,**ev}).json().get("hourly",{})
        if "temperature_2m" in tr and len(tr["temperature_2m"])==len(h["time"]):h["temperature_2m"]=tr["temperature_2m"];h["dew_point_2m"]=tr["dew_point_2m"]
        hr=requests.get(url,params={"latitude":lat,"longitude":lon,"hourly":["temperature_2m","dew_point_2m","cloud_cover","cloud_cover_low","cloud_cover_mid","cloud_cover_high","cloud_base","visibility","wind_speed_10m","wind_gusts_10m","precipitation","snowfall"],"temperature_unit":"fahrenheit","precipitation_unit":"inch","wind_speed_unit":"mph","timezone":"auto","forecast_days":2,"models":"gfs_hrrr",**ev}).json()
        hh=hr.get("hourly",{});hi={t:i for i,t in enumerate(hh.get("time",[]))};ts=now.strftime("%Y-%m-%d")
        for i,t in enumerate(h["time"]):
            if t.startswith(ts) and t in hi:
                j=hi[t]
                for k in ["temperature_2m","dew_point_2m","cloud_cover","cloud_cover_low","cloud_cover_mid","cloud_cover_high","cloud_base","visibility","wind_speed_10m","wind_gusts_10m","precipitation","snowfall"]:
                    if k in hh and j<len(hh[k]) and hh[k][j] is not None:h[k][i]=hh[k][j]
        nbm_overlay(h,lat,lon,ev,7)
        if qpf:  # precipitation for this waypoint: the NWS's, our blend where they have none
            for i,t in enumerate(h["time"]):
                if qpf[wi].get(t) is not None:h["precipitation"][i]=qpf[wi][t]
        # the NWS forecast is the base: temperature/dew point moved from its grid box to this
        # spot's real elevation (by the upper-air profile if we have one, else a standard lapse)
        n=(nws_pts or [None]*len(waypoints))[wi]
        if n:
            tsh=(profile or {}).get("_wp_tshift",[None]*len(waypoints))[wi] or {}
            std=region.STD_LAPSE_F_PER_M*((n["elev_m"] or 0)-(pe or 0))
            nws_overlay(h,n,lambda t,tsh=tsh,std=std:tsh.get(t,std))
        harmonize_clouds(h,alt_layers(bm))
        if profile and profile.get("_wp_gust"):
            # wind at this waypoint's own elevation, as on the maps: surface model near the
            # ground, free-air wind aloft - whichever is stronger
            pw,pg=profile["_wp_wind"][wi],profile["_wp_gust"][wi]
            for i,t in enumerate(h["time"]):
                if pg.get(t) is not None:h["wind_gusts_10m"][i]=max(h["wind_gusts_10m"][i] or 0,pg[t])
                if pw.get(t) is not None:h["wind_speed_10m"][i]=max(h["wind_speed_10m"][i] or 0,pw[t])
        vis=h.get("visibility",[None]*len(h["time"]))
        aq=requests.get("https://air-quality-api.open-meteo.com/v1/air-quality",params={"latitude":lat,"longitude":lon,"hourly":["us_aqi","pm2_5"],"timezone":"auto","forecast_days":7}).json().get("hourly",{})
        aqi_idx={t:i for i,t in enumerate(aq.get("time",[]))};aqi_l=aq.get("us_aqi",[])
        hrs,depth_now=hour_cols(h,n,bm,aq,now,pe,snow_obs)
        # the estimated snow depth at the end of each day (volcanoes): the table's Snow depth row
        day_sd={}
        if "sd" in hrs:
            t0=datetime.strptime(hrs["t0"],"%Y-%m-%dT%H:%M")
            for k,v in enumerate(hrs["sd"]):day_sd[(t0+timedelta(hours=k)).strftime("%Y-%m-%d")]=v/10
        entries=[];h24=[];prev_date=None;prev_inc=None;day_num=0;acc_p=acc_s=0
        for i,t in enumerate(h["time"]):
            dt=datetime.strptime(t,"%Y-%m-%dT%H:%M");dk=dt.strftime("%Y-%m-%d")
            if dk!=prev_date:day_num+=1;prev_date=dk
            # rain/snow accumulate over every hour a column covers (3 h after today), not just the displayed hour
            p_h=(h.get("precipitation") or [0]*len(h["time"]))[i] or 0
            t_h,d_h=h["temperature_2m"][i],h["dew_point_2m"][i]
            s_h,f_h=new_snow_in(p_h,t_h,rh_from_dew(t_h,d_h) if t_h is not None and d_h is not None else None)
            if day_num==1:
                if dt<now.replace(minute=0,second=0,microsecond=0):acc_p=acc_s=0;continue
            acc_p+=p_h;acc_s+=s_h
            if len(h24)<24:   # the next 24 hours, hour by hour (the Cities charts)
                ty="" if p_h<0.005 else ("snow" if f_h>=0.8 else "mix" if f_h>0.2 else "rain")
                h24.append({"t":dt.strftime("%a %I%p").replace(" 0"," "),"temp":round(t_h or 0),
                            "feels":round(feels_like(t_h,h["wind_speed_10m"][i],d_h) or t_h or 0),
                            "wind":round(h["wind_speed_10m"][i] or 0),"gust":round(h["wind_gusts_10m"][i] or 0),
                            "sky":round(h["cloud_cover"][i] or 0),"p":round(p_h,3),"s":round(s_h,2),"ty":ty})
            if day_num!=1 and (dt.hour-2)%3!=0:continue
            is_new=dk!=prev_inc;prev_inc=dk
            tmp=h["temperature_2m"][i];dew=h["dew_point_2m"][i];cld=h["cloud_cover"][i]
            cl=h["cloud_cover_low"][i];cm=h["cloud_cover_mid"][i];ch=h["cloud_cover_high"][i]
            cb=h["cloud_base"][i];vm=vis[i]
            wnd=h["wind_speed_10m"][i];gst=h["wind_gusts_10m"][i]
            prc=h["precipitation_probability"][i]
            pi2,sn=acc_p,acc_s;acc_p=acc_s=0
            ai=aqi_idx.get(t);av=aqi_l[ai] if ai is not None and ai<len(aqi_l) else None
            entries.append({"time":dt.strftime("%I%p").lstrip("0").lower(),"date_lbl":day_label(dt),"date_key":dk,"temp":tmp,"clouds":cld,"cb":cloud_base_display(cb,cl,cm,ch,cld,tmp,dew,vm,elev_ft),"c_low":cl or 0,"c_mid":cm or 0,"c_high":ch or 0,"wind":wnd,"gust":gst,"precip":prc,"precip_in":pi2,"snow_in":sn,"aqi":av,"new_day":is_new,"day_num":day_num})
        days=OrderedDict()
        for e in entries:
            dk=e["date_lbl"]
            if dk not in days:days[dk]={"entries":[],"day_num":e["day_num"]}
            days[dk]["entries"].append(e)
        R={"time":"","temp":"","ch":"","cm":"","cl":"","cb":"","wind":"","precip":"","pa":"","aqi":""};cd=[]
        for di,(dk,dinfo) in enumerate(days.items()):
            ents=dinfo["entries"];nc=len(ents)
            hi2,lo2=max(e["temp"] for e in ents),min(e["temp"] for e in ents)
            mw,mg=max(e["wind"] for e in ents),max(e["gust"] for e in ents)
            mp=max(e["precip"] for e in ents);rt=sum(e["precip_in"] for e in ents);st=sum(e["snow_in"] for e in ents)
            aqis=[e["aqi"] for e in ents if e["aqi"] is not None];maq=max(aqis) if aqis else None
            ci=condition_icon(ents)
            dsk=[e["clouds"] or 0 for e in ents if 8<=_ent_hour(e["time"])<=17] or [e["clouds"] or 0 for e in ents]
            cd.append({"dk":ents[0]["date_key"],"hi":hi2,"lo":lo2,"mw":mw,"mg":mg,"mp":mp,"rt":rt,"st":st,"ci":ci,"pred":pred.get(ents[0]["date_key"]),"sky":sum(dsk)/len(dsk)})
            tt=' <span class="tt">TODAY</span>' if di==0 else ""
            S,D=f'd{di} dsum',f'd{di} ddet';oc=f'onclick="wxDay(\'{uid}\',{di})"'
            R["time"]+=f'<td class="{S}" colspan="{nc}" {oc}><div class="dl">{dk}{tt}</div><div class="ds-ci">{ci}</div></td>'
            for ei,e in enumerate(ents):
                dl=f'<div class="dl">{dk}{tt}</div>' if ei==0 else '';bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["time"]+=f'<td class="{D}" style="display:none;{bdr}">{dl}<div class="tl">{e["time"]}</div></td>'
            R["temp"]+=f'<td class="{S}" colspan="{nc}" {oc}><span class="tp" style="background:{temp_bg(hi2)}">{hi2:.0f}\u00B0</span> <span class="tp" style="background:{temp_bg(lo2)};opacity:0.7">{lo2:.0f}\u00B0</span></td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["temp"]+=f'<td class="{D}" style="display:none;{bdr}"><div class="tp" style="background:{temp_bg(e["temp"])}">{e["temp"]:.0f}\u00B0</div></td>'
            for band,key,avg,nm in [("ch","c_high",sum(e["c_high"] for e in ents)/nc,"High"),("cm","c_mid",sum(e["c_mid"] for e in ents)/nc,"Mid"),("cl","c_low",sum(e["c_low"] for e in ents)/nc,"Low")]:
                R[band]+=f'<td class="{S} cc" colspan="{nc}" {oc} title="{nm} cloud {avg:.0f}%">{cloud_puff(avg)}</td>'
                for ix,e in enumerate(ents):
                    bdr='border-left:1px solid var(--line);' if ix==0 else ''
                    R[band]+=f'<td class="{D} cc" style="display:none;{bdr}" title="{nm} cloud {e[key]:.0f}%">{cloud_puff(e[key])}</td>'
            bases=[e["cb"] for e in ents if e["cb"] not in ("Clear","Few","Scattered","Cloudy","--")]
            cbs=bases[0] if len(set(bases))<=1 and bases else ("Clear" if not bases else f"{bases[0]}\u2013{bases[-1]}")
            R["cb"]+=f'<td class="{S} cb" colspan="{nc}" {oc}>{html.escape(cbs)}</td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["cb"]+=f'<td class="{D} cb" style="display:none;{bdr}">{html.escape(e["cb"])}</td>'
            R["wind"]+=f'<td class="{S}" colspan="{nc}" {oc}><span style="color:{wind_color(mw)}">{mw:.0f}</span><span class="gs">({mg:.0f})</span></td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["wind"]+=f'<td class="{D}" style="display:none;{bdr}"><span style="color:{wind_color(e["wind"])}">{e["wind"]:.0f}</span><span class="gs">({e["gust"]:.0f})</span></td>'
            R["precip"]+=f'<td class="{S}" colspan="{nc}" {oc}>{precip_icon(mp)} {mp}%</td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["precip"]+=f'<td class="{D}" style="display:none;{bdr}">{precip_icon(e["precip"])} {e["precip"]}%</td>'
            if st>0.01:ps=f'<span style="color:var(--snowink);">\u2744 {st:.1f}"</span>'
            elif rt>0.005:ps=f'<span style="color:#4FB1BE;">{rt:.2f}"</span>'
            else:ps='<span style="color:var(--zero);">\u00b7</span>'
            R["pa"]+=f'<td class="{S} pa" colspan="{nc}" {oc}>{ps}</td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                if e["snow_in"]>0.01:a=f"{e['snow_in']:.1f}" if e["snow_in"]>=0.1 else f"{e['snow_in']:.2f}";R["pa"]+=f'<td class="{D} pa" style="display:none;{bdr}color:var(--snowink);">\u2744{a}"</td>'
                elif e["precip_in"]>0.005:a=f"{e['precip_in']:.1f}" if e["precip_in"]>=0.1 else f"{e['precip_in']:.2f}";R["pa"]+=f'<td class="{D} pa" style="display:none;{bdr}color:#4FB1BE;">{a}"</td>'
                else:R["pa"]+=f'<td class="{D} pa" style="display:none;{bdr}color:var(--zero);">\u00b7</td>'
            R["aqi"]+=f'<td class="{S} aqi" colspan="{nc}" {oc}>{aqi_html(maq)}</td>'
            for ei,e in enumerate(ents):
                bdr='border-left:1px solid var(--line);' if ei==0 else ''
                R["aqi"]+=f'<td class="{D} aqi" style="display:none;{bdr}">{aqi_html(e["aqi"])}</td>'
            if day_sd:   # estimated snow on the ground at the end of the day
                v=day_sd.get(ents[0]["date_key"])
                R.setdefault("sd","")
                R["sd"]+=f'<td class="{S} sdp" {oc}>'+('<span class="sd0">0</span>' if v is None or v<0.5 else f'<b>{v:.0f}\u2033</b>')+'</td>'
        # one column per day: drop the hidden 3-hourly cells and the colspans that made room for them
        R={k:re.sub(r' colspan="\d+"','',re.sub(r'<td class="d\d+ ddet[^"]*"[^>]*>.*?</td>','',v)) for k,v in R.items()}
        if city:R=city_rows(cd,uid)   # the Cities table: its own, simpler rows
        all_fc.append({"name":wp["name"],"lat":lat,"lon":lon,"elev_ft":elev_ft,"R":dict(R),"entries":entries,"h24":h24,"hrs":hrs,"depth":depth_now,"cd":cd})
    tbl_html=""
    if len(all_fc)>1:
        # waypoint switcher; mirrors the 3D map markers (and works when the map can't load)
        tbl_html+='<div class="wp-chips">'+''.join(
            f'<button class="wp-chip{" active" if fi==0 else ""}" data-wp="{uid}" onclick="showWp_{uid}({fi})">'
            f'<span class="wp-dot" style="background:{["#525D45","#FAA21B","#6BBF68"][fi%3]}"></span>{html.escape(fc["name"])}'
            f'<span class="wp-chip-el">{fc["elev_ft"]:,.0f}′</span></button>' for fi,fc in enumerate(all_fc))+'</div>'
    tcls=' class="cy-tbl"' if city else ''
    for fi,fc in enumerate(all_fc):
        col=['#525D45','#FAA21B','#6BBF68'][fi%3]
        fc_display='' if fi==0 else 'display:none;'
        actual_rows=""
        for key,label in (city_labels() if city else [("time",""),("temp",ri("temp")+'Temp'),("ch",ri("cloud")+'High <span class="alt">20-40k</span>'),("cm",ri("cloud")+'Mid <span class="alt">6-20k</span>'),("cl",ri("cloud")+'Low <span class="alt">&lt;6k</span>'),("cb",ri("base")+'Base'),("wind",ri("wind")+'Wind (Gust)'),("precip",ri("chance")+'Chance'),("pa",ri("drop")+'Rain/Snow'),("sd",'<span title="This season\'s snow on the ground at the end of each day: measured depths at SNOTEL stations within 35 km, carried forward with the forecast (new snow, melt, settling). Glaciers and old snowfields are not included.">'+ri("depth")+'Snow depth</span>'),("aqi",ri("aqi")+'AQI')]):
            if key not in fc["R"]:continue   # (snow depth: volcanoes only)
            cls='class="cch"' if key in ('ch','cm','cl') else ''
            actual_rows+=f'<tr><th {cls}>{label}</th>{fc["R"][key]}</tr>\n'
        tbl_html+=f'''
    <div id="fc_{uid}_{fi}" style="{fc_display}">
    <div class="wp-header"><span class="wp-dot" style="background:{col}"></span><span class="wp-name">{html.escape(fc["name"])}</span><span class="wp-meta">{fc["elev_ft"]:,.0f}\u2032 MSL \u00b7 {fc["lat"]:.4f}, {fc["lon"]:.4f}</span></div>
    <div class="scroll-wrap"><table id="tbl_{uid}_{fi}"{tcls}>
      {actual_rows}
    </table></div>
    </div>'''
    leg=("NWS forecast at the town's elevation \u00b7 bars share one scale across the week \u00b7 click a day for its hours (clouds, air quality and more) in the charts"
         if city else "NWS forecast (temp, wind, precip, sky) adjusted to each spot's elevation \u00b7 ECMWF cloud layers \u00b7 Open-Meteo AQI \u00b7 click a day for its hours in the charts")
    full_html=f"""
<html><head><style>
* {{ box-sizing:border-box; }}
body {{ font-family:'Helvetica Neue',Arial,sans-serif; margin:0; padding:14px; background:var(--page); }}
.hike-layout {{ display:flex; gap:16px; align-items:flex-start; }}
.hike-fc-panel {{ flex:1; min-width:0; }}
.scroll-wrap {{ overflow-x:auto; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:8px; margin-bottom:4px; }}
table {{ border-collapse:separate; border-spacing:4px 0; white-space:nowrap; font-size:13px; }}
th {{ position:sticky; left:0; z-index:2; background:var(--card); text-align:left; padding:3px 10px 3px 0; font-size:12px; color:var(--mut); font-weight:600; white-space:nowrap; min-width:85px; }}
th .ri {{ font-size:14px; margin-right:3px; }}
td {{ text-align:center; padding:3px 6px; min-width:50px; }}
.dsum {{ cursor:pointer; min-width:80px; border-left:1px solid var(--line); }}
.dsum:hover {{ background:rgba(82,93,69,0.04); }}
.ddet {{ cursor:pointer; }}
.dl {{ font-size:11px; font-weight:700; color:var(--ink); letter-spacing:.5px; text-transform:uppercase; }}
.ds-ci {{ font-size:18px; margin-top:2px; }}
.tt {{ background:#525D45; color:#fff; font-size:9px; padding:1px 5px; border-radius:3px; margin-left:3px; vertical-align:middle; }}
.tl {{ font-size:11px; color:var(--faint); font-weight:600; }}
.tp {{ border-radius:5px; color:#fff; font-size:13px; font-weight:700; padding:2px 5px; display:inline-block; }}
.cb {{ font-size:11px; color:var(--mut2); }}
.gs {{ font-size:10px; color:#6F7FD1; margin-left:2px; }}
.cc {{ height:20px; font-size:10px; padding:0 3px; text-align:center; vertical-align:middle; line-height:20px; }}
th.cch {{ font-size:9px; min-width:85px; padding:1px 8px 1px 0; }}
.alt {{ font-size:8px; color:var(--faint); font-weight:400; }}
.pa {{ font-size:10px; }}
.aqi {{ font-size:11px; color:var(--mut2); }}
.aqi b {{ color:var(--ink); font-weight:700; }}
.aqd {{ display:inline-block; width:7px; height:7px; border-radius:50%; margin-right:4px; vertical-align:1px; box-shadow:inset 0 0 0 1px rgba(0,0,0,0.15); }}
.leg {{ margin-top:8px; font-size:11px; color:var(--faint); }}
.dsum.dsel {{ background:var(--accbg); }}
.dsum.dsel:hover {{ background:var(--accbg2); }}
.sdp b {{ font-size:12px; color:var(--snowink); }}
.sd0 {{ color:var(--zero); }}
{CY_CSS if city else ''}
</style></head><body>
<div class="hike-layout">
<div class="hike-fc-panel">
  {tbl_html}
  <div class="leg">{leg}</div>
</div>
</div>
<script>
function showWp_{uid}(i) {{
    for(var j=0;j<{len(all_fc)};j++){{var sec=document.getElementById('fc_{uid}_'+j);if(sec)sec.style.display=(j===i)?'block':'none';}}
    document.querySelectorAll('[data-wp="{uid}"]').forEach(function(b,j){{b.classList.toggle('active',j===i);}});
    if(window.onWp) window.onWp('{uid}',i);
}}
</script>
</body></html>
"""
    # summary = first waypoint's today (the city itself, or a mountain's summit)
    # "today" = the first day that still has hours ahead (a response fetched before midnight
    # starts on yesterday, whose hours are all past by now)
    first = all_fc[0]["entries"][0]["day_num"] if all_fc[0]["entries"] else 1
    today = [e for e in all_fc[0]["entries"] if e["day_num"] == first]
    sm = {}
    if today:
        ac = sum(e["clouds"] for e in today) / len(today)
        sm = {"hi": max(e["temp"] for e in today), "lo": min(e["temp"] for e in today),
              "wind": max(e["wind"] for e in today), "gust": max(e["gust"] for e in today),
              "precip": max(e["precip"] for e in today), "rain": sum(e["precip_in"] for e in today),
              "clouds": ac, "icon": condition_icon(today), "elev_ft": all_fc[0]["elev_ft"]}
    sm["h24"] = all_fc[0]["h24"]
    sm["days"] = all_fc[0]["cd"]   # the table's per-day numbers (the Portland home-screen widget)
    sm["hrs"] = all_fc[0]["hrs"]
    sm["points"] = [{"name": fc["name"], "elev_ft": round(fc["elev_ft"]), "hrs": fc["hrs"],
                     "depth": None if fc["depth"] is None else round(fc["depth"])} for fc in all_fc]
    return full_html, sm


# ---------------------------------------------------------------------------
# Page 1: Oregon Cities
# ---------------------------------------------------------------------------
CITIES = [
    {"name":"Portland","lat":45.5250,"lon":-122.8110},
    {"name":"Hood River","lat":45.7096,"lon":-121.5123},
    {"name":"Sandy","lat":45.3968,"lon":-122.2671},
    {"name":"Bend","lat":44.0590,"lon":-121.3123},
    {"name":"Florence","lat":43.9799,"lon":-124.1012},
    {"name":"Cannon Beach","lat":45.8983,"lon":-123.9609},
    {"name":"Seattle","lat":47.6032,"lon":-122.3303},
    {"name":"Packwood","lat":46.6073,"lon":-121.6706},
    {"name":"Pacific City","lat":45.2019,"lon":-123.9617},
    {"name":"Forks","lat":47.9505,"lon":-124.3854},
]


# The hourly chart panel shared by every tab. Plain SVG, redrawn on select and resize; one hover
# column and tooltip shared by all charts. Cities and Volcanos use the 2x3 grid (opt.grid, owner:
# temperature, precipitation, chance + thunder, wind + direction, then cloud + air quality on Cities,
# visibility + snow level on Volcanos) and show the next 24 hours or the day clicked in the table;
# Mt Hood and Trail Forecast keep the single column (wind, temperature, cloud/visibility, precipitation).
# Rain/mix/snow colours were run through the dataviz palette validator (CVD-separable, >=3:1 on white).
CHARTS_LIB_JS = r"""
(function(){
var PT={rain:'#0E9AAE',mix:'#DE6A52',snow:'#7A5A99'}, PTN={rain:'Rain',mix:'Mix',snow:'Snow'}, TOT='#3D4450';
var POP='#86C3CF',THUN='#C98A06';
var L=34,PT_=13,B=17,WD=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
function tcol(t){if(t>=80)return'#ED1E29';if(t>=70)return'#FAA21B';if(t>=50)return'#6BBF68';if(t>=35)return'#4FB1BE';return'#368994';}
function aqCol(v){return v<=50?'#3E9A4A':v<=100?'#C99A06':v<=150?'#E8710A':v<=200?'#D93025':v<=300?'#8F3F97':'#7E0023';}
function aqCat(v){return v<=50?'good':v<=100?'moderate':v<=150?'unhealthy for sensitive groups':v<=200?'unhealthy':v<=300?'very unhealthy':'hazardous';}
function compass(d){return['N','NE','E','SE','S','SW','W','NW'][Math.round((((d%360)+360)%360)/45)%8];}
function nice(v){var s=[1,1.5,2,2.5,3,4,5,6,8,10],m=Math.pow(10,Math.floor(Math.log10(v||1)));for(var k=0;k<s.length;k++)if(s[k]*m>=v)return s[k]*m;return 10*m;}
function bar(x,y,w,h,r){if(h<=0)return'';r=Math.min(r,w/2,h);return'M'+x+','+(y+h)+'V'+(y+r)+'Q'+x+','+y+' '+(x+r)+','+y+'H'+(x+w-r)+'Q'+(x+w)+','+y+' '+(x+w)+','+(y+r)+'V'+(y+h)+'Z';}
function hr(t){var p=t.split(' '),h=p[1].toLowerCase().replace('m','');return h==='12a'?p[0]:h;}
// several days in one chart (owner): the hour labels thin out with the span (3 h for a day, then 6 / 12 h,
// then just day names), and a line marks each midnight - dashed where the selected days aren't consecutive
function hourOf(t){var m=/(\d+)(AM|PM)/.exec(t||'');return m?(+m[1]%12+(m[2]==='PM'?12:0)):0;}
function xlab(d,i){var n=d.length,st=n<=30?3:n<=54?6:n<=100?12:24,h=d[i];
  if(st===3)return i%3===0?hr(h.t):'';
  var nd=i===0||(h.date&&d[i-1].date!==h.date),hh=hourOf(h.t);
  if(st===24)return nd?h.t.split(' ')[0]:'';
  return nd?h.t.split(' ')[0]:(hh%st===0?hr(h.t):'');}
function divs(d,x0,bw,y1,y2){var s='';
  for(var i=1;i<d.length;i++){var a=d[i-1].date,b=d[i].date;if(!a||!b||a===b)continue;
    var gap=(Date.parse(b)-Date.parse(a))>864e5*1.5,x=(x0+bw*i).toFixed(1);
    s+='<line x1="'+x+'" x2="'+x+'" y1="'+y1+'" y2="'+y2+'" stroke="'+(gap?'#8A8F9C':'#D5D9E0')+'" stroke-width="'+(gap?1.2:1)+'"'+(gap?' stroke-dasharray="3 3"':'')+'/>';}
  return s;}
function inch(v){return v>=0.1?v.toFixed(1):v.toFixed(2);}
function when(t){return t.replace(/(\d)([AP])M/,'$1 $2M');}
function ft(v){return Math.round(v).toLocaleString('en-US')+'′';}
function chart(title,sum,keys,d,W,PH,o){
  var pw=W-L-4,bw=pw/d.length,w=Math.min(11,Math.max(bw*0.6,Math.min(3,bw*0.9))),y0=PT_+PH,lo=o.lo,hi=o.hi;
  var Y=function(v){return y0-(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo)*PH;};
  var lines=o.lines||[],SH=Math.round(PH*(lines.length>1?0.4:0.5));
  var xl=(lines.length?y0+16+lines.length*SH+(lines.length-1)*12:y0)+13;   // hour labels sit under the running-total strips
  var s='<rect class="cc-band" x="0" y="'+(PT_-6)+'" width="'+bw+'" height="'+(PH+6)+'" rx="3" fill="var(--soft)" visibility="hidden"/>';
  o.ticks.forEach(function(t){s+='<line x1="'+L+'" x2="'+(W-4)+'" y1="'+Y(t)+'" y2="'+Y(t)+'" stroke="'+(t===lo?'var(--line)':'var(--soft)')+'" stroke-width="1"/>'
    +'<text x="'+(L-6)+'" y="'+(Y(t)+3.5)+'" text-anchor="end">'+o.fmt(t)+'</text>';});
  var dirs=o.dirs&&d.some(function(h){return h.dir!=null;});
  s+=divs(d,L,bw,PT_-4,y0);
  d.forEach(function(h,i){
    var cx=L+bw*i+bw/2,x=cx-w/2,v=o.val(h),top=v==null?y0:Y(v);
    if(v!=null&&!o.line)s+='<path d="'+bar(x,top,w,y0-top,4)+'" fill="'+o.col(h)+'"/>';
    // a second, narrower bar inside the first on the same scale (thunder inside the precipitation chance)
    var v2=o.val2?o.val2(h):null;if(v2){var t2=Y(v2),w2=Math.max(2,w*0.45);s+='<path d="'+bar(cx-w2/2,t2,w2,y0-t2,2)+'" fill="'+o.col2+'"/>';}
    // whisker from the bar's top to a second value: up (gusts) or down into the bar (feels-like below
    // the temperature), with a cap and a white casing so it reads over any bar colour
    var wv=o.whisker?o.whisker(h):null,g=wv==null?top:Y(wv);
    if(v!=null&&Math.abs(g-top)>=1)s+='<line x1="'+cx+'" x2="'+cx+'" y1="'+top+'" y2="'+g+'" stroke="var(--card)" stroke-width="3" stroke-opacity=".7"/>'
      +'<line x1="'+cx+'" x2="'+cx+'" y1="'+top+'" y2="'+g+'" stroke="var(--ink2)" stroke-width="1.25"/><line x1="'+(cx-3)+'" x2="'+(cx+3)+'" y1="'+g+'" y2="'+g+'" stroke="var(--ink2)" stroke-width="1.5" stroke-linecap="round"/>';
    if(o.label&&o.label(h,i))s+='<text x="'+cx+'" y="'+(Math.min(top,g)-4)+'" text-anchor="middle" style="fill:var(--ink);font-weight:700">'+o.label(h,i)+'</text>';
    var xt=xlab(d,i);if(xt)s+='<text x="'+cx+'" y="'+xl+'" text-anchor="middle"'+(xt.length>3?' style="fill:var(--mut);font-weight:700"':'')+'>'+xt+'</text>';
    // wind direction: an arrow pointing where the wind blows (every hour, or fewer when tight)
    if(dirs&&h.dir!=null&&(bw>=13||i%Math.ceil(13/bw)===0))s+='<path d="M0,-4.5L3,2.5L0,1L-3,2.5Z" transform="translate('+cx.toFixed(1)+' '+(xl+11)+') rotate('+Math.round(h.dir+180)+')" fill="var(--mut)"/>';
  });
  // o.line: a line through the hours instead of bars, each segment in its starting hour's colour
  if(o.line)d.forEach(function(h,i){var a=o.val(h),n=d[i+1],b=n?o.val(n):null;if(a==null)return;var x1=L+bw*i+bw/2;
    if(b!=null)s+='<line x1="'+x1.toFixed(1)+'" y1="'+Y(a).toFixed(1)+'" x2="'+(x1+bw).toFixed(1)+'" y2="'+Y(b).toFixed(1)+'" stroke="'+o.col(h)+'" stroke-width="2.5" stroke-linecap="round"/>';
    else if(!d[i-1]||o.val(d[i-1])==null)s+='<circle cx="'+x1.toFixed(1)+'" cy="'+Y(a).toFixed(1)+'" r="2.5" fill="'+o.col(h)+'"/>';});
  // a reference line across the plot (the selected elevation on the snow-level chart)
  if(o.ref&&o.ref.v>lo&&o.ref.v<hi)s+='<line x1="'+L+'" x2="'+(W-4)+'" y1="'+Y(o.ref.v)+'" y2="'+Y(o.ref.v)+'" stroke="var(--ink2)" stroke-width="1.25" stroke-dasharray="4 3"/>'
    +'<text x="'+(W-6)+'" y="'+(Y(o.ref.v)-4)+'" text-anchor="end" style="fill:var(--ink2);font-weight:700">'+o.ref.lab+'</text>';
  var H=y0+B;
  // running totals: each gets its own strip under the bars (same hours, its own inch scale) -
  // snow runs ~10x the water, so on one scale the water line would lie flat
  lines.forEach(function(ln,k){
    var s0=y0+16+k*(SH+12),s1=s0+SH,tot=ln.v[ln.v.length-1],sm=nice(tot);
    var SY=function(v){return s1-v/sm*SH;};
    s+='<line x1="'+L+'" x2="'+(W-4)+'" y1="'+s1+'" y2="'+s1+'" stroke="var(--line)"/><line x1="'+L+'" x2="'+(W-4)+'" y1="'+s0+'" y2="'+s0+'" stroke="var(--soft)"/>'
      +'<text x="'+(L-6)+'" y="'+(s0+3.5)+'" text-anchor="end">'+(sm<0.1?sm.toFixed(2):sm<10?sm.toFixed(1):sm.toFixed(0))+'″</text><text x="'+(L-6)+'" y="'+(s1+3.5)+'" text-anchor="end">0</text>'
      +'<text x="'+(L+4)+'" y="'+(s0+10)+'" style="font-weight:600;fill:'+ln.c+'">'+ln.lab+'</text>'
      +'<rect class="cc-band" x="0" y="'+(s0-3)+'" width="'+bw+'" height="'+(SH+6)+'" rx="3" fill="var(--soft)" visibility="hidden"/>';
    var pts=[[L,s1]].concat(ln.v.map(function(v,i){return[L+bw*(i+1),SY(v)];})),dp='M'+pts.map(function(p){return p[0].toFixed(1)+','+p[1].toFixed(1);}).join('L');
    var e=pts[pts.length-1];
    s+='<path d="'+dp+'L'+e[0]+','+s1+'Z" fill="'+ln.c+'" fill-opacity=".08"/><path d="'+dp+'" fill="none" stroke="'+ln.c+'" stroke-width="2" stroke-linejoin="round"/>'
      +'<circle cx="'+e[0]+'" cy="'+e[1]+'" r="3" fill="'+ln.c+'" stroke="var(--card)" stroke-width="1.5"/>'
      +'<text x="'+(e[0]-6)+'" y="'+(e[1]-5)+'" text-anchor="end" style="fill:var(--ink);font-weight:700">'+(ln.snow?tot.toFixed(1):inch(tot))+'″</text>';
  });
  if(lines.length)H=xl+4;
  if(dirs)H=Math.max(H,xl+19);
  if(o.empty)s+='<text x="'+(L+pw/2)+'" y="'+(y0-PH/2+4)+'" text-anchor="middle" style="font-size:11px">'+o.empty+'</text>';
  var k=keys.map(function(c){return'<span class="cc-key"><i style="background:'+c[0]+(c[2]?';width:9px;height:2px;border-radius:1px':'')+'"></i>'+c[1]+'</span>';}).join('');
  return'<div class="cc-chart"><div class="cc-ct">'+title+k+'<span class="cc-sum">'+sum+'</span></div>'
    +'<svg viewBox="0 0 '+W+' '+H+'" height="'+H+'" data-w="'+W+'" role="img" aria-label="'+title+'">'+s+'</svg></div>';
}
// Cloud cross-section (owner): altitude up the side in three equal bands - low (surface-6,500 ft),
// mid (6,500-20,000), high (20,000+), each band its own linear scale, labelled at its edges - each
// hour's layers shaded by their cover (darker = more), and the cloud base as a line. Same hour
// columns, hover band and svg data-w as chart(), so the shared hover works on it.
var CLOUD_EDGES=[0,6500,20000,40000],CLOUD_C='#6B7684',BASE_C='#1F3A52';
cloudChart.n=0;
function cloudChart(d,W,PH,sky,elev){
  var BH=Math.round(PH*1.3),pw=W-L-4,bw=pw/d.length,y0=PT_+BH,band=BH/3;
  var Y=function(f){if(f<=0)return y0;for(var k=0;k<3;k++)if(f<=CLOUD_EDGES[k+1])return y0-band*(k+(f-CLOUD_EDGES[k])/(CLOUD_EDGES[k+1]-CLOUD_EDGES[k]));return PT_;};
  // Windy-style (owner): a blue sky panel with white clouds in it. Each hour's layer fills its band (the
  // low one only down to the cloud base, so the underside lifts with it), whiter and more opaque with more
  // cover, greyer when it's overcast; a fractal-noise displacement + blur turns the hour blocks into one
  // soft, ragged cloud. No base line (owner) - the base is in the summary and tooltip.
  // Ids are per chart: several cloud charts share a page.
  var u='c'+(++cloudChart.n),cl='',ins=band*0.1;
  var s='<defs><linearGradient id="s'+u+'" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#5E98CF"/><stop offset="1" stop-color="#B9D6EE"/></linearGradient>'
    +'<filter id="f'+u+'" x="-10%" y="-25%" width="120%" height="150%"><feTurbulence type="fractalNoise" baseFrequency="0.035 0.09" numOctaves="3" seed="7" result="n"/>'
    +'<feDisplacementMap in="SourceGraphic" in2="n" scale="'+Math.max(10,bw*1.6).toFixed(1)+'" xChannelSelector="R" yChannelSelector="G" result="d"/><feGaussianBlur in="d" stdDeviation="'+Math.max(2.5,bw*0.45).toFixed(2)+' '+Math.max(1.4,bw*0.2).toFixed(2)+'"/></filter>'
    +'<clipPath id="k'+u+'"><rect x="'+L+'" y="'+PT_+'" width="'+pw+'" height="'+BH+'" rx="4"/></clipPath></defs>'
    +'<rect x="'+L+'" y="'+PT_+'" width="'+pw+'" height="'+BH+'" rx="4" fill="url(#s'+u+')"/>';
  [0,6500,20000].forEach(function(f,k){var y=Y(f).toFixed(1);
    if(k)s+='<line x1="'+L+'" x2="'+(W-4)+'" y1="'+y+'" y2="'+y+'" stroke="var(--card)" stroke-opacity=".3"/>';
    s+='<text x="'+(L-6)+'" y="'+(+y+3.5)+'" text-anchor="end">'+(f?(f/1000)+'k':'0')+'</text>';});
  var bot=[];
  d.forEach(function(h,i){var x=L+bw*i,w=bw;
    // an hour without a base of its own (cloud just forming / clearing) borrows its neighbour's
    var cb=h.cb!=null?h.cb:(d[i-1]&&d[i-1].cb!=null?d[i-1].cb:(d[i+1]&&d[i+1].cb!=null?d[i+1].cb:null));
    [h.cl,h.cm,h.ch].forEach(function(v,k){if(v==null||v<=5)return;
      var lo=CLOUD_EDGES[k],hi=CLOUD_EDGES[k+1],yt=Y(hi)+ins,yb=cb!=null&&cb>lo&&cb<hi?Y(cb):Y(lo)-(k?ins:0);
      if(yb-yt<2)return;
      if(bot[i]==null)bot[i]=yb;   // layers go low -> high, so the first one drawn is the lowest
      // one grey scale (owner): thin cloud pale grey, overcast dark slate grey, on the blue sky
      var t=Math.min(1,(v-5)/90),c=[[226,230,235],[112,122,136]],m=c[0].map(function(a,j){return Math.round(a+(c[1][j]-a)*t);});
      cl+='<rect x="'+x.toFixed(1)+'" y="'+yt.toFixed(1)+'" width="'+w.toFixed(1)+'" height="'+(yb-yt).toFixed(1)+'" fill="rgb('+m.join(',')+')" fill-opacity="'+(0.6+0.4*Math.sqrt(t)).toFixed(2)+'"/>';});});
  // precipitation falling out of the lowest cloud to the ground (owner): the CHANCE sets how many drops -
  // from 20% a sparse sprinkle, at 90%+ a dense curtain. Rain streaks (teal), snow dots (violet), mix both.
  // Type = the hour's forecast type at the point; with a chance but no amount, from the temperature.
  // Hours without a chance (Mt Hood's panel) use the amount: any >= 0.01" counts as likely.
  var pr='',kinds={};
  d.forEach(function(h,i){
    var ch=h.pop!=null?h.pop:(h.ty&&h.p>=0.01?70:0);if(ch<20)return;
    var ty=h.ty||(h.temp<=33?'snow':h.temp<=36?'mix':'rain');
    var top=bot[i]!=null?bot[i]:Y(6500);if(top>y0-band*0.35)top=y0-band*0.6;   // fog / ground cloud: start inside it
    var f=Math.min(1,(ch-20)/70),n=f<0.35?1:f<0.7?2:3,gap=12-7*f,c=PT[ty];kinds[ty]=1;
    // scattered by a fixed hash (same picture every draw), not a grid, so it reads as rain, not hatching
    var rnd=function(a,b,c){var v=Math.sin(a*12.9898+b*78.233+c*37.719)*43758.5453;return v-Math.floor(v);};
    for(var j=0;j<n;j++)for(var r=0,y=top+1+rnd(i,j,0)*gap;y<y0-1;r++,y+=gap*(0.7+0.6*rnd(i,j,r))){
        var x0=L+bw*i+bw*(j+0.2+0.6*rnd(i,j,r+50))/n;
        var snow=ty==='snow'||(ty==='mix'&&rnd(i,j,r+99)<0.5);
        pr+=snow?'<circle cx="'+x0.toFixed(1)+'" cy="'+(y+1.5).toFixed(1)+'" r="0.95" fill="'+PT.snow+'"/>'
          :'<line x1="'+(x0+0.8).toFixed(1)+'" y1="'+y.toFixed(1)+'" x2="'+(x0-0.4).toFixed(1)+'" y2="'+Math.min(y0-1,y+3.6).toFixed(1)+'" stroke="'+PT.rain+'" stroke-width="1" stroke-linecap="round"/>';}});
  s+='<g clip-path="url(#k'+u+')"><g filter="url(#f'+u+')">'+cl+'</g><g opacity=".85">'+pr+'</g></g>'
    +'<rect class="cc-band" x="0" y="'+PT_+'" width="'+bw+'" height="'+BH+'" fill="#fff" fill-opacity=".22" visibility="hidden"/>';
  s+=divs(d,L,bw,PT_,y0);
  d.forEach(function(h,i){var xt=xlab(d,i);if(xt)s+='<text x="'+(L+bw*i+bw/2)+'" y="'+(y0+13)+'" text-anchor="middle"'+(xt.length>3?' style="fill:var(--mut);font-weight:700"':'')+'>'+xt+'</text>';});
  // band names at the top of each band, white on the sky with a faint navy halo so they hold over cloud
  ['Low','Mid','High'].forEach(function(n,k){s+='<text x="'+(L+4)+'" y="'+(y0-band*(k+1)+11).toFixed(1)+'" style="font-size:9.5px;font-weight:600;fill:#fff;paint-order:stroke;stroke:#2E5A85;stroke-opacity:.45;stroke-width:2px;stroke-linejoin:round">'+n+'</text>';});
  // the forecast point (Volcanos / Mt Hood): a dotted line at its elevation, so you see whether it's in the cloud
  if(elev){var ye=Y(elev).toFixed(1);
    s+='<line x1="'+L+'" x2="'+(W-4)+'" y1="'+ye+'" y2="'+ye+'" stroke="#13304D" stroke-width="1.3" stroke-dasharray="1.5 2.5" stroke-linecap="round"/>'
      +'<text x="'+(W-7)+'" y="'+(+ye-3.5)+'" text-anchor="end" style="font-size:9px;font-weight:600;fill:#13304D;paint-order:stroke;stroke:var(--card);stroke-opacity:.75;stroke-width:2.5px;stroke-linejoin:round">This spot '+ft(elev)+'</text>';}
  var bs=d.map(function(h){return h.cb;}).filter(function(v){return v!=null;}),lo=bs.length?Math.min.apply(null,bs):null,hi=bs.length?Math.max.apply(null,bs):null;
  var bft=function(v){return v<100?'fog':ft(v);};   // a base at the ground is fog
  var sum='Avg '+sky+'%'+(lo==null?' \u00b7 no low base':' \u00b7 base '+(lo===hi?bft(lo):bft(lo)+'\u2013'+ft(hi)));
  var k='<span class="cc-key"><i style="background:linear-gradient(90deg,#E2E6EB,#707A88);width:14px"></i>Cloud (darker = more)</span>'
    +['rain','snow'].filter(function(t){return kinds[t]||kinds.mix;}).map(function(t){return'<span class="cc-key"><i style="background:'+PT[t]+(t==='rain'?';width:2px;height:8px':';width:4px;height:4px;border-radius:50%')+'"></i>'+PTN[t]+'</span>';}).join('')
    +(Object.keys(kinds).length?'<span class="cc-key">more drops = likelier</span>':'');
  return'<div class="cc-chart"><div class="cc-ct">Clouds'+k+'<span class="cc-sum">'+sum+'</span></div>'
    +'<svg viewBox="0 0 '+W+' '+(y0+B)+'" height="'+(y0+B)+'" data-w="'+W+'" role="img" aria-label="Clouds by altitude">'+s+'</svg></div>';
}
// WxCharts(panel, opt): the chart panel. opt.grid = the charts, two per row, e.g.
// ['temp','precip','pop','wind','cloud','aqi'] (Cities) or [...,'vis','sl'] (Volcanos); without it the
// original single column: wind, temperature, cloud cover (visibility with opt.vis), precipitation.
// set(hours, {elev}) draws them; elev = the spot's elevation (ft), the snow-level chart's reference line.
window.WxCharts=function(panel,opt){
  opt=opt||{};
  var box=panel.querySelector('.cc-charts'),tip=panel.querySelector('.cc-tip'),now=panel.querySelector('.cc-now'),d=[],cum=[],cumS=[],info={};
  var grid=opt.grid||null,has=function(k){return grid?grid.indexOf(k)>=0:false;};
  if(grid)box.classList.add('cc-grid');
  var C={
    wind:function(W,PH){
      var gmax=Math.max.apply(null,d.map(function(h){return h.gust;})),wmax=Math.max.apply(null,d.map(function(h){return h.wind;})),wt=nice(Math.max(10,gmax)/2);
      return chart('Wind','Max '+wmax+' mph · gusts '+gmax,[['#6F7FD1','Wind'],['var(--ink2)','Gust',1]],d,W,PH,{lo:0,hi:wt*2,ticks:[0,wt,wt*2],fmt:function(v){return v;},
        val:function(h){return h.wind;},col:function(){return'#6F7FD1';},whisker:function(h){return h.gust;},dirs:true});},
    temp:function(W,PH){   // temperature bars, with a whisker to "feels like" (wind chill / heat index) where it differs
      var tv=d.map(function(h){return h.temp;}),tx=Math.max.apply(null,tv),tn=Math.min.apply(null,tv);
      var fv=d.map(function(h){return h.feels==null?h.temp:h.feels;}),fx=Math.max.apply(null,fv),fn=Math.min.apply(null,fv);
      var feel=fv.some(function(f,i){return Math.abs(f-tv[i])>=1;});
      var flo=Math.floor((Math.min(tn,fn)-6)/10)*10,fhi=Math.ceil((Math.max(tx,fx)+3)/10)*10,ix=tv.indexOf(tx),in_=tv.indexOf(tn);
      var tt=[flo];for(var t=flo+10;t<fhi;t+=10)if((fhi-flo)<=40||(t-flo)%20===0)tt.push(t);tt.push(fhi);
      var tsum='High '+tx+'° · low '+tn+'°'+(fn<=tn-1?' · feels '+fn+'°':fx>=tx+1?' · feels '+fx+'°':'');
      return chart('Temperature',tsum,feel?[['var(--ink2)','Feels like',1]]:[],d,W,PH,{lo:flo,hi:fhi,ticks:tt,fmt:function(v){return v+'°';},
        val:function(h){return h.temp;},col:function(h){return tcol(h.temp);},label:function(h,i){return(i===ix||i===in_)?h.temp+'°':'';},
        whisker:feel?function(h){return h.feels==null?h.temp:h.feels;}:null});},
    vis:function(W,PH){   // visibility, 0-10+ mi: short bars are the trouble, so those carry the colour
      var vv=d.map(function(h){return h.vis==null?10:Math.min(10,h.vis);}),vmin=Math.min.apply(null,vv);
      return chart('Visibility',vmin>=10?'10+ mi all day':'Lowest '+(vmin<1?vmin.toFixed(1):Math.round(vmin))+' mi',[],d,W,PH,{lo:0,hi:10,ticks:[0,5,10],fmt:function(v){return v?v+(v===10?'+':''):'0';},
        val:function(h){return h.vis==null?10:Math.min(10,h.vis);},col:function(h){var v=h.vis==null?10:h.vis;return v<1?'#D11A24':v<3?'#C9760A':'#A3ABB8';}});},
    cloud:function(W,PH){
      var avg=Math.round(d.reduce(function(a,h){return a+h.sky;},0)/d.length),uvs=d.map(function(h){return h.uv||0;}),uvx=Math.max.apply(null,uvs);
      if(d.some(function(h){return h.cl!=null;}))return cloudChart(d,W,PH,avg,info.elev);
      return chart('Cloud cover','Avg '+avg+'%'+(uvx>=3?' · UV '+uvx:''),[],d,W,PH,{lo:0,hi:100,ticks:[0,50,100],fmt:function(v){return v+'%';},
        val:function(h){return h.sky;},col:function(){return'#A3ABB8';}});},
    precip:function(W,PH){   // precipitation per hour coloured by what falls, plus the running liquid total
      var tot=cum[cum.length-1],stot=cumS[cumS.length-1],wet=tot>=0.005,snowy=stot>=0.1;
      var pm=Math.max.apply(null,d.map(function(h){return h.p;})),ph=Math.max(0.04,nice(pm));
      var psum=!wet?'Dry':inch(tot)+'″ water'+(stot>=0.05?' · '+stot.toFixed(1)+'″ snow':'');
      var lines=!wet?[]:[{v:cum,c:TOT,lab:'Water total'}].concat(snowy?[{v:cumS,c:PT.snow,lab:'Snow total',snow:1}]:[]);
      return chart('Precipitation',psum,[[PT.rain,'Rain'],[PT.mix,'Mix'],[PT.snow,'Snow']],d,W,PH,{lo:0,hi:ph,ticks:[0,ph/2,ph],fmt:function(v){return v?(ph<0.1?v.toFixed(2):v.toFixed(1))+'″':'0';},
        val:function(h){return h.ty?h.p:0;},col:function(h){return PT[h.ty]||'#ccc';},lines:lines,empty:wet?'':'No precipitation expected'});},
    pop:function(W,PH){   // chance of precipitation, with the chance of thunder inside it (both %, one scale)
      var px=Math.max.apply(null,d.map(function(h){return h.pop||0;})),tx=Math.max.apply(null,d.map(function(h){return h.th||0;}));
      return chart('Chance','Max '+px+'%'+(tx?' · thunder '+tx+'%':''),[[POP,'Precipitation'],[THUN,'Thunder']],d,W,PH,{lo:0,hi:100,ticks:[0,50,100],fmt:function(v){return v+'%';},
        val:function(h){return h.pop==null?0:h.pop;},col:function(){return POP;},val2:function(h){return h.th||0;},col2:THUN});},
    aqi:function(W,PH){   // US AQI (CAMS via Open-Meteo, includes wildfire smoke), coloured by category
      var vs=d.map(function(h){return h.aqi;}).filter(function(v){return v!=null;}),mx=vs.length?Math.max.apply(null,vs):null,hi=mx==null||mx<=100?100:nice(mx);
      return chart('Air quality',mx==null?'No data':'Max '+mx+' · '+aqCat(mx),[],d,W,PH,{lo:0,hi:hi,ticks:[0,hi/2,hi],fmt:function(v){return v;},
        val:function(h){return h.aqi;},col:function(h){return aqCol(h.aqi);},empty:mx==null?'No air-quality forecast':''});},
    sl:function(W,PH){   // snow level: the elevation where rain turns to snow, one violet line (owner)
      var vs=d.map(function(h){return h.sl;}).filter(function(v){return v!=null;}),el=info.elev||0;
      if(!vs.length)return chart('Snow level','No forecast',[],d,W,PH,{lo:0,hi:10000,ticks:[0,5000,10000],fmt:function(v){return v/1000+'k';},val:function(){return null;},col:function(){return'#ccc';},empty:'No snow-level forecast for these hours'});
      var mn=Math.min.apply(null,vs.concat(el?[el]:[])),mx=Math.max.apply(null,vs.concat(el?[el]:[])),lo=Math.max(0,Math.floor((mn-1500)/2000)*2000),hi=Math.ceil((mx+1500)/2000)*2000;
      var tk=[lo,(lo+hi)/2,hi],low=Math.min.apply(null,vs);
      return chart('Snow level','Lowest '+ft(low)+(el?(low<=el?' · snow here':' · above this spot'):''),[],d,W,PH,
        {lo:lo,hi:hi,ticks:tk,fmt:function(v){return(v/1000).toFixed(v%1000?1:0)+'k';},val:function(h){return h.sl;},col:function(){return PT.snow;},
         ref:el?{v:el,lab:'This spot '+ft(el)}:null,line:true});}
  };
  function draw(){
    if(!box.clientWidth||!d.length)return;
    var W=box.clientWidth,out='';
    if(grid){   // two per row (one on a phone), a fixed plot height
      var two=W>=560,cw=(two?Math.floor((W-14)/2):W)-22,PH=two?78:64;   // 22 = the tile's padding + border
      box.classList.toggle('one',!two);
      out=grid.map(function(k){return C[k](cw,PH);}).join('');
    }else{
      // side by side with the map, the plots grow to fill its height; stacked, they keep a fixed size
      var tot=cum[cum.length-1],stot=cumS[cumS.length-1],wet=tot>=0.005,snowy=stot>=0.1;
      var k=wet?(snowy?0.8:0.5):0,extra=wet?(snowy?28:16):0;   // the running-total strips' share of the height
      var PH=matchMedia('(max-width:1000px)').matches?64:Math.max(50,Math.min(110,Math.floor((box.clientHeight-4*(20+PT_+B)-30-extra)/(4+k))));
      out=C.wind(W,PH)+C.temp(W,PH)+(opt.vis?C.vis(W,PH):C.cloud(W,PH))+C.precip(W,PH);
    }
    box.innerHTML=out;
    if(now)now.textContent=when(d[0].t)+' – '+when(d[d.length-1].t);
  }
  function hide(){tip.hidden=true;box.querySelectorAll('.cc-band').forEach(function(b){b.setAttribute('visibility','hidden');});}
  function hover(ev){
    if(!d.length)return;
    var ch=ev.target.closest?ev.target.closest('.cc-chart'):null,sv=ch&&ch.querySelector('svg');if(!sv){hide();return;}
    var r=sv.getBoundingClientRect(),Wk=+sv.dataset.w,bw=(Wk-L-4)/d.length,i=Math.floor(((ev.clientX-r.left)*Wk/r.width-L)/bw);
    if(i<0||i>=d.length){hide();return;}
    box.querySelectorAll('.cc-chart svg').forEach(function(s){var b=(+s.dataset.w-L-4)/d.length;
      s.querySelectorAll('.cc-band').forEach(function(x){x.setAttribute('x',L+b*i);x.setAttribute('width',b);x.setAttribute('visibility','visible');});});
    var h=d[i],pl=h.ty?'<i style="background:'+PT[h.ty]+'"></i>'+PTN[h.ty]+' '+inch(h.p)+'″'+(h.s>=0.05?' ('+h.s.toFixed(1)+'″ snow)':''):'No precipitation';
    var sky='cloud '+h.sky+'%'+(h.uv?' · UV '+h.uv:'')+(h.vis!=null&&h.vis<10?' · visibility '+(h.vis<1?h.vis.toFixed(1):Math.round(h.vis))+' mi':'');
    tip.innerHTML='<b>'+when(h.t)+'</b><br>'+h.temp+'°F'+(h.feels!=null&&Math.abs(h.feels-h.temp)>=1?' (feels '+h.feels+'°)':'')+' · '+sky
      +'<br>Wind '+h.wind+' mph'+(h.dir!=null?' from the '+compass(h.dir):'')+', gusts '+h.gust+'<br>'+pl
      +(h.pop!=null&&has('pop')?'<br><i style="background:'+POP+'"></i>'+h.pop+'% chance'+(h.th?' · <i style="background:'+THUN+'"></i>thunder '+h.th+'%':''):'')
      +(h.aqi!=null&&has('aqi')?'<br><i style="background:'+aqCol(h.aqi)+'"></i>AQI '+h.aqi+' · '+aqCat(h.aqi):'')
      +(h.cl!=null?'<br>Clouds: low '+h.cl+'% \u00b7 mid '+(h.cm||0)+'% \u00b7 high '+(h.ch||0)+'%'+(h.cb!=null?' \u00b7 base '+ft(h.cb):''):'')
      +(h.sl!=null&&has('sl')?'<br>Snow level '+ft(h.sl):'')
      +(h.sd!=null?'<br>Seasonal snow on the ground ~'+Math.round(h.sd)+'″':'')
      +(cum[i]>=0.005?'<br><i style="background:'+TOT+';height:2px"></i>So far '+inch(cum[i])+'″ water'+(cumS[i]>=0.05?' · '+cumS[i].toFixed(1)+'″ snow':''):'');
    tip.hidden=false;
    var pr=panel.getBoundingClientRect(),x=ev.clientX-pr.left,y=ev.clientY-pr.top,tw=tip.offsetWidth,th=tip.offsetHeight;
    tip.style.left=Math.max(4,Math.min(pr.width-tw-4,x+14+tw>pr.width?x-14-tw:x+14))+'px';
    // a finger covers what's under it: on touch the tip goes above the finger (below if there's no room)
    tip.style.top=(ev.pointerType==='mouse'?Math.max(4,y-40):(ev.clientY-th-28>=8?y-th-28:y+28))+'px';   // (above the panel is fine, off screen isn't)
  }
  // mouse: hover, gone on leaving. Touch: tap (or drag sideways) to read an hour - it stays after the
  // finger lifts, and a tap anywhere outside the charts puts it away; up/down swipes still scroll the page
  box.addEventListener('pointermove',hover);box.addEventListener('pointerdown',hover);
  box.addEventListener('pointerleave',function(ev){if(ev.pointerType==='mouse')hide();});
  document.addEventListener('pointerdown',function(ev){if(!box.contains(ev.target))hide();});
  if(window.ResizeObserver)new ResizeObserver(draw).observe(box);else window.addEventListener('resize',draw);
  return{set:function(hours,inf){d=hours||[];info=inf||{};var c=0,cs=0;cum=d.map(function(h){c+=h.ty?h.p:0;return c;});cumS=d.map(function(h){cs+=h.s;return cs;});hide();draw();}};
};
// the packed hourly columns from the build (hour_cols in weather_dashboard.py) -> hour objects
window.WxCharts.hours=function(c){
  if(!c||!c.temp)return[];
  var t0=Date.parse(c.t0+':00Z'),TY={'.':'',r:'rain',m:'mix',s:'snow'},out=[];
  for(var k=0;k<c.temp.length;k++){
    if(c.temp[k]==null)continue;
    var dt=new Date(t0+k*36e5),h=dt.getUTCHours();
    out.push({t:WD[dt.getUTCDay()]+' '+((h%12)||12)+(h<12?'AM':'PM'),date:dt.toISOString().slice(0,10),temp:c.temp[k],feels:c.feels[k],
      wind:c.wind[k]||0,gust:c.gust[k]||0,dir:c.dir[k],sky:c.sky[k]||0,p:(c.p[k]||0)/1000,s:(c.s[k]||0)/100,ty:TY[c.ty.charAt(k)]||'',
      pop:c.pop[k],th:c.th[k],aqi:c.aqi[k],uv:c.uv[k],vis:c.vis[k]==null?null:c.vis[k]/10,sl:c.sl[k]==null?null:c.sl[k]*100,
      sd:c.sd&&c.sd[k]!=null?c.sd[k]/10:null,cl:c.cl?c.cl[k]:null,cm:c.cm?c.cm[k]:null,ch:c.ch?c.ch[k]:null,
      cb:c.cb&&c.cb[k]!=null?c.cb[k]*100:null});
  }
  return out;
};
// the charts' hours: the next 24 (sel null), the sel-th day of the forecast table (today = from now on),
// or several days (sel = [indexes], owner: ctrl-click / shift-click / long-press) one after another
window.WxCharts.day=function(hours,sel){
  if(sel==null)return hours.slice(0,24);
  var ds=[];hours.forEach(function(h){if(ds.indexOf(h.date)<0)ds.push(h.date);});
  var want=(Array.isArray(sel)?sel:[sel]).map(function(i){return ds[i];});
  return hours.filter(function(h){return want.indexOf(h.date)>=0;});
};
var DN=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'],MN=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
window.WxCharts.dayName=function(hours,sel){
  var hs=window.WxCharts.day(hours,sel);if(!hs.length)return'';
  var dates=[];hs.forEach(function(h){if(dates.indexOf(h.date)<0)dates.push(h.date);});
  var D=function(s){return new Date(s+'T12:00:00Z');},one=function(s,long){var t=D(s);return(long?DN[t.getUTCDay()]+', ':DN[t.getUTCDay()].slice(0,3)+' ')+MN[t.getUTCMonth()]+' '+t.getUTCDate();};
  if(dates.length===1)return one(dates[0],true);
  var run=dates.every(function(s,k){return!k||D(s)-D(dates[k-1])<864e5*1.5;});
  return(run?one(dates[0])+' \u2013 '+one(dates[dates.length-1]):dates.map(function(s){var t=D(s);return DN[t.getUTCDay()].slice(0,3)+' '+t.getUTCDate();}).join(', '))+' \u00b7 '+dates.length+' days';
};
// the new selection after a click: plain = that day alone (again: back to the next 24 h); add = toggle it in
// or out of the set; range = every day from the last one clicked to this one; di < 0 = clear
var ANCH={};
window.WxCharts.pick=function(cur,di,mode,key){
  if(di<0)return null;
  var arr=cur==null?[]:(Array.isArray(cur)?cur.slice():[cur]);
  if(mode==='range'&&ANCH[key]!=null){var a=ANCH[key],out=[];for(var k=Math.min(a,di);k<=Math.max(a,di);k++)out.push(k);return out.length===1?out[0]:out;}
  ANCH[key]=di;
  if(mode==='add'){var j=arr.indexOf(di);if(j>=0)arr.splice(j,1);else arr.push(di);arr.sort(function(a,b){return a-b;});
    return arr.length?(arr.length===1?arr[0]:arr):null;}
  return arr.length===1&&arr[0]===di?null:di;};
window.WxCharts.has=function(sel,d){if(sel==null||d==null||d==='')return false;d=+d;return Array.isArray(sel)?sel.indexOf(d)>=0:sel===d;};
// the chart heading: "Next 24 hours", the day, or the days - with a clear button once there are several
window.WxCharts.kick=function(el,hours,sel,uid){if(!el)return;
  if(sel==null){el.textContent='Next 24 hours';return;}
  el.innerHTML=window.WxCharts.dayName(hours,sel)+(Array.isArray(sel)?' <button type="button" class="cc-clr" onclick="wxDay(\''+uid+'\',-1)">\u00d7 clear</button>':'');};
// a click on a forecast table's day: wxDay(uid, index) goes to whichever page's handler owns that table,
// with how it was clicked: ctrl / cmd (or a long press on a phone) adds a day, shift picks a range
window.WxDayH=window.WxDayH||[];
var ADD_NEXT=false;
window.wxDay=function(uid,di,ev){ev=ev||window.event;
  var mode=(ev&&(ev.ctrlKey||ev.metaKey))||ADD_NEXT?'add':(ev&&ev.shiftKey?'range':'');ADD_NEXT=false;
  if(ev&&ev.shiftKey&&window.getSelection)try{window.getSelection().removeAllRanges();}catch(e){}
  window.WxDayH.some(function(f){return f(uid,di,mode);});};
// phones: a long press (half a second) on a day adds it to the selection; the click that follows is eaten
(function(){var tm=null,eat=false,sx=0,sy=0;
  function cell(e){return e.target.closest?e.target.closest('td[onclick*="wxDay"]'):null;}
  document.addEventListener('pointerdown',function(e){eat=false;if(e.pointerType==='mouse')return;var c=cell(e);if(!c)return;sx=e.clientX;sy=e.clientY;
    tm=setTimeout(function(){tm=null;eat=true;ADD_NEXT=true;if(navigator.vibrate)try{navigator.vibrate(12);}catch(x){}c.click();},500);},true);
  document.addEventListener('pointermove',function(e){if(tm&&Math.hypot(e.clientX-sx,e.clientY-sy)>10){clearTimeout(tm);tm=null;}},true);
  ['pointerup','pointercancel'].forEach(function(t){document.addEventListener(t,function(){if(tm){clearTimeout(tm);tm=null;}},true);});
  document.addEventListener('click',function(e){if(eat&&cell(e)&&!ADD_NEXT){eat=false;e.stopPropagation();e.preventDefault();}},true);
  document.addEventListener('contextmenu',function(e){if(cell(e))e.preventDefault();},true);
  var st=document.createElement('style');st.textContent='.cc-clr{margin-left:8px;border:1px solid var(--line);border-radius:999px;background:var(--card);padding:1px 8px;font:inherit;font-size:10.5px;font-weight:700;letter-spacing:.02em;text-transform:none;color:var(--mut);cursor:pointer;vertical-align:1px}.cc-clr:hover{border-color:var(--acc);color:var(--acc)}td[onclick*="wxDay"]{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}';
  document.head.appendChild(st);})();
})();
"""

# Camera view shared by the Trails and Mt Hood tabs. WxCams(root) wires one .cc-cams block
# (.cam-img, .cam-msg, .cam-cap, .cam-thumbs inside it) and returns show(list, i, onPick).
# A camera is {code} (USGS AshCam: live photo time; at night its last daylight photo) or
# {url, note} (a plain image URL, refreshed every 5 minutes).
CAMS_LIB_JS = r"""
(function(){
var ASH='https://volcview.wr.usgs.gov/ashcam-api/',CAMQ={};
var CLOCK=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',hour:'numeric',minute:'2-digit'});
var DAYCLK=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',weekday:'short',hour:'numeric',minute:'2-digit'});
function ago(ts){var m=Math.round((Date.now()/1000-ts)/60);return m<2?'just now':m<60?m+' min ago':m<48*60?Math.round(m/60)+' h ago':Math.round(m/1440)+' days ago';}
function stamp(ts){var d=new Date(ts*1000),today=new Date().toDateString()===d.toDateString();return (today?CLOCK:DAYCLK).format(d);}
function resolveCam(c){   // -> {url, ts, night, liveUrl, liveTs}; cached 5 minutes per camera
  var k=c.code||c.url,hit=CAMQ[k];if(hit&&Date.now()-hit.at<300000)return hit.p;
  var bust=(c.url&&c.url.indexOf('?')>=0?'&':'?')+'t='+Math.floor(Date.now()/300000),p;
  if(c.url)p=Promise.resolve({url:c.url+bust});   // a plain image URL: no timestamp to read
  else p=fetch(ASH+'webcamApi/webcam/'+c.code).then(function(r){return r.json();}).then(function(j){
      var n=j.webcam&&j.webcam.newestImage;if(!n)throw 0;
      var live={url:n.imageUrl,ts:n.imageTimestamp,liveUrl:n.imageUrl,liveTs:n.imageTimestamp};
      // daylight from the camera's own sunrise / sunset (civil twilight), 20 min inside each end;
      // the catalog's night flag starts hours early
      var sun=j.webcam.suninfo||{},up=sun.civil_twilight_sunrise_unixtime,down=sun.civil_twilight_sunset_unixtime;
      var isDay=function(ts){if(!up||!down)return true;var len=((down-up)%86400+86400)%86400,o=(((ts-up)%86400)+86400)%86400;return o>1200&&o<len-1200;};
      if(isDay(n.imageTimestamp))return live;
      // night: the newest photo is black - find the last daylight one
      return fetch(ASH+'imageApi/webcam/'+c.code+'/2/newestFirst/200').then(function(r){return r.json();}).then(function(h){
        var d=(h.images||[]).filter(function(x){return isDay(x.imageTimestamp);})[0];
        return d?{url:d.imageUrl,ts:d.imageTimestamp,night:true,liveUrl:n.imageUrl,liveTs:n.imageTimestamp}:live;});
    }).catch(function(){return{url:ASH+'images/webcams/'+c.code+'/current-medium.jpeg'+bust};});
  CAMQ[k]={at:Date.now(),p:p};return p;}
window.WxCams=function(root){
  var img=root.querySelector('.cam-img'),msg=root.querySelector('.cam-msg'),capEl=root.querySelector('.cam-cap'),strip=root.querySelector('.cam-thumbs');
  var list=[],cur=0,tok=0,liveOverride=false,onPick=null;
  function show(l,i,cb){
    if(l){list=l;onPick=cb||onPick;}
    var c=list[i],t=++tok;if(!c)return;if(i!==cur)liveOverride=false;cur=i;if(onPick)onPick(i);
    var src=c.page?' · <a href="'+c.page+'" target="_blank" rel="noopener">source ↗</a>':'';
    var cap=function(when){capEl.innerHTML='<b>'+c.label+'</b> · '+c.desc+'<br>'+when+src;};
    var put=function(url){msg.hidden=true;img.hidden=false;img.src=url;};
    img.onerror=function(){if(t!==tok)return;img.hidden=true;msg.textContent='This camera isn’t responding right now.';msg.hidden=false;};
    img.alt=c.label+' camera';cap('<span class="cam-when">Loading…</span>');
    resolveCam(c).then(function(r){
      if(t!==tok)return;
      if(!r.ts){put(r.url);cap('<span class="cam-when">'+(c.note||'Live camera')+'</span>');return;}
      var live=liveOverride||!r.night,ts=live?r.liveTs:r.ts,stale=Date.now()/1000-r.liveTs>6*3600;
      put(live?r.liveUrl:r.url);
      cap((r.night&&!live?'<span class="cam-night">Night now</span> · <span class="cam-when">last daylight view, ':'<span class="cam-when">Photo ')
        +stamp(ts)+' · '+ago(ts)+'</span>'
        +(stale?' · <span class="cam-night">camera may be offline</span>':'')
        +(r.night?(live?' · <button data-daylight>last daylight view</button>':' · <button data-live>show live</button>'):''));});
    // the other cameras, as thumbnails to switch to
    strip.innerHTML=list.map(function(x,j){return j===i?'':'<button data-cam="'+j+'" title="'+x.desc+'"><img alt="" data-k="'+j+'">'+x.label+'</button>';}).join('');
    list.forEach(function(x,j){if(j===i)return;resolveCam(x).then(function(r){if(t!==tok)return;var im=strip.querySelector('[data-k="'+j+'"]');if(im)im.src=r.url;});});
  }
  strip.addEventListener('click',function(ev){var b=ev.target.closest('[data-cam]');if(b)show(null,+b.dataset.cam);});
  capEl.addEventListener('click',function(ev){if(ev.target.closest('[data-live]')){liveOverride=true;show(null,cur);}
    else if(ev.target.closest('[data-daylight]')){liveOverride=false;show(null,cur);}});
  return{show:show};
};
})();
"""


CITY_JS = r"""
var HRS=__HRS__.map(function(c){return WxCharts.hours(c);}), SUN=__SUN__, MOON=__MOON__, NAMES=__CITYNAMES__, META=__CITYMETA__, cityMarkerEls=window.cityMarkerEls=[], ccSel=0, daySel=null;
var charts=WxCharts(document.getElementById('city-cc'),{grid:['temp','cloud','wind','pop','aqi','precip']});
// the charts: the next 24 hours, or the day clicked in the forecast table (click it again for the next 24)
function drawCharts(){var hs=HRS[ccSel]||[];charts.set(WxCharts.day(hs,daySel));
  WxCharts.kick(document.getElementById('cc-kicker'),hs,daySel,ccSel===S?'search':'city'+ccSel);
  var d=document.getElementById('city_detail_'+ccSel);
  if(d)d.querySelectorAll('td.dsum').forEach(function(c){c.classList.toggle('dsel',WxCharts.has(daySel,c.dataset.d!=null?c.dataset.d:(c.className.match(/\bd(\d+)\b/)||[])[1]));});}
WxDayH.push(function(uid,di,mode){if(uid!=='city'+ccSel&&!(uid==='search'&&ccSel===S))return false;daySel=WxCharts.pick(daySel,di,mode,'city');drawCharts();
  WxState.set('cday',daySel==null?null:{d:daySel,on:WxState.today});return true;});
// the page header: the selected city's sunrise, sunset and daylight, and the moon
function sunLine(i){var el=document.getElementById('city-sun'),s=SUN[i];if(!el||!s)return;
  el.innerHTML='<span class="cs-city">'+NAMES[i]+'</span>'
    +'<span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 18h16M7 18a5 5 0 0 1 10 0M12 5v3M5.6 9.6l2 2M18.4 9.6l-2 2" fill="none" stroke="#E8A317" stroke-width="1.8" stroke-linecap="round"/></svg>Sunrise <b>'+s.rise+'</b></span>'
    +'<span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 18h16M7 18a5 5 0 0 1 10 0M12 12V7M9.5 9.5 12 12l2.5-2.5" fill="none" stroke="#D9580F" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>Sunset <b>'+s.set+'</b></span>'
    +'<span>Daylight <b>'+s.len+'</b> <em>'+(s.delta<0?'−'+(-s.delta):'+'+s.delta)+' min tomorrow</em></span>'
    +'<span class="cs-moon">'+MOON.emoji+' '+MOON.name+' <em>'+MOON.pct+'% lit</em></span>';}
// the chosen city: its charts, its marker, its sun times, and only its 7-day forecast below
window.selectCity=function(i,init){
  if(i===undefined)i=ccSel;ccSel=i;sunLine(i);
  if(!init)WxState.set('city',i===S?'town':i);
  var s=document.getElementById('cc-city');if(s){s.value=i;document.getElementById('cc-name').textContent=s.options[i].text;
    var pl=document.getElementById('cc-place');if(pl)pl.textContent=s.options[i].text;}
  var mt=document.getElementById('cy-meta');if(mt)mt.textContent=META[i]||'';
  cityMarkerEls.forEach(function(el,j){el.classList.toggle('sel',j===i);});
  NAMES.forEach(function(_,j){var d=document.getElementById('city_detail_'+j);if(d)d.hidden=j!==i;});
  drawCharts();   // (the chosen day stays chosen, so towns compare day for day)
  if(typeof showTide==='function')showTide();
};

// ---------- tides: NOAA's highs and lows drawn as a curve (coastal towns, default or searched) ----------
// times are wall-clock ms (the local time read as if UTC); OFF = the UTC offset in seconds
var DAY=864e5,LL=__LATLON__,TIDES=__TIDES__,TIDE_ST=__TIDEST__,OFF=__OFF__,COAST=__COAST__;
function sunUTC(lat,lon,day){   // day = a local date's wall-clock midnight -> [sunrise, sunset] epoch ms (NOAA, as sun_times())
  var n=(day-Date.UTC(new Date(day).getUTCFullYear(),0,1))/DAY+1,g=2*Math.PI/365*(n-1);
  var eqt=229.18*(0.000075+0.001868*Math.cos(g)-0.032077*Math.sin(g)-0.014615*Math.cos(2*g)-0.040849*Math.sin(2*g));
  var dec=0.006918-0.399912*Math.cos(g)+0.070257*Math.sin(g)-0.006758*Math.cos(2*g)+0.000907*Math.sin(2*g)-0.002697*Math.cos(3*g)+0.00148*Math.sin(3*g);
  var la=lat*Math.PI/180,ha=Math.acos(Math.cos(90.833*Math.PI/180)/(Math.cos(la)*Math.cos(dec))-Math.tan(la)*Math.tan(dec))*180/Math.PI;
  return[day+(720-4*(lon+ha)-eqt)*6e4,day+(720-4*(lon-ha)-eqt)*6e4];}
var WD=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
function clock(ms,short){var d=new Date(ms),h=d.getUTCHours(),m=d.getUTCMinutes(),mm=(m<10?'0':'')+m;
  return short?((h%12)||12)+':'+mm+(h<12?'a':'p'):((h%12)||12)+':'+mm+(h<12?' am':' pm');}
function tideSVG(ev,lat,lon,off,id){   // ev: [{t, ft, hi}] -> the six days' curve
  var now=Date.now()+off*1000,t0=Math.floor(now/DAY)*DAY,t1=t0+7*DAY,W=960,H=230,pl=34,pr=8,pt=32,pb=24;
  var fts=ev.map(function(e){return e.ft;}),lo=Math.min(0,Math.min.apply(null,fts))-1.6,hi=Math.max.apply(null,fts)+1.8;
  var X=function(t){return pl+(t-t0)/(t1-t0)*(W-pl-pr);},Y=function(v){return pt+(hi-v)/(hi-lo)*(H-pt-pb);},f1=function(v){return v.toFixed(1);};
  function height(t){for(var k=0;k+1<ev.length;k++){var a=ev[k],b=ev[k+1];if(a.t<=t&&t<=b.t){var f=(t-a.t)/(b.t-a.t);   // half-cosine between extremes
    return(a.ft+b.ft)/2+(a.ft-b.ft)/2*Math.cos(Math.PI*f);}}return null;}
  var P=[];for(var t=t0;t<=t1;t+=20*6e4){var v=height(t);if(v!=null)P.push([X(t),Y(v)]);}
  if(P.length<2)return'';
  var line='M'+P.map(function(p){return f1(p[0])+','+f1(p[1]);}).join('L'),base=Y(lo),z=Y(0),s=[];
  for(var k=-1;k<7;k++){   // nights (sunset to sunrise): tide-pooling wants daylight
    var a=Math.max(t0,sunUTC(lat,lon,t0+k*DAY)[1]+off*1000),b=Math.min(t1,sunUTC(lat,lon,t0+(k+1)*DAY)[0]+off*1000);
    if(b>a)s.push('<rect x="'+f1(X(a))+'" y="'+(pt-4)+'" width="'+f1(X(b)-X(a))+'" height="'+(H-pt-pb+4)+'" fill="var(--soft)"/>');}
  for(k=0;k<7;k++){var d=t0+k*DAY,dt=new Date(d);   // a hairline at each midnight and the day's name
    s.push('<line x1="'+f1(X(d))+'" x2="'+f1(X(d))+'" y1="'+(pt-18)+'" y2="'+(H-pb)+'" stroke="var(--line)"/><text x="'+f1(X(d)+5)+'" y="'+(pt-9)+'" class="td-day">'+WD[dt.getUTCDay()].toUpperCase()+' '+dt.getUTCDate()+'</text>');}
  // water, and teal only between the curve and the 0 ft line where it dips below (minus tides)
  var last=P[P.length-1][0],first=P[0][0];
  s.push('<clipPath id="tclip'+id+'"><rect x="'+pl+'" y="'+f1(z)+'" width="'+(W-pl-pr)+'" height="'+f1(base-z)+'"/></clipPath>');
  s.push('<path d="'+line+'L'+f1(last)+','+f1(base)+'L'+f1(first)+','+f1(base)+'Z" fill="var(--tide)" fill-opacity=".75"/>');
  s.push('<path d="'+line+'L'+f1(last)+','+f1(z)+'L'+f1(first)+','+f1(z)+'Z" fill="var(--rainink)" fill-opacity=".6" clip-path="url(#tclip'+id+')"/>');
  var top=Math.floor(hi-1.8);
  s.push('<line x1="'+pl+'" x2="'+(W-pr)+'" y1="'+f1(z)+'" y2="'+f1(z)+'" stroke="#8A9AA8" stroke-dasharray="3 3"/><text x="'+(pl-5)+'" y="'+f1(z+3.5)+'" text-anchor="end" class="td-ax">0′</text>'
    +'<text x="'+(pl-5)+'" y="'+f1(Y(top)+3.5)+'" text-anchor="end" class="td-ax">'+top+'′</text>');
  s.push('<path d="'+line+'" fill="none" stroke="#1F5F8B" stroke-width="1.8" stroke-linejoin="round"/>');
  if(now>=t0&&now<=t1)s.push('<line x1="'+f1(X(now))+'" x2="'+f1(X(now))+'" y1="'+(pt-4)+'" y2="'+(H-pb)+'" stroke="var(--acc)" stroke-width="1.5"/><text x="'+f1(X(now)+3)+'" y="'+(H-pb+13)+'" class="td-now">now</text>');
  ev.forEach(function(e){if(e.t<t0||e.t>t1)return;   // highs and lows: a dot (hover for height and time) and the time
    var x=X(e.t),y=Y(e.ft),minus=!e.hi&&e.ft<0,tip=(e.hi?'High ':'Low ')+e.ft.toFixed(1).replace('-','−')+'′ at '+WD[new Date(e.t).getUTCDay()]+' '+clock(e.t).toUpperCase();
    s.push('<circle cx="'+f1(x)+'" cy="'+f1(y)+'" r="'+(minus?4:3)+'" fill="'+(minus?'#0B7A87':'#1F5F8B')+'" stroke="var(--card)" stroke-width="1.5"><title>'+tip+'</title></circle>');
    s.push(e.hi?'<text x="'+f1(x)+'" y="'+f1(y-7)+'" text-anchor="middle" class="td-hi">'+clock(e.t,1)+'</text>'
      :'<text x="'+f1(x)+'" y="'+f1(y+15)+'" text-anchor="middle" class="td-lo'+(minus?' td-minus':'')+'">'+clock(e.t,1)+'</text>');});
  return'<svg class="tide-svg" viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Tides, next seven days">'+s.join('')+'</svg>';}
function tideBox(ev,station,lat,lon,off,id){var svg=tideSVG(ev,lat,lon,off,id);if(!svg)return'';
  return'<div class="tide-box"><div class="tide-h">Tides <span>NOAA · '+station+' · feet above mean lower low water · grey = night · <i class="minus">minus tides</i> are the best for tide-pooling · hover a high or low for its exact time</span></div>'+svg+'</div>';}
function evOf(rows){return rows.map(function(r){return{t:Date.parse(r[0]+':00Z'),ft:r[1],hi:r[2]};});}
// the selected city's tides go under its charts (cc-extra); built once per city
var TIDE_HTML={};Object.keys(TIDES).forEach(function(i){TIDE_HTML[i]=tideBox(evOf(TIDES[i].ev),TIDES[i].st,LL[i][0],LL[i][1],OFF,'c'+i);});
function showTide(){var x=document.getElementById('cc-extra');if(x)x.innerHTML=TIDE_HTML[ccSel]||'';}

// ---------- the daily weather art in the Cities table (owner: like the volcano pins): the day's sky drawn
// as a little scene - sun behind, clouds in front (more and greyer as the day clouds over), rain / snow
// falling (more columns with a higher chance), wind streaks when gusts reach 30 mph - and its name under it.
// d: sky = daytime cloud cover %, r = liquid in, s = snow in, pop = highest chance %, g = highest gust ----------
var CYC='M-4.5 2H4.5A2 2 0 0 0 4 -1.8A2.6 2.6 0 0 0 -0.5 -2.6A2.3 2.3 0 0 0 -4.3 -0.6A1.5 1.5 0 0 0 -4.5 2Z';
function cyCloud(x,y,sc,c){return'<path d="'+CYC+'" transform="translate('+x+' '+y+') scale('+sc+')" fill="'+c+'" stroke="#2E3440" stroke-width="'+(0.5/sc).toFixed(2)+'" stroke-linejoin="round"/>';}
function cySun(x,y,r){var o='';for(var k=0;k<8;k++){var a=k*Math.PI/4;o+='<line x1="'+(x+Math.cos(a)*(r+0.9)).toFixed(2)+'" y1="'+(y+Math.sin(a)*(r+0.9)).toFixed(2)+'" x2="'+(x+Math.cos(a)*(r+2.3)).toFixed(2)+'" y2="'+(y+Math.sin(a)*(r+2.3)).toFixed(2)+'"/>';}
  return'<g stroke="#F2A516" stroke-width=".9" stroke-linecap="round">'+o+'</g><circle cx="'+x+'" cy="'+y+'" r="'+r+'" fill="#FFC83D" stroke="#E0931A" stroke-width=".55"/>';}
function cyFall(kind,cols,x0,x1,y0){var o='',n=0;
  for(var c=0;c<cols;c++)for(var row=0;row<3;row++){var x=x0+(x1-x0)*(cols>1?c/(cols-1):0.5)+(row%2?1.1:0),y=y0+row*4.2+(c%2?1.6:0),k=kind==='mix'?(n%2?'snow':'rain'):kind,
    st='style="animation-delay:'+((n*0.37)%1.3).toFixed(2)+'s"';n++;
    o+=k==='snow'?'<circle class="wx-fall" '+st+' cx="'+x.toFixed(1)+'" cy="'+y.toFixed(1)+'" r=".95" fill="#fff" stroke="#7A5A99" stroke-width=".5"/>'
      :'<line class="wx-fall" '+st+' x1="'+x.toFixed(1)+'" y1="'+y.toFixed(1)+'" x2="'+(x-0.8).toFixed(1)+'" y2="'+(y+2.5).toFixed(1)+'" stroke="#0E9AAE" stroke-width=".85" stroke-linecap="round"/>';}
  return o;}
function cyWind(){return'<g fill="none" stroke="#6F7FD1" stroke-width=".8" stroke-linecap="round">'
  +'<path class="wx-blow" d="M1 21H11Q13.4 21 13.4 19.2Q13.4 17.9 12.1 17.9"/><path class="wx-blow" style="animation-delay:.4s" d="M-1 24.5H15"/>'
  +'<path class="wx-blow" style="animation-delay:.8s" d="M2 28H9Q11.2 28 11.2 29.6Q11.2 30.6 10.2 30.6"/></g>';}
function cyArt(d){
  var W='#F4F6F9',G='#C9D0DA',D='#A9B2BF',o='',name;
  var ty=d.s>=0.05&&d.r>0?(d.s/(d.r*10)>=0.8?'snow':d.s/(d.r*10)>0.2?'mix':'rain'):'rain';
  var wet=d.r>=0.01&&d.pop>=30,cols=d.pop>=75?5:d.pop>=50?4:3;
  if(wet&&(d.pop>=70||d.r>=0.15)){   // a wet day: storm clouds, falling all across
    o=cyCloud(14,9,1.55,D)+cyCloud(24,10.5,1.25,G)+cyFall(ty,cols,9,29,15);
    name={rain:'Rain',snow:'Snow',mix:'Rain & snow'}[ty];}
  else if(wet){   // showers: the sun still gets through
    o=cySun(13,8,3.6)+cyCloud(22,11,1.5,G)+cyFall(ty,Math.min(cols,3),17,27,16);
    name={rain:'Showers',snow:'Snow showers',mix:'Rain & snow showers'}[ty];}
  else if(d.sky<20){o=cySun(20,13,5.2);name='Sunny';}
  else if(d.sky<40){o=cySun(17,11,4.6)+cyCloud(26,17,1.15,W);name='Mostly sunny';}
  else if(d.sky<65){o=cySun(15,10,4.2)+cyCloud(23,15.5,1.6,W);name='Partly cloudy';}
  else if(d.sky<85){o=cySun(13,8.5,3.4)+cyCloud(17,15,1.5,W)+cyCloud(26,13,1.3,W);name='Mostly cloudy';}
  else{o=cyCloud(14,12,1.6,G)+cyCloud(25,14,1.45,W);name='Cloudy';}
  if(d.g>=30){o+=cyWind();name+=', windy';}
  return'<svg viewBox="0 0 40 32"><title>'+name+'</title>'+o+'</svg>';}
function cyArtFill(root){(root||document).querySelectorAll('.cy-art[data-wx]').forEach(function(el){
  try{var d=JSON.parse(el.dataset.wx);el.innerHTML=cyArt(d);el.setAttribute('aria-label',el.querySelector('title').textContent);el.removeAttribute('data-wx');}catch(e){}});}
cyArtFill(document.getElementById('page0'));
window.cyArt=cyArt;

// the Cities table for a searched town: the same markup as city_rows() in weather_dashboard.py
function cityTable(pt,uid){
  var D=window.WxPoint.days(pt),lo=Infinity,hi=-Infinity,row={time:'',temp:'',pop:'',amt:'',gust:''};
  D.forEach(function(d){d.h.forEach(function(h){lo=Math.min(lo,h.temp);hi=Math.max(hi,h.temp);});});lo-=3;hi+=3;
  var TB=function(t){return t>=80?'#ED1E29':t>=70?'#FAA21B':t>=50?'#6BBF68':t>=35?'#4FB1BE':'#368994';};
  var mx=function(H,k){return Math.max.apply(null,H.map(function(h){return h[k]||0;}));};
  D.forEach(function(d,di){var H=d.h,dt=new Date(d.date+'T12:00:00Z'),wk=dt.getUTCDay()===0||dt.getUTCDay()===6?' wkd':'';
    var td='<td class="d'+di+' dsum'+wk+'" data-d="'+di+'" onclick="wxDay(\''+uid+'\','+di+')" title="Show this day in the charts">';
    var tx=Math.round(mx(H,'temp')),tn=Math.round(Math.min.apply(null,H.map(function(h){return h.temp;})));
    var p=Math.round(mx(H,'pop')),rain=H.reduce(function(a,h){return a+h.p;},0),snow=H.reduce(function(a,h){return a+h.s;},0),g=mx(H,'gust'),w=mx(H,'wind');
    var dayH=H.filter(function(h){var hr=+h.t.slice(11,13);return hr>=8&&hr<=17;});if(!dayH.length)dayH=H;
    var art=cyArt({sky:dayH.reduce(function(a,h){return a+(h.sky||0);},0)/dayH.length,r:rain,s:snow,pop:p,g:g});
    row.time+=td+'<div class="dh"><b>'+['Sun','Mon','Tue','Wed','Thu','Fri','Sat'][dt.getUTCDay()]+'</b> <span>'+dt.getUTCDate()+'</span>'+(di===0?' <span class="tt">TODAY</span>':'')+'</div><div class="cy-art" role="img">'+art+'</div></td>';
    row.temp+=td+'<div class="cy-plot"><div class="cy-rng" style="top:'+((hi-tx)/(hi-lo)*100).toFixed(1)+'%;bottom:'+((tn-lo)/(hi-lo)*100).toFixed(1)+'%;background:linear-gradient('+TB(tx)+','+TB(tn)+')"><b>'+tx+'°</b><em>'+tn+'°</em></div></div></td>';
    row.pop+=td+'<div class="cy-pop'+(p?'':' z')+'"><div class="cy-pbar"><i style="width:'+p+'%;opacity:'+(0.35+0.65*p/100).toFixed(2)+'"></i></div><span>'+p+'%</span></div></td>';
    row.amt+=td+(snow>=0.05?'<div class="cy-amt snow">'+snow.toFixed(1)+'″<small>snow</small></div>':rain>=0.005?'<div class="cy-amt rain">'+rain.toFixed(2)+'″</div>':'<div class="cy-amt none">—</div>')+'</td>';
    row.gust+=td+'<span class="cy-g" style="color:'+(g>=45?'#D11A24':g>=30?'#D9730D':'var(--ink)')+'">'+Math.round(g)+'</span><span class="cy-u">mph</span><div class="cy-w">wind '+Math.round(w)+'</div></td>';});
  var ri=function(n){return'<svg class="rl" aria-hidden="true"><use href="#ri-'+n+'"/></svg>';};
  return'<table class="cy-tbl"><tr><th></th>'+row.time+'</tr><tr><th>'+ri('temp')+'High / low</th>'+row.temp+'</tr><tr><th>'+ri('chance')+'Chance of rain</th>'+row.pop+'</tr>'
    +'<tr><th>'+ri('drop')+'Rain / snow</th>'+row.amt+'</tr><tr><th>'+ri('wind')+'Wind gusts</th>'+row.gust+'</tr></table>';}

// ---------- search any Oregon / Washington town: forecast live in this browser, nothing kept ----------
var S=NAMES.length,sInput=document.getElementById('city-q'),sList=document.getElementById('city-q-list'),sTok=0,tTok=0,sTimer;
function esc(t){return String(t).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
function kmTo(a,b,c,d){var R=6371,p1=a*Math.PI/180,p2=c*Math.PI/180,dl=(d-b)*Math.PI/180;
  return 2*R*Math.asin(Math.sqrt(Math.pow(Math.sin((p2-p1)/2),2)+Math.cos(p1)*Math.cos(p2)*Math.pow(Math.sin(dl/2),2)));}
function lookup(qs){var tok=++sTok;
  fetch('https://geocoding-api.open-meteo.com/v1/search?name='+encodeURIComponent(qs)+'&count=25&language=en&countryCode=US&format=json')
    .then(function(r){return r.json();}).then(function(j){if(tok!==sTok)return;
      var R=(j.results||[]).filter(function(x){return x.admin1==='Oregon'||x.admin1==='Washington';}).slice(0,7);
      sList.innerHTML=R.length?R.map(function(x,k){return'<button type="button" data-k="'+k+'"><b>'+esc(x.name)+'</b><span>'+esc((x.admin2?x.admin2+' County, ':'')+(x.admin1==='Oregon'?'OR':'WA'))+'</span></button>';}).join('')
        :'<div class="cq-none">No town by that name in Oregon or Washington</div>';
      sList.hidden=false;sList._r=R;})
    .catch(function(){if(tok===sTok){sList.innerHTML='<div class="cq-none">Search is unavailable right now</div>';sList.hidden=false;}});}
sInput.addEventListener('input',function(){clearTimeout(sTimer);var v=sInput.value.trim();
  if(v.length<2){sList.hidden=true;return;}sTimer=setTimeout(function(){lookup(v);},250);});
sInput.addEventListener('keydown',function(e){if(e.key==='Enter'){e.preventDefault();var b=sList.querySelector('[data-k]');if(b&&!sList.hidden)b.click();}
  else if(e.key==='Escape')sList.hidden=true;});
document.addEventListener('click',function(e){if(!e.target.closest('.city-search'))sList.hidden=true;});
sList.addEventListener('click',function(e){var b=e.target.closest('[data-k]');if(!b)return;var g=sList._r[+b.dataset.k];
  sList.hidden=true;sInput.value='';sInput.blur();showTown(g);});
var sMarker=null,sDetail=document.getElementById('city_detail_'+S);
function clearTown(){if(sMarker){sMarker.remove();sMarker=null;}delete cityMarkerEls[S];
  var o=document.querySelector('#cc-city option[value="'+S+'"]');if(o)o.remove();
  sDetail.hidden=true;sDetail.innerHTML='';delete TIDE_HTML[S];HRS.length=SUN.length=NAMES.length=S;if(ccSel===S)selectCity(0);}
function sunFor(lat,lon,off){var t0=Math.floor((Date.now()+off*1000)/DAY)*DAY,a=sunUTC(lat,lon,t0),b=sunUTC(lat,lon,t0+DAY);
  var d0=(a[1]-a[0])/6e4,d1=(b[1]-b[0])/6e4;
  return{rise:clock(a[0]+off*1000),set:clock(a[1]+off*1000),len:Math.floor(d0/60)+'h '+Math.floor(d0%60)+'m',delta:Math.round(d1-d0)};}
async function showTown(g){
  var name=g.name,st=(g.admin1==='Oregon'?'OR':'WA'),lat=g.latitude,lon=g.longitude,ele=g.elevation||0,tok=++tTok,here=!!g.here;
  if(g.label!==undefined){here=!!g.label;}   // (restored after a refresh: quiet load, original label)
  clearTown();NAMES[S]=name;
  if(!here&&g.label===undefined){   // (your location / a restore: the current city stays up until ready)
    sDetail.innerHTML='<div class="cq-status">Getting the forecast for '+esc(name)+'…</div>';sDetail.hidden=false;
    NAMES.forEach(function(_,j){var d=document.getElementById('city_detail_'+j);if(d&&j!==S)d.hidden=true;});}
  try{
    var P=[{p:{lat:lat,lon:lon,ele:ele}}],f=await window.WxPoint.forecast(P),pt=P[0];if(tok!==tTok)return;
    var h24=pt.all.slice(0,24),today=pt.hours.slice(pt.now).filter(function(h){return h.t.slice(0,10)===pt.hours[pt.now].t.slice(0,10);});
    var hi=Math.max.apply(null,today.map(function(h){return h.temp;})),lo=Math.min.apply(null,today.map(function(h){return h.temp;}));
    var ic=window.WxPoint.icon(pt.hours.slice(pt.now,pt.now+12));
    HRS[S]=pt.all;SUN[S]=sunFor(lat,lon,f.off);META[S]=Math.round(ele*3.28084).toLocaleString('en-US')+'′ · '+lat.toFixed(3)+', '+lon.toFixed(3)+(here?' · your location, not saved':' · searched, not saved');
    var o=document.createElement('option');o.value=S;o.textContent=here?name:name+', '+st;document.getElementById('cc-city').appendChild(o);
    // its pill on the map, dashed: it goes away with the next search or the ×
    var mk=window.cityMarkers;mk[S]={name:name,lat:lat,lon:lon,icon:ic,feels:h24[0].feels,now:h24[0].temp,wnow:h24[0].wind,gnow:h24[0].gust,gust:h24[0].gust,hi:Math.round(hi),
      rain24:Math.round(h24.reduce(function(a,h){return a+(h.ty?h.p:0);},0)*100)/100};
    var el=document.createElement('div');el.className='weather-marker searched'+(here?' here':'');
    el.innerHTML='<span class="wm-ic">'+ic+'</span><span class="wm-name">'+esc(name)+'</span><span class="wm-temp"></span>';
    el.addEventListener('click',function(){selectCity(S);});cityMarkerEls[S]=el;
    var map=window.cityMap;if(map){sMarker=new mapboxgl.Marker({element:el,anchor:'left'}).setLngLat([lon,lat]).addTo(map);
      if(!map.getBounds().contains([lon,lat]))map.easeTo({center:[lon,lat],duration:800});}
    if(window.cityPills)window.cityPills();
    // tides only for coastal towns: within 5 miles of salt water (COAST: the OR/WA coastline, outer coast,
    // estuaries and bays, the Strait and Puget Sound; coast_or_wa.json). Then the NOAA station within 25 km;
    // the nearest is often up a river (Seaside's is on the Youngs River), where the tide runs late, so a
    // station east of the town counts double that distance
    var coastKm=Infinity;COAST.forEach(function(c){var d=kmTo(lat,lon,c[1],c[0]);if(d<coastKm)coastKm=d;});
    var best=null;if(coastKm<=8.05)TIDE_ST.forEach(function(s){var d=kmTo(lat,lon,s[2],s[3]),e=d+2*Math.max(0,s[3]-lon)*79;
      if(d<=25&&(!best||e<best.e))best={id:s[0],name:s[1],d:d,e:e};});
    sDetail.innerHTML='<div class="cq-bar">'+(here?'Your location, not saved':'Searched town, not saved')+'<button type="button" class="cq-clear" aria-label="Clear the searched town">× Clear</button></div>'
      +'<div class="city-detail-body"><div class="scroll-wrap">'+cityTable(pt,'search')+'</div>'
      +'<p class="cq-foot">'+(pt.nws?'National Weather Service forecast':'Open-Meteo forecast')+' at the town’s elevation, computed live in your browser (the same engine as Trail Forecast)</p></div>';
    sDetail.querySelector('.cq-clear').addEventListener('click',function(){++tTok;clearTown();WxState.set('town',null);if(WxState.get('city')==='town')WxState.set('city',0);});
    WxState.set('town',{name:name,admin1:g.admin1,latitude:lat,longitude:lon,elevation:ele,here:here});
    selectCity(S);
    if(best){var d0=new Date(Date.now()+f.off*1000-DAY),ymd=d0.toISOString().slice(0,10).replace(/-/g,'');
      fetch('https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?product=predictions&datum=MLLW&station='+best.id+'&time_zone=lst_ldt&units=english&interval=hilo&format=json&begin_date='+ymd+'&range=216&application=oregon-weather-dashboard')
        .then(function(r){return r.json();}).then(function(j){if(tok!==tTok)return;var p=j.predictions||[];if(p.length<4)return;
          var ev=p.map(function(x){return{t:Date.parse(x.t.replace(' ','T')+':00Z'),ft:+x.v,hi:x.type==='H'};});
          TIDE_HTML[S]=tideBox(ev,esc(best.name)+' ('+(best.d*0.621371).toFixed(1)+' mi away)',lat,lon,f.off,'s');if(ccSel===S)showTide();})
        .catch(function(){});}
  }catch(e){if(tok!==tTok)return;if(here){clearTown();return;}sDetail.innerHTML='<div class="cq-status err">'+esc((e&&e.message)||'The forecast couldn’t be loaded.')+'</div>';}
}
selectCity(0,true);

// ---------- the installed phone app opens on where you are (owner, 2026-10-13): within 10 miles of one of
// the cities -> that city; anywhere else in Oregon / Washington -> a live forecast for the spot (like a
// searched town), named after the nearest place by OpenStreetMap's Nominatim. Only in the installed app
// (display-mode standalone), never in a browser tab. Nothing is stored; the location only goes into the
// same forecast requests a search makes. A city or town picked before the fix arrives wins. ----------
var locT0=Date.now(),locPicked=false;
document.getElementById('cc-city').addEventListener('change',function(){locPicked=true;});
async function locateAt(lat,lon){
  if(locPicked||ccSel!==0||NAMES.length>S)return 'skipped: you already picked';
  if(lat<41.9||lat>49.1||lon<-124.9||lon>-116.4)return 'outside Oregon / Washington';
  var best=-1,bd=Infinity;for(var i=0;i<S;i++){var d=kmTo(lat,lon,LL[i][0],LL[i][1]);if(d<bd){bd=d;best=i;}}
  if(bd<=16.1){if(best!==ccSel)selectCity(best);return 'near '+NAMES[best];}   // 10 miles
  var name='Your location',state=lat>46.1?'Washington':'Oregon',ele=0;   // (no town around: stays "Your location")
  try{var r=await (await fetch('https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=14&lat='+lat.toFixed(4)+'&lon='+lon.toFixed(4))).json(),a=r.address||{};
    var place=a.city||a.town||a.village||a.hamlet||a.locality;if(place)name='Near '+place;if(a.state==='Oregon'||a.state==='Washington')state=a.state;}catch(e){}
  try{ele=(await (await fetch('https://api.open-meteo.com/v1/elevation?latitude='+lat.toFixed(4)+'&longitude='+lon.toFixed(4))).json()).elevation[0]||0;}catch(e){}
  if(locPicked||ccSel!==0||NAMES.length>S)return 'skipped: you picked while it looked';
  await showTown({name:'📍 '+name,admin1:state,latitude:lat,longitude:lon,elevation:ele,here:true});
  return 'forecast for '+name;}
window.wxLocateAt=locateAt;   // (for testing from the console)
// after a refresh: back to the city / town and day you had (and no location lookup - that's for a fresh open)
(function(){var c=WxState.get('city'),tw=WxState.get('town'),cd=WxState.get('cday');
  if(c===undefined&&!tw)return;
  locPicked=true;
  var day=function(){if(cd&&cd.on===WxState.today){daySel=cd.d;drawCharts();}};
  if(c==='town'&&tw)showTown(Object.assign({},tw,{here:true,label:tw.here})).then(day);
  else if(typeof c==='number'&&c>0&&c<S){selectCity(c);day();}
  else day();})();
if(!locPicked&&((window.matchMedia&&matchMedia('(display-mode: standalone)').matches)||navigator.standalone===true)&&navigator.geolocation)
  navigator.geolocation.getCurrentPosition(function(pos){locateAt(pos.coords.latitude,pos.coords.longitude);},function(){},
    {enableHighAccuracy:false,timeout:10000,maximumAge:15*60000});
"""


# Cities + Volcanos, "layout A" (owner): the selected place's forecast table with the hourly charts
# under it in the left 2/3, the map the full height of both in the right 1/3. The narrow Cities map
# stacks its search box over the shading switch.
LAYOUT_CSS = """
.lay-a { display:grid; grid-template-columns:minmax(0,2fr) minmax(0,1fr); gap:14px; align-items:stretch; margin-bottom:28px; }
.lay-a .la-main { display:flex; flex-direction:column; gap:14px; min-width:0; }
.lay-a .la-main .detail-list { margin:0; }
.lay-a .la-main .city-detail { margin-bottom:0; }
.lay-a .la-map { min-width:0; display:flex; flex-direction:column; }
.lay-a .la-map .map-wrap { flex:1; display:flex; flex-direction:column; margin:0; }
.lay-a .city-mapbox { flex:1; min-height:600px; display:flex; flex-direction:column; }
.lay-a #citymap, .lay-a #trailmap { flex:1; height:auto; min-height:600px; }
.lay-a .cc-panel { flex:none; }
.lay-a .scroll-wrap table, .lay-a .tl-tbl { width:100%; }
.cc-charts.cc-grid { flex:none; overflow:visible; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; align-items:stretch; padding-top:12px; }
.cc-grid .cc-chart { background:var(--card2); border:1px solid var(--line); border-radius:9px; padding:9px 10px 4px; }
.cc-grid .cc-ct { padding-bottom:6px; margin-bottom:2px; border-bottom:1px solid var(--soft); font-size:12.5px; flex-wrap:wrap; row-gap:2px; }
.cc-grid .cc-band { fill:var(--soft); }
.cc-extra:empty { display:none; }
.cc-extra .tide-box { box-shadow:none; background:var(--card2); border:1px solid var(--line); border-radius:9px; margin:14px 0 0; }
.cc-charts.cc-grid.one { grid-template-columns:minmax(0,1fr); }
.cc-charts.cc-grid[hidden] { display:none; }
.cc-chart svg { touch-action:pan-y; }   /* a sideways drag scrubs the hours; up/down still scrolls the page */   /* (the grid's display would beat [hidden]: Volcanos' camera view) */
#page0 .city-search { right:10px; width:auto; }
#page0 .city-wash { top:46px; }
@media (max-width:1000px) { .lay-a { grid-template-columns:minmax(0,1fr); } .lay-a .city-mapbox, .lay-a #citymap, .lay-a #trailmap { min-height:460px; } }
"""


def build_cities_page():
    # --- Single source of truth: fetch detail + extract summary in one pass ---
    summaries = []; detail_bodies = []; detail_css = ""
    print(f"Fetching {len(CITIES)} cities ({FETCH_WORKERS} at a time)...")
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
        rendered = list(ex.map(lambda ic: render_hike_forecast(
            [{"name": ic[1]["name"], "lat": ic[1]["lat"], "lon": ic[1]["lon"]}],
            ic[1]["name"], "city" + str(ic[0]), nws_pts=[nws.point(ic[1]["lat"], ic[1]["lon"])], city=True), enumerate(CITIES)))
    for ci, (city, (full_html, sm)) in enumerate(zip(CITIES, rendered)):
        print(f"  {city['name']}")
        sm["name"] = city["name"]; sm["lat"] = city["lat"]; sm["lon"] = city["lon"]
        if city["name"] == "Portland":
            WIDGET["city_days"] = sm.get("days") or []
            WIDGET["city_hrs"] = sm.get("hrs") or {}   # every hour from now (the 3-hourly widget)
            _d0 = datetime.now(ZoneInfo("America/Los_Angeles")).date()
            WIDGET["city_sun"] = [[x.isoformat() for x in sun_times(city["lat"], city["lon"], _d0 + timedelta(days=k), "America/Los_Angeles")]
                                  for k in range(3)]
        summaries.append(sm)
        if ci == 0:
            css_m = re.search(r'<style>(.*?)</style>', full_html, re.DOTALL)
            detail_css = css_m.group(1) if css_m else ""
        body_m = re.search(r'<body>(.*?)</body>', full_html, re.DOTALL)
        body_content = body_m.group(1) if body_m else full_html
        body_content = re.sub(r'<!-- MAP -->.*?<!-- /MAP -->\s*', '', body_content, flags=re.DOTALL, count=1)
        detail_bodies.append(body_content)
        print(f"  {sm.get('hi',0):.0f}/{sm.get('lo',0):.0f}F wind {sm.get('wind',0):.0f}mph precip {sm.get('precip',0)}%")

    # --- Build dashboard HTML ---
    markers_json = json.dumps([{
        "name": s["name"], "lat": s["lat"], "lon": s["lon"],
        "hi": round(s["hi"]), "lo": round(s["lo"]), "wind": round(s["wind"]),
        "gust": round(s["gust"]), "precip": s["precip"], "clouds": round(s["clouds"]),
        "icon": s["icon"], "rain": round(s["rain"], 2),
        # right now (the first hour ahead): the pills show "feels like"
        "feels": (s.get("h24") or [{}])[0].get("feels"), "now": (s.get("h24") or [{}])[0].get("temp"),
        "wnow": (s.get("h24") or [{}])[0].get("wind"), "gnow": (s.get("h24") or [{}])[0].get("gust"),
        # rain (liquid, in) over the next 24 hours: the pills' number when the map shows Rain
        "rain24": round(sum(h.get("p", 0) for h in (s.get("h24") or []) if h.get("ty")), 2),
    } for s in summaries])

    dashboard_css = (
        "* { box-sizing:border-box; }\n"
        "body { font-family:'Helvetica Neue',Arial,sans-serif; margin:0; padding:14px; background:var(--page); }\n"
        ".map-wrap { background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:8px; margin-bottom:12px; }\n"
        "#citymap { width:100%; height:600px; border-radius:8px; }\n"
        ".city-popup { background:var(--card); border-radius:6px; padding:6px 10px; font-size:13px; box-shadow:0 2px 8px rgba(0,0,0,0.15); white-space:nowrap; }\n"
        ".city-popup .pn { font-weight:700; font-size:14px; color:var(--ink); margin-bottom:2px; }\n"
        ".city-popup .pr { display:flex; gap:12px; align-items:center; }\n"
        ".city-popup .pt { font-size:18px; font-weight:700; }\n"
        ".city-popup .pw { color:#6F7FD1; }\n"
        ".city-popup .pp { color:#4FB1BE; }\n"
        ".city-popup .pi { font-size:16px; }\n"
        ".legend { font-size:11px; color:var(--faint); margin-top:8px; }\n"
        ".city-detail-body { margin-top:4px; }\n"
        ".dashboard-layout { display:flex; gap:14px; align-items:stretch; margin-bottom:28px; }\n"
        ".map-panel { flex:1.15; min-width:0; }\n"
        ".map-panel .map-wrap { margin-bottom:0; }\n"
        ".weather-marker.sel { box-shadow:0 0 0 2px var(--acc),0 2px 6px rgba(0,0,0,0.2); }\n"
        ".cc-panel { flex:1; min-width:0; position:relative; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:14px 16px 10px; display:flex; flex-direction:column; }\n"
        ".cc-head { display:flex; justify-content:space-between; align-items:flex-end; gap:12px; padding-bottom:10px; border-bottom:1px solid var(--soft); }\n"
        ".cc-kicker { font-size:10px; font-weight:700; letter-spacing:.08em; text-transform:uppercase; color:var(--faint); }\n"
        ".cy-bar { display:flex; align-items:center; flex-wrap:wrap; gap:6px 14px; margin:0 0 14px; }\n"
        ".cy-pick { position:relative; display:inline-flex; align-items:center; gap:10px; padding:8px 14px 8px 16px; background:var(--card); border:1px solid var(--line); border-radius:10px; box-shadow:0 1px 3px rgba(0,0,0,.05); font-size:20px; font-weight:800; letter-spacing:-.01em; color:var(--ink); cursor:pointer; }\n"
        ".cy-pick svg { color:var(--mut); }\n"
        ".cy-pick:hover { border-color:var(--acc); }\n"
        ".cy-pick:hover svg { color:var(--acc); }\n"
        ".cy-pick select { position:absolute; inset:0; width:100%; opacity:0; cursor:pointer; font-size:16px; }\n"
        ".cy-pick:has(select:focus-visible) { outline:2px solid var(--acc); outline-offset:2px; }\n"
        ".cq-bar { display:flex; align-items:center; gap:10px; margin:0 0 8px; font-size:12px; color:var(--mut2); }\n"
        ".cq-bar .cq-clear { width:auto; height:auto; padding:3px 9px; border:1px solid var(--line); border-radius:999px; background:var(--card); font:inherit; font-size:11.5px; font-weight:600; color:var(--mut); cursor:pointer; }\n"
        ".cq-bar .cq-clear:hover { border-color:var(--acc); color:var(--acc); }\n"
        ".cy-meta { font-size:12px; color:var(--mut2); font-variant-numeric:tabular-nums; }\n"
        ".cc-place { font-size:15px; font-weight:700; color:var(--ink); }\n"
        ".cc-pick { position:relative; display:inline-flex; align-items:center; gap:7px; font-size:19px; font-weight:700; letter-spacing:-.01em; color:var(--ink); cursor:pointer; border-radius:4px; }\n"
        ".cc-pick:hover #cc-name { color:var(--acc); }\n"
        ".cc-pick select { position:absolute; inset:0; width:100%; opacity:0; cursor:pointer; font-size:14px; }\n"
        ".cc-pick:has(select:focus-visible) { outline:2px solid var(--acc); outline-offset:2px; }\n"
        ".cc-now { font-size:11px; color:var(--faint); text-align:right; font-variant-numeric:tabular-nums; }\n"
        ".cc-charts { flex:1 1 0; min-height:0; overflow:hidden; display:flex; flex-direction:column; justify-content:space-between; gap:6px; padding-top:8px; }\n"
        ".cc-chart { position:relative; }\n"
        ".cc-ct { display:flex; align-items:baseline; gap:8px; font-size:12px; font-weight:700; color:var(--ink); }\n"
        ".cc-ct .cc-sum { margin-left:auto; white-space:nowrap; font-weight:500; color:var(--mut); font-variant-numeric:tabular-nums; }\n"
        ".cc-key { display:inline-flex; align-items:center; gap:4px; font-size:10.5px; font-weight:500; color:var(--mut2); }\n"
        ".cc-key i { display:inline-block; width:8px; height:8px; border-radius:2px; }\n"
        ".cc-chart svg { display:block; width:100%; overflow:visible; }\n"
        ".cc-chart svg text { font-family:inherit; font-size:10px; fill:var(--faint); font-variant-numeric:tabular-nums; }\n"
        ".cc-tip { position:absolute; pointer-events:none; background:var(--solid); color:var(--solid-ink); border-radius:6px; padding:7px 9px; font-size:11.5px; line-height:1.55; white-space:nowrap; box-shadow:0 4px 14px rgba(0,0,0,.18); z-index:5; font-variant-numeric:tabular-nums; }\n"
        ".cc-tip b { font-weight:700; }\n"
        ".cc-tip i { display:inline-block; width:7px; height:7px; border-radius:2px; margin-right:5px; }\n"
        "@media (max-width:1000px) { .dashboard-layout { flex-direction:column; } #citymap { height:440px; } .cc-charts { flex:none; overflow:visible; } }\n"
        ".weather-marker { display:flex; align-items:center; gap:4px; background:var(--glass); border-radius:999px; padding:2px 3px 2px 7px; font-size:11px; box-shadow:0 1px 4px rgba(0,0,0,0.22); cursor:pointer; white-space:nowrap; }\n"
        ".weather-marker.west { flex-direction:row-reverse; padding:2px 7px 2px 3px; }\n"
        ".weather-marker .wm-ic { font-size:12px; line-height:1; }\n"
        ".weather-marker .wm-name { font-weight:700; color:var(--ink); font-size:11.5px; }\n"
        ".weather-marker .wm-temp { font-weight:700; font-size:11.5px; color:#fff; border-radius:999px; padding:1px 6px; font-variant-numeric:tabular-nums; }\n"
        ".weather-marker.sel { z-index:3; box-shadow:0 0 0 2px var(--acc),0 2px 8px rgba(0,0,0,0.25); }\n"
        ".weather-marker:hover { z-index:4; }\n"
        ".city-mapbox { position:relative; }\n"
        ".ph-split { display:flex; justify-content:space-between; align-items:flex-end; gap:12px 24px; flex-wrap:wrap; }\n"
        ".city-sun { display:flex; flex-wrap:wrap; align-items:center; gap:6px 18px; font-size:12.5px; color:var(--mut); font-variant-numeric:tabular-nums; }\n"
        ".city-sun span { display:inline-flex; align-items:center; gap:5px; white-space:nowrap; }\n"
        ".city-sun b { color:var(--ink); }\n"
        ".city-sun em { font-style:normal; color:var(--faint); }\n"
        ".city-sun svg { width:17px; height:17px; }\n"
        ".city-sun .cs-city { font-weight:700; color:var(--ink); font-size:12px; letter-spacing:.02em; }\n"
        ".tide-box { background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:10px 14px 12px; margin:10px 0 6px; }\n"
        ".tide-h { font-size:13px; font-weight:700; color:var(--ink); margin-bottom:8px; }\n"
        ".tide-h span { font-weight:400; font-size:11.5px; color:var(--mut2); margin-left:6px; }\n"
        ".tide-h i.minus { font-style:normal; color:var(--rainink); font-weight:700; }\n"
        ".tide-days { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:8px; }\n"
        ".tide-day { display:flex; flex-direction:column; gap:2px; font-size:12px; color:var(--ink2); font-variant-numeric:tabular-nums; }\n"
        ".tide-day b { font-size:11px; letter-spacing:.05em; text-transform:uppercase; color:var(--ink); margin-bottom:2px; }\n"
        ".tide-day em { font-style:normal; color:var(--mut2); }\n"
        ".tide-day .th { color:#1F3A52; }\n"
        ".tide-day .tl { color:var(--mut); }\n"
        ".tide-day .minus, .tide-day .minus em { color:var(--rainink); font-weight:700; }\n"
        ".tide-svg { display:block; width:100%; height:auto; overflow:visible; }\n"
        ".tide-svg text { font-family:inherit; font-size:10.5px; font-variant-numeric:tabular-nums; }\n"
        ".tide-svg .td-day { font-size:10.5px; font-weight:700; letter-spacing:.05em; fill:var(--ink); }\n"
        ".tide-svg .td-ax { fill:var(--faint); }\n"
        ".tide-svg .td-hi { fill:#1F5F8B; font-weight:700; }\n"
        ".tide-svg .td-lo { fill:var(--mut); }\n"
        ".tide-svg .td-minus { fill:var(--rainink); font-weight:700; }\n"
        ".tide-svg .td-now { fill:#525D45; font-weight:700; font-size:10px; }\n"
        ".tide-svg circle { cursor:default; }\n"
        ".city-wash { position:absolute; top:10px; right:10px; z-index:2; display:flex; gap:2px; padding:3px; border-radius:9px; background:var(--glass); box-shadow:0 1px 3px rgba(20,24,35,.18); }\n"
        ".city-wash[hidden] { display:none; }\n"
        ".city-wash button { border:0; background:none; padding:4px 9px; border-radius:7px; font:inherit; font-size:11.5px; font-weight:600; color:var(--mut); cursor:pointer; }\n"
        ".city-wash button.on { background:var(--solid); color:var(--solid-ink); }\n"
        ".city-wash-leg { position:absolute; right:10px; bottom:10px; z-index:2; width:190px; padding:6px 9px; border-radius:9px; background:var(--glass); box-shadow:0 1px 3px rgba(20,24,35,.18); font-size:10.5px; color:var(--ink); }\n"
        ".city-wash-leg:empty { display:none; }\n"
        ".cr-bar { position:absolute; left:10px; right:10px; bottom:10px; z-index:3; display:flex; align-items:center; gap:10px; padding:7px 12px 7px 8px; border-radius:12px; background:var(--glass); box-shadow:0 1px 3px rgba(20,24,35,.18); }\n"
        ".cr-bar[hidden] { display:none; }\n"
        ".cr-play { flex:none; width:30px; height:30px; border-radius:50%; border:0; background:var(--solid); color:var(--solid-ink); font-size:11px; cursor:pointer; }\n"
        ".cr-track { position:relative; flex:1; min-width:0; height:30px; touch-action:none; cursor:pointer; outline:none; }\n"
        ".cr-track::before { content:''; position:absolute; left:0; right:0; top:13px; height:4px; border-radius:2px; background:var(--track); }\n"
        ".cr-fill { position:absolute; left:0; top:13px; height:4px; border-radius:2px; background:var(--acc); }\n"
        ".cr-now { position:absolute; top:7px; width:2px; height:16px; margin-left:-1px; border-radius:1px; background:var(--ink2); }\n"
        ".cr-thumb { position:absolute; top:7px; width:16px; height:16px; margin-left:-8px; border-radius:50%; background:var(--card); box-shadow:0 0 0 2.5px var(--acc), 0 1px 3px rgba(0,0,0,.3); }\n"
        ".cr-track:focus-visible .cr-thumb { box-shadow:0 0 0 2.5px var(--acc), 0 0 0 5px var(--accbg2); }\n"
        ".cr-time { flex:none; min-width:96px; font-size:12px; font-weight:700; color:var(--ink); text-align:right; line-height:1.2; font-variant-numeric:tabular-nums; }\n"
        ".cr-time small { display:block; font-size:10px; font-weight:600; color:var(--mut2); }\n"
        ".city-wash-leg i { display:block; height:7px; border-radius:4px; margin:4px 0 2px; box-shadow:inset 0 0 0 1px rgba(0,0,0,.08); }\n"
        ".city-wash-leg span { display:flex; justify-content:space-between; color:var(--mut2); }\n"
        ".city-wash-leg em { font-style:normal; }\n"
        ".city-search { position:absolute; top:10px; left:10px; z-index:3; width:240px; max-width:calc(100% - 20px); }\n"
        ".city-search > svg { position:absolute; left:10px; top:8px; width:15px; height:15px; color:var(--mut2); pointer-events:none; }\n"
        ".city-search input { width:100%; padding:6px 10px 6px 31px; border:0; border-radius:9px; background:var(--glass); box-shadow:0 1px 3px rgba(20,24,35,.18); font:inherit; font-size:12.5px; color:var(--ink); }\n"
        ".city-search input:focus { outline:2px solid var(--acc); outline-offset:0; }\n"
        ".city-q-list { margin-top:4px; background:var(--card); border-radius:9px; box-shadow:0 4px 14px rgba(20,24,35,.2); overflow:hidden; }\n"
        ".city-q-list button { display:flex; justify-content:space-between; align-items:baseline; gap:8px; width:100%; border:0; background:none; padding:7px 10px; font:inherit; font-size:12.5px; text-align:left; cursor:pointer; }\n"
        ".city-q-list button + button { border-top:1px solid var(--soft); }\n"
        ".city-q-list button:hover, .city-q-list button:focus-visible { background:var(--accbg4); outline:0; }\n"
        ".city-q-list b { color:var(--ink); }\n"
        ".city-q-list span { color:var(--mut2); font-size:11.5px; white-space:nowrap; }\n"
        ".cq-none { padding:8px 10px; font-size:12px; color:var(--mut2); }\n"
        ".weather-marker.searched { box-shadow:0 0 0 1.5px var(--ink),0 1px 4px rgba(0,0,0,0.22); }\n"
        ".weather-marker.searched.sel { box-shadow:0 0 0 2px var(--acc),0 2px 8px rgba(0,0,0,0.25); }\n"
        ".cq-status { padding:12px 14px; border-radius:10px; background:var(--card); box-shadow:0 1px 4px rgba(0,0,0,.08); font-size:13px; color:var(--mut); }\n"
        ".cq-status.err { color:var(--errink); background:var(--errbg); }\n"
        ".cq-clear { margin-left:auto; border:1px solid var(--line); background:var(--card); border-radius:7px; width:26px; height:26px; font-size:16px; line-height:1; color:var(--mut); cursor:pointer; }\n"
        ".cq-clear:hover { border-color:var(--acc); color:var(--acc); }\n"
        ".cq-foot { margin:8px 0 0; font-size:11px; color:var(--faint); }\n"
    ) + detail_css

    map_js = (
        "mapboxgl.accessToken = '__TOKEN__';\n"
        "var markers = window.cityMarkers = __MARKERS__, washKind = 'radar';\n"
        "var map = new mapboxgl.Map({\n"
        "  container: 'citymap', style: 'mapbox://styles/mapbox/outdoors-v12',\n"
        "  center: [-122.5, 45.5], zoom: 5, pitch: 0, bearing: 0, attributionControl: false\n"
        "});\n"
        "// the map is as tall as the table + charts beside it, which change with the city and day\n"
        "// (if the map was made before its box had a size, the fit lands mid-Pacific: re-fit once it has one)\n"
        "var cityFit=function(){map.fitBounds([[-124.5, 43.8], [-121.0, 48.1]], {padding: {top: 84, bottom: 40, left: 30, right: 30}, duration:0});};\n"
        "if(window.ResizeObserver)new ResizeObserver(function(){map.resize();var c=map.getCenter();\n"
        "  if(c.lat<41||c.lat>50||c.lng<-127||c.lng>-116)cityFit();}).observe(document.getElementById('citymap'));\n"
        "// room at the top for the search box and shading switch, and the bottom for the legend\n"
        "map.fitBounds([[-124.5, 43.8], [-121.0, 48.1]], {padding: {top: 84, bottom: 40, left: 30, right: 30}});\n"
        "map.on('load', function() {\n"
        "  map.addSource('mapbox-dem', {type:'raster-dem', url:'mapbox://mapbox.mapbox-terrain-dem-v1', tileSize:512});\n"
        "  map.setTerrain({source:'mapbox-dem', exaggeration:1.0});\n"
        "  var tc=function(h){if(h>=80)return'#ED1E29';if(h>=70)return'#FAA21B';if(h>=50)return'#6BBF68';if(h>=35)return'#4FB1BE';return'#368994';};\n"
        "  // a slim pill per city: icon, name and one number, which follows the map's shading switch\n"
        "  var MK=[],WEST={'Portland':1,'Forks':1,'Cannon Beach':1,'Pacific City':1,'Florence':1};   // pills west of the town: the coast's out over the ocean, Portland's clear of Sandy\n"
        "  // air quality now: today's 3-hourly frame nearest the hour (the same CAMS grid as the Map tab's layer)\n"
        "  var hrPT=+new Date().toLocaleString('en-US',{timeZone:'America/Los_Angeles',hour:'numeric',hour12:false})%24,AQF=Math.max(0,Math.min(7,Math.round((hrPT-2)/3)));\n"
        "  function aqCol(v){return v<=50?'#3E9A4A':v<=100?'#C99A06':v<=150?'#E8710A':v<=200?'#D93025':v<=300?'#8F3F97':'#7E0023';}\n"
        "  function pillVal(m,kind){\n"
        "    if(kind==='air'){var a=window.AQL&&window.AQL.at(m.lat,m.lon,0,AQF);return a==null?{t:'--',c:'#A3ABB8',tip:'no air-quality data'}:{t:'AQI '+a,c:aqCol(a),tip:'air quality '+a+' ('+window.AQL.cat(a)+') now'};}\n"
        "    if(kind==='rain'){var r=m.rain24||0;return{t:r<0.01?'dry':(r<0.1?r.toFixed(2):r.toFixed(1))+'\u2033',c:r<0.01?'#A3ABB8':r<0.25?'#4FB1BE':r<0.75?'#0E9AAE':'#3E3AA8',tip:(r<0.01?'no rain':r.toFixed(2)+'\u2033 of rain')+' in the next 24 h'};}\n"
        "    if(kind==='wind'){var g=m.gnow==null?m.gust:m.gnow;return{t:g+' mph',c:g<15?'#6F7FD1':g<30?'#D08A12':'#C8401A',tip:'gusts '+g+' mph now'};}\n"
        "    var f=m.feels==null?m.hi:m.feels;return{t:f+'\u00b0',c:tc(f),tip:'feels like '+f+'\u00b0 now'};}   // (radar: temperatures too)\n"
        "  function pills(kind){window.cityMarkerEls.forEach(function(el,i){var v=pillVal(markers[i],kind),b=el.querySelector('.wm-temp');\n"
        "    b.textContent=v.t;b.style.background=v.c;el.title=markers[i].name+': '+v.tip;});}\n"
        "  markers.forEach(function(m,i){\n"
        "    var el=document.createElement('div');el.className='weather-marker';\n"
        "    el.innerHTML='<span class=\"wm-ic\">'+m.icon+'</span><span class=\"wm-name\">'+m.name+'</span><span class=\"wm-temp\"></span>';\n"
        "    el.addEventListener('click',function(){selectCity(i);});\n"
        "    window.cityMarkerEls[i]=el;\n"
        "    MK[i]={el:el,west:!!WEST[m.name],mk:new mapboxgl.Marker({element:el,anchor:'center'}).setLngLat([m.lon,m.lat]).addTo(map)};\n"
        "  });\n"
        "  // each pill beside its town on its preferred side (east; the WEST ones west), flipped to the other\n"
        "  // side, below or above when that side would leave the map, cover another pill or the controls (the\n"
        "  // map is a narrow third of the page)\n"
        "  function place(){var C=map.getContainer(),W=C.clientWidth,H=C.clientHeight,taken=[[0,0,W,80],washKind==='radar'?[0,H-66,W,H]:[W-205,H-64,W,H]];\n"
        "    var hit=function(b){return taken.some(function(t){return b[0]<t[2]&&b[2]>t[0]&&b[1]<t[3]&&b[3]>t[1];});};\n"
        "    MK.forEach(function(o){var p=map.project(o.mk.getLngLat()),w=o.el.offsetWidth,h=o.el.offsetHeight,g=5,box=null,side=null;\n"
        "      var off={e:[g+w/2,0],w:[-(g+w/2),0],s:[0,g+h/2],n:[0,-(g+h/2)]},order=o.west?['w','s','n','e']:['e','s','n','w'];\n"
        "      for(var k=0;k<order.length&&!side;k++){var d=off[order[k]],x=p.x+d[0]-w/2,y=p.y+d[1]-h/2,b=[x,y,x+w,y+h];\n"
        "        if(b[0]>=2&&b[1]>=2&&b[2]<=W-2&&b[3]<=H-2&&!hit(b)){side=order[k];box=b;}}\n"
        "      if(!side){side=order[0];var d0=off[side];box=[p.x+d0[0]-w/2,p.y+d0[1]-h/2,p.x+d0[0]+w/2,p.y+d0[1]+h/2];}\n"
        "      o.mk.setOffset(off[side]);o.el.classList.toggle('west',side==='w');taken.push(box);});}\n"
        "  window.cityMap=map;window.cityPills=function(){pills(washKind);place();};\n"
        "  selectCity(undefined,true);pills(washKind);place();\n"
        "  map.on('moveend',place);map.on('resize',place);\n"
        "  // the regional wash under everything: temperature / wind now, or rain over the next 24 h\n"
        "  var sym;map.getStyle().layers.some(function(l){if(l.type==='symbol'){sym=l.id;return true;}});\n"
        "  var ctl=document.getElementById('city-wash'),leg=document.getElementById('city-wash-leg');\n"
        "  if(window.AQL)window.AQL.attach(map,sym);\n"
        "  function wash(kind){\n"
        "    if(window.AQL)window.AQL.show(map,0,kind==='air',AQF,true);\n"
        "    if(map.getLayer('wash'))map.setLayoutProperty('wash','visibility',kind==='air'||kind==='radar'?'none':'visible');\n"
        "    radar(kind==='radar');\n"
        "    if(kind==='radar'){ctl.querySelectorAll('button').forEach(function(b){b.classList.toggle('on',b.dataset.w===kind);});leg.innerHTML='';return;}\n"
        "    if(kind==='air'){ctl.querySelectorAll('button').forEach(function(b){b.classList.toggle('on',b.dataset.w===kind);});\n"
        "      leg.innerHTML='<b>Air quality now (AQI)</b><i style=\"background:linear-gradient(90deg,#00C800 0%,#00C800 14%,#F5E100 21%,#FF7E00 36%,#EB1414 50%,#8F3F97 71%,#7E0023 100%)\"></i><span><em>Good</em><em>Unhealthy</em><em>Hazardous</em></span>';return;}\n"
        "    if(!window.RegionWash)return;window.RegionWash(kind).then(function(w){if(kind!==washKind)return;if(!w){ctl.hidden=true;return;}\n"
        "    if(map.getSource('wash'))map.getSource('wash').updateImage({url:w.url,coordinates:w.coords});\n"
        "    else{map.addSource('wash',{type:'image',url:w.url,coordinates:w.coords});\n"
        "      map.addLayer({id:'wash',type:'raster',source:'wash',paint:{'raster-opacity':0.8,'raster-resampling':'linear','raster-fade-duration':0}},sym);}\n"
        "    leg.innerHTML='<b>'+w.title+'</b><i style=\"background:'+w.bar+'\"></i><span>'+w.ticks.map(function(t){return '<em>'+t+'</em>';}).join('')+'</span>';\n"
        "    ctl.querySelectorAll('button').forEach(function(b){b.classList.toggle('on',b.dataset.w===kind);});});}\n"
        "  ctl.addEventListener('click',function(e){var b=e.target.closest('button');if(b){washKind=b.dataset.w;wash(washKind);pills(washKind);place();}});\n"
        "  // radar (owner: the default here): smooth live radar + HRRR forecast, a scrubber with a haptic tick per frame on phones\n"
        "  var RD=null,RT=[],ri=-1,rTimer=null,rBuilt=0,cr=document.getElementById('city-radar'),track=cr.querySelector('.cr-track'),\n"
        "      thumb=cr.querySelector('.cr-thumb'),fill=cr.querySelector('.cr-fill'),nowM=cr.querySelector('.cr-now'),lab=cr.querySelector('.cr-time'),playB=cr.querySelector('.cr-play');\n"
        "  var HM=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',hour:'numeric',minute:'2-digit'});\n"
        "  function rLabel(f){if(f.kind==='obs')return(f.off?f.off+' min ago':'Now')+'<small>Live radar \u00b7 '+HM.format(f.t)+'</small>';\n"
        "    var m=Math.round((f.t-Date.now())/60000);return(m<60?'In '+m+' min':'In '+(Math.round(m/30)/2)+' h')+'<small>Forecast \u00b7 '+HM.format(f.t)+'</small>';}\n"
        "  function rSet(i,tick){if(!RT.length)return;i=Math.max(0,Math.min(RT.length-1,i));\n"
        "    if(i!==ri&&tick&&navigator.vibrate)navigator.vibrate(6);\n"
        "    ri=i;var p=RT.length>1?i/(RT.length-1)*100:0;thumb.style.left=p+'%';fill.style.width=p+'%';lab.innerHTML=rLabel(RT[i]);\n"
        "    RD.show(RT[i]);RD.preload(RT[i+1]);RD.preload(RT[i+2]);}\n"
        "  function rPlay(on){if(rTimer){clearInterval(rTimer);rTimer=null;}playB.textContent=on?'\u275A\u275A':'\u25B6';playB.setAttribute('aria-label',on?'Pause':'Play');\n"
        "    if(on)rTimer=setInterval(function(){if(ri>=RT.length-1&&Date.now()-rBuilt>5*60000){rBuild();return;}rSet(ri>=RT.length-1?0:ri+1);},400);}\n"
        "  function rBuild(){RD.timeline(6).then(function(t){RT=t;rBuilt=Date.now();var n=0;t.forEach(function(f,i){if(f.kind==='obs'&&f.off===0)n=i;});\n"
        "    nowM.style.left=(t.length>1?n/(t.length-1)*100:0)+'%';ri=-1;rSet(n);});}\n"
        "  function radar(on){if(!window.WxRadar){cr.hidden=true;return;}\n"
        "    if(!on){rPlay(false);cr.hidden=true;if(RD)RD.show(null);return;}\n"
        "    if(!RD)RD=window.WxRadar(map,sym);cr.hidden=false;if(!RT.length||Date.now()-rBuilt>5*60000)rBuild();else if(RT[ri])RD.show(RT[ri]);}\n"
        "  function rAt(ev){var b=track.getBoundingClientRect();return Math.round(Math.max(0,Math.min(1,(ev.clientX-b.left)/b.width))*(RT.length-1));}\n"
        "  var drag=false;track.addEventListener('pointerdown',function(ev){drag=true;track.setPointerCapture(ev.pointerId);rPlay(false);rSet(rAt(ev),ev.pointerType!=='mouse');});\n"
        "  track.addEventListener('pointermove',function(ev){if(drag)rSet(rAt(ev),ev.pointerType!=='mouse');});\n"
        "  track.addEventListener('pointerup',function(){drag=false;});track.addEventListener('pointercancel',function(){drag=false;});\n"
        "  track.addEventListener('keydown',function(ev){if(ev.key==='ArrowRight'){rPlay(false);rSet(ri+1);ev.preventDefault();}if(ev.key==='ArrowLeft'){rPlay(false);rSet(ri-1);ev.preventDefault();}});\n"
        "  playB.addEventListener('click',function(){rPlay(!rTimer);});\n"
        "  document.addEventListener('visibilitychange',function(){if(!document.hidden&&washKind==='radar'&&Date.now()-rBuilt>5*60000)rBuild();});\n"
        "  wash(washKind);\n"
        "});\n"
    ).replace("__TOKEN__", MAPBOX_TOKEN).replace("__MARKERS__", markers_json)

    # sunrise / sunset / daylight for each city (the page header follows the selected city), and the moon
    tzname = "America/Los_Angeles"
    today = datetime.now(ZoneInfo(tzname)).date()
    def hm(dt): return dt.strftime("%I:%M %p").lstrip("0").replace(" AM", " am").replace(" PM", " pm")
    sun = []
    for c in CITIES:
        r0, s0 = sun_times(c["lat"], c["lon"], today, tzname)
        r1, s1 = sun_times(c["lat"], c["lon"], today + timedelta(days=1), tzname)
        day0, day1 = (s0 - r0).total_seconds() / 60, (s1 - r1).total_seconds() / 60
        sun.append({"rise": hm(r0), "set": hm(s0), "len": f"{int(day0 // 60)}h {int(day0 % 60)}m",
                    "delta": round(day1 - day0)})
    mname, memoji, mfrac = moon_phase(datetime.now(ZoneInfo(tzname)))
    moon = {"name": mname, "emoji": memoji, "pct": round(mfrac * 100)}

    # tides for the coastal towns: NOAA's highs and lows, a day either side of the six forecast days
    # (for the curve's ends); drawn in the page by tideBox() in CITY_JS, like a searched town's
    tide_data = {}
    for ci, c in enumerate(CITIES):
        ev = tides.hilo(c["name"], today - timedelta(days=1), days=9)
        if ev and len(ev) >= 4:
            tide_data[ci] = {"st": tides.station_name(c["name"]),
                             "ev": [[e["t"].strftime("%Y-%m-%dT%H:%M"), round(e["ft"], 2), e["hi"]] for e in ev]}
    tide_stations = tides.stations()
    utc_off = int(datetime.now(ZoneInfo(tzname)).utcoffset().total_seconds())

    def tide_block(city):
        return ''   # (tides are drawn under the charts by CITY_JS)

    detail_sections = ""
    for ci, (city, body, sm) in enumerate(zip(CITIES, detail_bodies, summaries)):
        temps = f'<b>{sm["hi"]:.0f}°</b> / {sm["lo"]:.0f}°' if "hi" in sm else ''
        elev = f'{sm["elev_ft"]:,.0f}′ MSL · ' if "elev_ft" in sm else ''
        detail_sections += '<div class="city-detail" id="city_detail_' + str(ci) + '"' + (' hidden' if ci else '') + '>'
        detail_sections += '<div id="city_body_' + str(ci) + '" class="city-detail-body">' + body + tide_block(city) + '</div>'
        detail_sections += '</div>'

    full_html = '<html><head><link href="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.css" rel="stylesheet"><script src="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.js"></script><style>' + dashboard_css + '</style></head><body>'
    opts = ''.join(f'<option value="{ci}">{html.escape(c["name"])}</option>' for ci, c in enumerate(CITIES))
    # the selected city's forecast table first (owner), then the map (1/3) and the 24-hour charts (2/3)
    full_html += ('<div class="cy-bar"><label class="cy-pick"><span id="cc-name">' + html.escape(CITIES[0]["name"]) + '</span>'
                  '<svg width="12" height="8" aria-hidden="true"><path d="M1 1.5l5 5 5-5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
                  '<select id="cc-city" aria-label="City" onchange="selectCity(+this.value)">' + opts + '</select></label>'
                  '<span class="cy-meta" id="cy-meta"></span></div>')
    full_html += '<div class="lay-a"><div class="la-main">'
    full_html += ('<div class="detail-list"><div class="city-detail cq-detail" id="city_detail_' + str(len(CITIES)) + '" hidden></div>'
                  + detail_sections + '</div>')
    full_html += ('<div class="cc-panel" id="city-cc"><div class="cc-head"><div><div class="cc-kicker" id="cc-kicker">Next 24 hours</div>'
                  '<div class="cc-place" id="cc-place">' + html.escape(CITIES[0]["name"]) + '</div></div>'
                  '<div class="cc-now"></div></div>'
                  '<div class="cc-charts"></div><div class="cc-extra" id="cc-extra"></div><div class="cc-tip" hidden></div></div>')
    full_html += '</div>'
    full_html += ('<div class="la-map map-panel"><div class="map-wrap"><div class="city-mapbox"><div id="citymap"></div>'
                  '<div class="city-wash" id="city-wash" role="group" aria-label="Map shading"><button data-w="radar" class="on">Radar</button><button data-w="temp">Temperature</button>'
                  '<button data-w="rain">Rain</button><button data-w="wind">Wind</button><button data-w="air" title="Air quality (AQI)">Air</button></div>'
                  '<div class="city-wash-leg" id="city-wash-leg"></div>'
                  '<div class="cr-bar" id="city-radar" hidden><button class="cr-play" type="button" aria-label="Play">\u25B6</button>'
                  '<div class="cr-track" tabindex="0" role="slider" aria-label="Radar time"><div class="cr-fill"></div><div class="cr-now"></div><div class="cr-thumb"></div></div>'
                  '<div class="cr-time"></div></div>'
                  '<div class="city-search"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6" fill="none" stroke="currentColor" stroke-width="2"/><path d="M15 15l5 5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>'
                  '<input id="city-q" type="search" autocomplete="off" placeholder="Any town in OR or WA" aria-label="Search a town in Oregon or Washington">'
                  '<div class="city-q-list" id="city-q-list" hidden></div></div></div>')
    full_html += '<div class="legend">Click a city for its forecast \u00b7 pills show what it feels like now (wind chill / heat index) \u00b7 shading: the Map tab\u2019s forecast at ground level \u00b7 National Weather Service forecast</div>'
    full_html += '</div></div>'
    full_html += '</div>'
    full_html += ('<script>' + CITY_JS.replace("__HRS__", json.dumps([s.get("hrs") for s in summaries], separators=(",", ":")))
                  .replace("__SUN__", json.dumps(sun)).replace("__MOON__", json.dumps(moon))
                  .replace("__CITYNAMES__", json.dumps([c["name"] for c in CITIES]))
                  .replace("__CITYMETA__", json.dumps([(f'{sm["elev_ft"]:,.0f}\u2032 \u00b7 ' if "elev_ft" in sm else '') + f'{c["lat"]:.3f}, {c["lon"]:.3f}' for c, sm in zip(CITIES, summaries)]))
                  .replace("__LATLON__", json.dumps([[c["lat"], c["lon"]] for c in CITIES]))
                  .replace("__TIDES__", json.dumps(tide_data)).replace("__TIDEST__", json.dumps(tide_stations))
                  .replace("__OFF__", str(utc_off))
                  .replace("__COAST__", open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "coast_or_wa.json"), encoding="utf-8").read())
                  + '</script>')
    full_html += '<script>' + map_js + '</script>'
    full_html += '</body></html>'
    return full_html


# ---------------------------------------------------------------------------
# Page 2: Volcanos (formerly Mountain Trails) - PNW overview map + 24-hour charts, 7-day forecasts below
# ---------------------------------------------------------------------------
# North to south. Waypoints run summit -> mid -> base; the first is the default view and
# the map-marker summary.
MOUNTAINS = [
    {"name": "Mt. Baker", "uid": "mbk",
     "waypoints": [{"name": "Grant Peak (Summit)", "lat": 48.7768, "lon": -121.8145},
                   {"name": "Coleman Glacier Camp", "lat": 48.7985, "lon": -121.8395},
                   {"name": "Heliotrope Ridge Trailhead", "lat": 48.8036, "lon": -121.8930}]},
    {"name": "Glacier Peak", "uid": "gp",
     "waypoints": [{"name": "Glacier Peak Summit", "lat": 48.1125, "lon": -121.1139},
                   {"name": "White Pass", "lat": 48.0850, "lon": -121.2130},
                   {"name": "North Fork Sauk Trailhead", "lat": 48.0960, "lon": -121.3700}]},
    {"name": "Mt. Olympus", "uid": "mo",
     "waypoints": [{"name": "West Peak (Summit)", "lat": 47.8013, "lon": -123.7108},
                   {"name": "Glacier Meadows", "lat": 47.8295, "lon": -123.6969},
                   {"name": "Hoh Rain Forest", "lat": 47.8606, "lon": -123.9347}]},
    {"name": "Mt. Rainier", "uid": "mr2",
     "waypoints": [{"name": "Columbia Crest (Summit)", "lat": 46.8529, "lon": -121.7604},
                   {"name": "Camp Muir", "lat": 46.8354, "lon": -121.7320},
                   {"name": "Paradise", "lat": 46.7865, "lon": -121.7353}]},
    {"name": "Mt. Adams", "uid": "ma2",
     "waypoints": [{"name": "Mt. Adams Summit", "lat": 46.2024, "lon": -121.4909},
                   {"name": "Lunch Counter", "lat": 46.1760, "lon": -121.4880},
                   {"name": "Cold Springs Trailhead", "lat": 46.1331, "lon": -121.4972}]},
    {"name": "Mt. St. Helens", "uid": "msh2",
     "waypoints": [{"name": "Summit Crater Rim", "lat": 46.18984, "lon": -122.18664},
                   {"name": "Midpoint", "lat": 46.16942, "lon": -122.19061},
                   {"name": "Trailhead", "lat": 46.14622, "lon": -122.18701}]},
    {"name": "Saddle Mountain", "uid": "sd",
     "waypoints": [{"name": "Saddle Mountain Summit", "lat": 45.9637, "lon": -123.6874},
                   {"name": "Saddle Mountain Trailhead", "lat": 45.9687, "lon": -123.6573}]},
    {"name": "Table Mountain", "uid": "tm2",
     "waypoints": [{"name": "Table Mountain Summit", "lat": 45.6907, "lon": -121.9837}]},
    {"name": "Mt. Hood", "uid": "mh2",
     "waypoints": [{"name": "Mt. Hood Summit", "lat": 45.3735, "lon": -121.6959},
                   {"name": "Top of Cascade", "lat": 45.34971, "lon": -121.68164},
                   {"name": "Meadows Base", "lat": 45.33144, "lon": -121.66413}]},
    {"name": "Sacajawea Peak", "uid": "sp",
     "waypoints": [{"name": "Sacajawea Peak Summit", "lat": 45.2450, "lon": -117.2930},
                   {"name": "Thorp Creek Basin", "lat": 45.2670, "lon": -117.2990},
                   {"name": "Hurricane Creek Trailhead", "lat": 45.3303, "lon": -117.3062}]},
    {"name": "Eagle Cap", "uid": "ec",
     "waypoints": [{"name": "Eagle Cap Summit", "lat": 45.1636, "lon": -117.3000},
                   {"name": "Mirror Lake", "lat": 45.1753, "lon": -117.3090},
                   {"name": "Two Pan Trailhead", "lat": 45.2500, "lon": -117.3760}]},
    {"name": "Mt. Jefferson", "uid": "mj2",
     "waypoints": [{"name": "Mt. Jefferson Summit", "lat": 44.6743, "lon": -121.7996},
                   {"name": "Jefferson Park", "lat": 44.6946, "lon": -121.7936},
                   {"name": "Whitewater Trailhead", "lat": 44.7176, "lon": -121.8686}]},
    {"name": "South Sister", "uid": "ss2",
     "waypoints": [{"name": "South Sister Peak", "lat": 44.1034, "lon": -121.7692},
                   {"name": "Midpoint", "lat": 44.08947, "lon": -121.76574},
                   {"name": "Base", "lat": 44.04065, "lon": -121.76375}]},
    {"name": "Mt. Bachelor", "uid": "mb2",
     "waypoints": [{"name": "Mt. Bachelor Summit", "lat": 43.9792, "lon": -121.6886},
                   {"name": "Pine Marten Lodge", "lat": 43.9868, "lon": -121.6927},
                   {"name": "West Village Base", "lat": 43.9905, "lon": -121.6803}]},
    {"name": "Mt. Thielsen", "uid": "mt",
     "waypoints": [{"name": "Mt. Thielsen Summit", "lat": 43.1528, "lon": -122.0664},
                   {"name": "PCT Junction", "lat": 43.1500, "lon": -122.0880},
                   {"name": "Mt. Thielsen Trailhead", "lat": 43.1440, "lon": -122.1270}]},
    {"name": "Crater Lake", "uid": "cl2",
     "waypoints": [{"name": "Mount Scott", "lat": 42.9230, "lon": -122.0158},
                   {"name": "Rim Village", "lat": 42.9101, "lon": -122.1450},
                   {"name": "Mazama Village", "lat": 42.8659, "lon": -122.1686}]},
]
# neighbours ~10 km apart: nudge their Trails-map pins apart (px)
PIN_OFFSET = {"ss2": [-12, 0], "mb2": [12, 4], "sp": [-10, 0], "ec": [10, 4]}
TIERS = {1: ["Summit"], 2: ["Summit", "Base"], 3: ["Summit", "Mid", "Base"]}

# Emoji-style silhouettes, one per mountain, drawn to its real profile: Rainier's broad
# glaciated dome, St. Helens' blown-out crater, Hood's sharp horn, Jefferson's spire,
# Adams' flat-topped bulk, South Sister's rust-red cone, Bachelor's smooth ski cone,
# Crater Lake's caldera with Wizard Island, Table Mountain's forested mesa.
# (rock colour, body path, snow path, extra svg) in a 32x20 box, base on y=20.
MTN_SHAPES = {
    "mr2": ("#8391A6", "M1 20L6.5 12.5Q8.5 9.8 10.5 9.4L12.5 7.2Q16 3.8 20 4.6Q23.5 5.6 25.5 9.5L31 20Z",
            "M3.5 16.5L6.5 12.5Q8.5 9.8 10.5 9.4L12.5 7.2Q16 3.8 20 4.6Q23.5 5.6 25.5 9.5L28.5 16L25.5 14.5L22.5 17L19.5 13.8L16.5 17L13.5 14L10.5 16.8L7.5 14.5Z", ""),
    "ma2": ("#8391A6", "M1 20L7 12.5L10.5 8.6L18.5 7.8L20.5 8.8L23.5 11.2L31 20Z",
            "M6 13.8L7 12.5L10.5 8.6L18.5 7.8L20.5 8.8L23.5 11.2L25 13.5L22 12.6L19.5 14.2L17 11.4L14.5 13.8L12 11.6L9 13.4Z", ""),
    "msh2": ("#978E86", "M1 20L10 9.5L13 9L15 11.5L18 11.5L20 8.8L23 9.5L31 20Z",
             "M7.5 12.5L10 9.5L13 9L14 10.3L11.5 11.5L9.5 13.5ZM19.3 9.4L20 8.8L23 9.5L25.8 13L23 12Z",
             '<path d="M15 11.5Q16.5 10.2 18 11.5Z" fill="#5E5B57"/>'),
    "tm2": ("#5F8F55", "M1 20L6.5 12.5L8.5 8L22.5 7.5L24.5 11L31 20Z", "",
            '<path d="M8.5 8L22.5 7.5L23.3 9L9 9.6Z" fill="#8E9A86"/>'),
    "mh2": ("#8391A6", "M2 20L12.5 7.5L15.5 2.5L17.2 4.5L19.2 7.5L30 20Z",
            "M9.5 11L12.5 7.5L15.5 2.5L17.2 4.5L19.2 7.5L22.5 11.5L20 10.5L17.8 13L15.6 9.8L13.2 12.8Z", ""),
    "mj2": ("#8391A6", "M3 20L11 11.5L13.5 7L15 2.5L16.3 5.3L17.5 4.2L19.2 8.5L22 11.5L29 20Z",
            "M8.5 14.5L11 11.5L13.5 7L14.3 8.8L13.2 12.5L16 10L17.3 12.8L19.2 8.5L22 11.5L24.5 14.5L21.5 13.5L19 15.5L16.5 13L14 15.5L11.5 13.2Z", ""),
    "ss2": ("#9A6B58", "M2 20L12 8.5Q16 5 20 8.5L30 20Z",
            "M9 12L12 8.5Q16 5 20 8.5L23 12L20.5 11L18 13L16 10.8L14 13L11.5 11Z",
            '<path d="M13.6 7.2Q16 5.4 18.4 7.2Q16 6.6 13.6 7.2Z" fill="#B0553E"/>'),
    "mb2": ("#8391A6", "M2 20L14 7.5Q16 6 18 7.5L30 20Z",
            "M5 17L14 7.5Q16 6 18 7.5L27 17L23.5 15.5L20.5 17.5L16.5 15L12.5 17.5L9 15.5Z",
            '<path d="M16 7L13.5 16.5M16 7L19 16.5" stroke="#B9C2CE" stroke-width=".7" fill="none"/>'),
    "cl2": ("#8391A6", "M1 20L6 11.5L10 9.8L12 12.5L20 12.5L22 9.8L26 11L31 20Z",
            "M4.5 14L6 11.5L10 9.8L11.2 11.3L8.5 12.5L6.5 14.8ZM21 11L22 9.8L26 11L27.8 14L25 12.8L22.8 13Z",
            '<path d="M11 12.5L21 12.5Q22.2 14.2 20.2 15.4L11.8 15.4Q9.8 14.2 11 12.5Z" fill="#2E6DB4"/>'
            '<path d="M12.6 14.6L13.9 13.1L15.2 14.6Z" fill="#5E6776"/>'),
    "mbk": ("#8391A6", "M1 20L10 9.5Q16 4.5 22 9.5L31 20Z",
            "M4.5 16L10 9.5Q16 4.5 22 9.5L27.5 16L24.5 14.6L21.5 16.8L18.5 13.6L15.5 16.8L12.5 13.8L9 16.2Z", ""),
    "gp": ("#8391A6", "M2 20L8 12L11 10L13 6.5L15.5 3.5L17.5 5.5L19 5L21 8.5L24 11L30 20Z",
           "M5.5 15.8L8 12L11 10L13 6.5L15.5 3.5L17.5 5.5L19 5L21 8.5L24 11L26.8 15.4L24 14L21.5 16.2L19 13L16.5 16.4L14 13.4L11 16L8.5 14.4Z", ""),
    "mo": ("#8391A6", "M1 20L5 13L8 10L10 12L13 6L15 8L17 4.5L19.5 8.5L21.5 7L24 11L27 13.5L31 20Z",
           "M3.5 16L5 13L8 10L10 12L13 6L15 8L17 4.5L19.5 8.5L21.5 7L24 11L27 13.5L28.5 16L25.5 14.8L22.5 17L19.5 14L16.5 17L13.5 14.2L10.5 16.6L7 14.8Z", ""),
    "sd": ("#5F8F55", "M1 20L6 12.5Q9 8.5 12 10.5Q14.5 12.5 17 11Q19.5 6 22.5 7Q25.5 8.2 27 13L31 20Z", "",
           '<path d="M19.3 8.2Q21.5 6.4 24 7.8L23.2 9.4Q21.4 8.5 19.3 8.2Z" fill="#8E8A80"/>'),
    "sp": ("#A8A39A", "M2 20L9 12L13 8L16 4L18.5 7L21 6.5L24 10.5L30 20Z",
           "M14.2 6.6L16 4L17.2 5.6L15.6 7.8ZM20.2 7.2L21 6.5L22.6 8.6L21.4 9.2Z", ""),
    "ec": ("#A8A39A", "M2 20L10 10.5L14 6.5Q16 5 18 6.5L22 10.5L30 20Z",
           "M12.6 8L14 6.5Q16 5 18 6.5L19.6 8.2L18 8.9L16.2 7.9L14.4 9Z",
           '<ellipse cx="11.5" cy="17.4" rx="3.6" ry="1" fill="#3C7FC0"/>'),
    "mt": ("#8E8A80", "M4 20L12 12L14.5 7L16 1.5L17.5 7L20 12L28 20Z",
           "M9 15L12 12L13.6 9L14.6 11.5L16 10L17.4 11.6L18.4 9L20 12L23 15L20.5 14.2L18 15.8L16 13.8L14 15.8L11.5 14.2Z", ""),
}


# The 3D look: light from the upper left, so everything right of a line down from the peak
# (x = MTN_APEX) sits in shade; a band of forest round the base where the real mountain has
# one, and a soft ground shadow. Each icon gets its own clipPath id (duplicate ids on a page
# can clip the wrong shape).
MTN_APEX = {"mbk": 16, "gp": 15.5, "mo": 17, "sd": 22, "sp": 16, "ec": 16, "mt": 16, "mr2": 17, "ma2": 16, "msh2": 17, "tm2": 21, "mh2": 15.5, "mj2": 15, "ss2": 16, "mb2": 16, "cl2": 21}
MTN_FOREST = {"mbk", "gp", "mo", "sd", "sp", "ec", "mt", "mr2", "ma2", "mh2", "mj2", "ss2", "mb2", "cl2"}
_icon_ids = itertools.count()


MTN_ABOVE = {"mbk": '<path d="M20.5 6.4q.6-1.8 2.3-1.3q1.3-1.6 3-.3q1.8.1 1.3 1.6q-.3 .9-1.8 .8h-3.8q-1.4-.1-1-.8z" fill="#fff" stroke="#2E3440" stroke-width=".45"/>'}
PIN_SCALE = {"sd": 0.8}
DEFAULT_MTN = next(i for i, m in enumerate(MOUNTAINS) if m["uid"] == "mh2")   # the Trails tab opens on Mt. Hood   # Saddle Mountain is a baby


def mtn_icon(uid, w=28, cls="mtn-ic"):
    rock, body, snow, extra = MTN_SHAPES[uid]
    ax, k = MTN_APEX[uid], next(_icon_ids)
    forest = ('<path d="M0 17.6Q5 16.4 10 17.4T20 17.2T32 17V21H0Z" fill="#4F8A4B"/>'
              '<path d="M0 18.8Q6 17.9 12 18.7T24 18.5T32 18.6V21H0Z" fill="#3F7440"/>') if uid in MTN_FOREST else ""
    snow_p = f'<path d="{snow}" fill="#fff"/>' if snow else ""
    return (f'<svg class="{cls}" viewBox="0 0 32 22" width="{w}" height="{w * 22 / 32:.0f}" aria-hidden="true">'
            f'<defs><clipPath id="mc{k}"><path d="{body}"/></clipPath></defs>'
            '<ellipse cx="16" cy="20.8" rx="15" ry="1.2" fill="#1E2633" opacity=".18"/>'
            f'<path d="{body}" fill="{rock}"/>'
            f'<g clip-path="url(#mc{k})">{forest}{snow_p}{extra}'
            f'<path d="M{ax} 0L{ax + 2.5} 21H32V0Z" fill="#1E2633" opacity=".24"/>'
            f'<path d="M{ax - 14} 0L{ax - 12} 21H{ax - 7}L{ax - 9} 0Z" fill="#fff" opacity=".10"/></g>'
            f'<path d="{body}" fill="none" stroke="#2E3440" stroke-width=".9" stroke-linejoin="round"/>{MTN_ABOVE.get(uid, "")}</svg>')


TRAILS_JS = r"""
var MT=__MT__, UIDS=MT.map(function(m){return m.uid;}), sel=-1, tier=0, daySel=null;
MT.forEach(function(m){m.points.forEach(function(p){p.hours=WxCharts.hours(p.hrs);delete p.hrs;});});
var charts=WxCharts(document.getElementById('mtn-cc'),{grid:['temp','cloud','wind','pop','sl','precip']}), tiers=document.getElementById('mtn-tiers');
// the charts: the next 24 hours, or the day clicked in the table (again: back to the next 24), at the chosen elevation
function drawCharts(){var p=MT[sel].points[tier];charts.set(WxCharts.day(p.hours,daySel),{elev:p.elev_ft});
  WxCharts.kick(document.getElementById('mtn-kicker'),p.hours,daySel,UIDS[sel]);
  var d=document.getElementById('mtn_'+sel);
  if(d)d.querySelectorAll('td.dsum').forEach(function(c){c.classList.toggle('dsel',WxCharts.has(daySel,(c.className.match(/\bd(\d+)\b/)||[])[1]));});}
WxDayH.push(function(uid,di,mode){if(uid!==UIDS[sel])return false;daySel=WxCharts.pick(daySel,di,mode,'mtn');drawCharts();
  WxState.set('mday',daySel==null?null:{d:daySel,on:WxState.today});return true;});

// ---- current weather drawn onto the selected mountain's pin, in the icon's own 32x22 units:
// sun/moon behind the peak; clouds, falling rain/snow and wind streaks in front ----
var CLOUD='M-4.5 2H4.5A2 2 0 0 0 4 -1.8A2.6 2.6 0 0 0 -0.5 -2.6A2.3 2.3 0 0 0 -4.3 -0.6A1.5 1.5 0 0 0 -4.5 2Z';
function cloud(x,y,sc,grey){return'<path d="'+CLOUD+'" transform="translate('+x+' '+y+') scale('+sc+')" fill="'+(grey?'#C9D0DA':'#F4F6F9')+'" stroke="#2E3440" stroke-width="'+(0.5/sc).toFixed(2)+'" stroke-linejoin="round"/>';}
function sun(x,y){var r='';for(var k=0;k<8;k++){var a=k*Math.PI/4;r+='<line x1="'+(x+Math.cos(a)*3.4).toFixed(2)+'" y1="'+(y+Math.sin(a)*3.4).toFixed(2)+'" x2="'+(x+Math.cos(a)*4.6).toFixed(2)+'" y2="'+(y+Math.sin(a)*4.6).toFixed(2)+'"/>';}
  return'<g class="wx-spin" style="transform-origin:'+x+'px '+y+'px"><g stroke="#F2A516" stroke-width=".8" stroke-linecap="round">'+r+'</g></g><circle cx="'+x+'" cy="'+y+'" r="2.7" fill="#FFC83D" stroke="#E0931A" stroke-width=".5"/>';}
function moon(x,y){return'<path d="M'+x+' '+(y-3)+'A3 3 0 1 0 '+(x+2.6)+' '+(y+1.6)+'A2.3 2.3 0 1 1 '+x+' '+(y-3)+'Z" fill="#F3E3A1" stroke="#B89A3E" stroke-width=".45"/>';}
function stars(){return[[5,1.5],[9.5,-0.5],[20.5,0.2],[2.5,5.5]].map(function(p,i){return'<path class="wx-twinkle" style="animation-delay:'+(i*0.7)+'s" d="M'+p[0]+' '+(p[1]-1)+'L'+(p[0]+0.3)+' '+(p[1]-0.3)+'L'+(p[0]+1)+' '+p[1]+'L'+(p[0]+0.3)+' '+(p[1]+0.3)+'L'+p[0]+' '+(p[1]+1)+'L'+(p[0]-0.3)+' '+(p[1]+0.3)+'L'+(p[0]-1)+' '+p[1]+'L'+(p[0]-0.3)+' '+(p[1]-0.3)+'Z" fill="#F7E7A6" stroke="#B89A3E" stroke-width=".3"/>';}).join('');}
function fall(kind){   // rain streaks / snowflakes dropping from the storm cloud over the peak, three staggered rows
  var o='',pts=[[10,4.2],[13,4.8],[16,4.4],[19,4.9],[22,4.3],[11.5,8],[14.5,8.6],[17.5,8.2],[20.5,8.7],[10,11.8],[13,12.4],[16,12],[19,12.5],[22,11.9]];
  pts.forEach(function(q,i){var k=kind==='mix'?(i%2?'snow':'rain'):kind,x=q[0],y=q[1],st='style="animation-delay:'+((i*0.37)%1.3).toFixed(2)+'s"';
    o+=k==='snow'?'<circle class="wx-fall" '+st+' cx="'+x+'" cy="'+y+'" r=".85" fill="#fff" stroke="#7A5A99" stroke-width=".45"/>'
      :'<line class="wx-fall" '+st+' x1="'+x+'" y1="'+y+'" x2="'+(x-0.8)+'" y2="'+(y+2.4)+'" stroke="#0E9AAE" stroke-width=".75" stroke-linecap="round"/>';});
  return o;}
function wind(){return'<g fill="none" stroke="#6F7FD1" stroke-width=".7" stroke-linecap="round">'
  +'<path class="wx-blow" d="M-3 7.5H6Q8.2 7.5 8.2 5.8Q8.2 4.6 7 4.6"/>'
  +'<path class="wx-blow" style="animation-delay:.4s" d="M-5 10.5H9"/>'
  +'<path class="wx-blow" style="animation-delay:.8s" d="M-2 13.5H5Q7 13.5 7 15Q7 16 6 16"/></g>';}
function isNight(t){var m=/(\d+)(AM|PM)/.exec(t);if(!m)return false;var h=+m[1]%12+(m[2]==='PM'?12:0);return h<7||h>=19;}
function wxArt(h){
  var night=isNight(h.t),wet=h.ty&&h.p>=0.005,sky=h.sky,back='',front='',name;
  if(wet){front=cloud(16,1.2,1.35,true)+cloud(22.5,2.6,0.9,true)+fall(h.ty);name={rain:'Rain',snow:'Snow',mix:'Rain & snow'}[h.ty];}
  else if(sky<30){back=night?moon(26,3.2)+stars():sun(26,3.4);name=night?'Clear':'Sunny';}
  else if(sky<75){back=night?moon(25,3):sun(25,3.2);front=cloud(27.5,5.6,0.85,false);name='Partly cloudy';}
  else{front=cloud(12.5,6,1,false)+cloud(19.5,5.2,1.15,false);name='Cloudy';}
  if(h.gust>=30){front+=wind();name=(name==='Sunny'||name==='Clear'?'Windy':name+', windy');}
  return{back:back,front:front,label:name+' \u00b7 '+h.temp+'\u00b0'};
}
window.wxArt=wxArt;   // also used by the Mt Hood page's video poster
function pinWx(){   // only the selected pin carries weather; the rest stay plain mountains
  document.querySelectorAll('.mtn-pin').forEach(function(el,j){
    el.querySelectorAll('.mtn-wx').forEach(function(x){x.remove();});
    var nm=el.querySelector('.mtn-pin-name');if(nm)nm.innerHTML=MT[j].name;
    if(j!==sel)return;
    var p=MT[j].points[tier]||MT[j].points[0],h=p&&p.hours[0];if(!h)return;
    var w=wxArt(h),ic=el.querySelector('.mtn-ic'),svg=function(c,cls){return'<svg class="mtn-wx '+cls+'" viewBox="0 0 32 22" aria-hidden="true">'+c+'</svg>';};
    if(w.back)ic.insertAdjacentHTML('beforebegin',svg(w.back,'mtn-wx-back'));
    if(w.front)ic.insertAdjacentHTML('afterend',svg(w.front,'mtn-wx-front'));
    if(nm)nm.innerHTML=MT[j].name+'<small>'+w.label+'</small>';
  });
  if(window.pinFlip)window.pinFlip();   // the label's width changed: re-check which side it fits on
}

// ---- cameras (the shared WxCams view): the selected mountain's list ----
var view='fc',cam=0,camsEl=document.getElementById('mtn-cams'),camsView=WxCams(camsEl);
function camList(){return (MT[sel]&&MT[sel].cams)||[];}
function setView(v){
  var n=camList().length;if(v==='cams'&&!n)v='fc';view=v;
  document.querySelectorAll('#mtn-view [data-view]').forEach(function(b){b.classList.toggle('active',b.dataset.view===v);});
  document.getElementById('mtn-view').hidden=!n;
  document.getElementById('mtn-camn').textContent=n?' '+n:'';
  var fc=v==='fc';camsEl.hidden=fc;document.querySelector('#mtn-cc .cc-charts').hidden=!fc;
  tiers.hidden=!fc||MT[sel].points.length<2;
  if(!fc)camsView.show(camList(),Math.min(cam,n-1),function(j){cam=j;});
}
document.getElementById('mtn-view').addEventListener('click',function(ev){var b=ev.target.closest('[data-view]');if(b)setView(b.dataset.view);});

function drawTiers(){
  var m=MT[sel];
  tiers.innerHTML=m.points.map(function(p,j){return'<button class="'+(j===tier?'active':'')+'" data-t="'+j+'" title="'+p.name+'">'
    +m.tiers[j]+'<small>'+p.elev_ft.toLocaleString('en-US')+'\u2032</small></button>';}).join('');
  tiers.hidden=m.points.length<2||view==='cams';
  var pt=m.points[tier];   // the elevation's name, and the snow on the ground there (SNOTEL + forecast estimate)
  document.getElementById('mtn-wp').textContent=pt.name+(pt.depth!=null?' \u00b7 ~'+pt.depth+'\u2033 seasonal snow':'');
}
function show(){
  var m=MT[sel];drawTiers();drawCharts();pinWx();WxState.set('tier',tier);
  var w=window['showWp_'+m.uid];if(w&&tier<m.points.length)w(tier);
}
// the chosen mountain: its charts (summit by default), its marker, and its 7-day forecast first
window.selectMountain=function(i,init){
  if(i===undefined)i=sel;
  if(i!==sel){tier=0;cam=0;}sel=i;WxState.set('mtn',i);
  var s=document.getElementById('mtn-pick');if(s){s.value=i;document.getElementById('mtn-name').innerHTML=MT[i].icon+MT[i].name;}
  document.querySelectorAll('.mtn-marker').forEach(function(el,j){el.classList.toggle('active',j===i);});
  if(window.pinFlip)window.pinFlip();
  MT.forEach(function(_,j){var d=document.getElementById('mtn_'+j);if(d)d.hidden=j!==i;});   // only this one's forecast table
  show();
  setView(view);   // stays on Cameras if this mountain has any, else back to the forecast
  if(window.ovApply)window.ovApply();
};
tiers.addEventListener('click',function(ev){var b=ev.target.closest('[data-t]');if(!b)return;tier=+b.dataset.t;show();});
// a waypoint chip in the selected mountain's forecast table moves the charts (and pin weather) with it
window.onWp=function(uid,j){if(uid===UIDS[sel]&&j!==tier){tier=j;drawTiers();drawCharts();pinWx();}};
window.trailsShown=function(){window.runLazy('trails-overview');show();};
(function(){var m=WxState.get('mtn'),t=WxState.get('tier'),dy=WxState.get('mday');   // opens on Mt. Hood, or where you were
  selectMountain(typeof m==='number'&&MT[m]?m:__DEF__);
  if(typeof t==='number'&&t>0&&t<MT[sel].points.length){tier=t;show();}
  if(dy&&dy.on===WxState.today){daySel=dy.d;drawCharts();}})();
"""


def build_trails_page(aq):
    bodies = []; summaries = []; detail_css = ""
    def fetch(m):
        pts = [nws.point(w["lat"], w["lon"]) for w in m["waypoints"]]   # the base forecast, per waypoint's grid box
        blend = blended_qpf(m["waypoints"], 7)                         # fallback where the NWS has no hours
        qpf = [merge_qpf(p, b) for p, b in zip(pts, blend)]
        profile = elevation_profile(m["waypoints"], qpf, nws_pts=pts)
        # snow on the ground: SNOTEL depths within 35 km of the summit, carried forward by the forecast
        pk = m["waypoints"][0]
        obs = snowpack.observed_depths(pk["lat"], pk["lon"])
        return render_hike_forecast(m["waypoints"], m["name"], m["uid"], profile=profile, qpf=qpf, nws_pts=pts, snow_obs=obs)

    print(f"Generating {len(MOUNTAINS)} mountain forecasts ({FETCH_WORKERS} at a time)...")
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
        rendered = list(ex.map(fetch, MOUNTAINS))
    for mi, (m, (full_html, sm)) in enumerate(zip(MOUNTAINS, rendered)):
        print(f"  {m['name']}")
        if mi == 0:
            css_m = re.search(r'<style>(.*?)</style>', full_html, re.DOTALL)
            detail_css = css_m.group(1) if css_m else ""
        body_m = re.search(r'<body>(.*?)</body>', full_html, re.DOTALL)
        bodies.append(body_m.group(1) if body_m else full_html)
        pk = m["waypoints"][0]
        summaries.append({**sm, "name": m["name"], "lat": pk["lat"], "lon": pk["lon"]})

    markers_json = json.dumps([{
        "name": s["name"], "lat": s["lat"], "lon": s["lon"], "icon": mtn_icon(m["uid"], 38),
        "off": PIN_OFFSET.get(m["uid"], [0, 0]), "scale": PIN_SCALE.get(m["uid"], 1),
    } for m, s in zip(MOUNTAINS, summaries)])
    print("Checking mountain webcams...")
    cams = webcams.build()
    mt_json = json.dumps([{
        "uid": m["uid"], "name": m["name"], "icon": mtn_icon(m["uid"], 30), "tiers": TIERS[len(m["waypoints"])],
        "points": s.get("points", []), "cams": cams.get(m["uid"], []),
    } for m, s in zip(MOUNTAINS, summaries)], separators=(",", ":"))

    details = ""
    for mi, (m, body, s) in enumerate(zip(MOUNTAINS, bodies, summaries)):
        pk = m["waypoints"][0]
        temps = f'<b>{s["hi"]:.0f}\u00b0</b> / {s["lo"]:.0f}\u00b0 at the summit today' if "hi" in s else ''
        elev = f'Summit {s["elev_ft"]:,.0f}\u2032 MSL \u00b7 ' if "elev_ft" in s else ''
        details += (
            f'<section class="city-detail mtn-detail" id="mtn_{mi}"{"" if mi == DEFAULT_MTN else " hidden"}>'
            '<div class="city-detail-header" onclick="var b=this.nextElementSibling;'
            'b.style.display=b.style.display===\'none\'?\'block\':\'none\';this.classList.toggle(\'collapsed\')">'
            f'<span class="ch-icon">{mtn_icon(m["uid"], 30)}</span>'
            f'<span class="ch-name">{html.escape(m["name"])}</span>'
            f'<span class="ch-temps">{s.get("icon", "")} {temps}</span>'
            f'<span class="ch-meta">{elev}{pk["lat"]:.4f}, {pk["lon"]:.4f}</span>'
            '<svg class="ch-chev" aria-hidden="true"><use href="#ri-chev"/></svg></div>'
            '<div class="city-detail-body">' + body + '</div></section>')

    page_css = (
        ".trails .hike-layout { display:block; }\n"
        "#trailmap { width:100%; height:600px; border-radius:8px; }\n"
        ".trail-map-wrap { position:relative; }\n"
        ".mtn-ic { display:block; flex:none; overflow:visible; }\n"
        # map pins: just the mountain; hover lifts it and shows its name, the selected one doubles in size
        ".mtn-pin { width:calc(38px * var(--s,1)); height:calc(26px * var(--s,1)); padding:0; border:none; background:none; cursor:pointer; }\n"
        ".mtn-pin .mtn-ic { width:100%; height:100%; transform-origin:50% 100%; transition:transform .2s ease; filter:drop-shadow(0 1px 1.5px rgba(0,0,0,.35)); }\n"
        ".mtn-pin:hover .mtn-ic, .mtn-pin:focus-visible .mtn-ic { transform:scale(1.15); }\n"
        ".mtn-pin.active { z-index:3; }\n"
        ".mtn-pin.active .mtn-ic { transform:scale(2); }\n"
        ".mtn-pin .mtn-wx { position:absolute; left:0; top:0; width:100%; height:100%; overflow:visible; transform:scale(2); transform-origin:50% 100%; pointer-events:none; }\n"
        ".mtn-pin .mtn-ic { position:relative; }\n"
        ".mtn-pin-name small { display:block; font-size:11px; font-weight:600; color:var(--mut); }\n"
        "@keyframes wxfall { from { transform:translateY(-1px); opacity:0; } 15% { opacity:1; } 75% { opacity:1; } to { transform:translateY(3.5px); opacity:0; } }\n"
        "@keyframes wxblow { from { stroke-dashoffset:14; opacity:0; } 30% { opacity:1; } to { stroke-dashoffset:-14; opacity:0; } }\n"
        "@keyframes wxspin { to { transform:rotate(45deg); } }\n"
        "@keyframes wxtwinkle { 50% { opacity:.25; } }\n"
        ".mtn-wx .wx-fall { animation:wxfall 1.3s linear infinite; }\n"
        ".mtn-wx .wx-blow { stroke-dasharray:14 14; animation:wxblow 2.2s ease-in-out infinite; }\n"
        ".mtn-wx .wx-spin { animation:wxspin 6s linear infinite; }\n"
        ".mtn-wx .wx-twinkle { animation:wxtwinkle 2.4s ease-in-out infinite; }\n"
        "@media (prefers-reduced-motion:reduce) { .mtn-wx * { animation:none !important; } }\n"
        ".mtn-pin:focus-visible { outline:none; }\n"
        # name sits just off the icon's right side, level with its middle (a 2x icon grows up from its base)
        ".mtn-pin-name { position:absolute; left:calc(100% + 1px); top:60%; transform:translateY(-50%); padding:2px 8px; border-radius:999px; background:var(--card); color:var(--ink);"
        " font-size:12px; font-weight:700; white-space:nowrap; box-shadow:0 1px 4px rgba(0,0,0,.25); opacity:0; pointer-events:none; transition:opacity .15s, left .2s ease, right .2s ease, top .2s ease; }\n"
        ".mtn-pin:hover .mtn-pin-name, .mtn-pin:focus-visible .mtn-pin-name { opacity:1; left:calc(107.5% + 1px); }\n"
        ".mtn-pin.active .mtn-pin-name { opacity:1; left:calc(150% - 1px); top:15%; font-size:13px; }\n"
        # near the map's right edge the name goes on the left instead
        ".mtn-pin.flip .mtn-pin-name { left:auto; right:calc(100% + 1px); }\n"
        ".mtn-pin.flip:hover .mtn-pin-name, .mtn-pin.flip:focus-visible .mtn-pin-name { left:auto; right:calc(107.5% + 1px); }\n"
        ".mtn-pin.flip.active .mtn-pin-name { left:auto; right:calc(150% - 1px); }\n"
        "@media (prefers-reduced-motion:reduce) { .mtn-pin .mtn-ic, .mtn-pin-name { transition:none; } }\n"
        ".mtn-detail .wp-chips { margin:0 0 4px; }\n"
        # waypoint name is already on the active button; keep just its elevation + coordinates
        ".mtn-detail .wp-header .wp-dot, .mtn-detail .wp-header .wp-name { display:none; }\n"
        ".mtn-detail .wp-header { margin:0 0 8px 2px; }\n"
        ".wm-info .rl { width:1.1em; height:1.1em; vertical-align:-0.2em; color:#6F7FD1; }\n"
        "#mtn-name { display:flex; align-items:center; gap:8px; white-space:nowrap; }\n"
        ".cc-tiers { display:inline-flex; gap:2px; padding:3px; margin-top:10px; background:var(--soft); border-radius:9px; align-self:flex-start; }\n"
        ".cc-tiers button { border:none; background:none; padding:5px 12px; border-radius:7px; font:inherit; font-size:12.5px; font-weight:600; color:var(--mut); cursor:pointer; }\n"
        ".cc-tiers button small { margin-left:6px; font-size:11px; font-weight:500; color:var(--faint); font-variant-numeric:tabular-nums; }\n"
        ".cc-tiers button:hover { color:var(--ink); }\n"
        ".cc-tiers button.active { background:var(--card); color:var(--ink); box-shadow:0 0 0 1px var(--line), 0 1px 2px rgba(20,24,35,.06); }\n"
        ".cc-tiers button:focus-visible { outline:2px solid var(--acc); outline-offset:2px; }\n"
        ".cc-wp { font-size:11px; color:var(--faint); margin-top:3px; }\n"
        # Forecast | Cameras switch and the camera view
        ".cc-head-r { display:flex; flex-direction:column; align-items:flex-end; gap:6px; }\n"
        ".cc-view { display:inline-flex; gap:2px; padding:3px; background:var(--soft); border-radius:9px; }\n"
        ".cc-view[hidden] { display:none; }\n"
        ".cc-view button { white-space:nowrap; border:none; background:none; padding:4px 11px; border-radius:7px; font:inherit; font-size:12px; font-weight:600; color:var(--mut); cursor:pointer; }\n"
        ".cc-view button:hover { color:var(--ink); }\n"
        ".cc-view button.active { background:var(--card); color:var(--ink); box-shadow:0 0 0 1px var(--line), 0 1px 2px rgba(20,24,35,.06); }\n"
        ".cc-view button:focus-visible { outline:2px solid var(--acc); outline-offset:2px; }\n"
        ".cc-view button span { margin-left:5px; font-size:11px; color:var(--faint); font-variant-numeric:tabular-nums; }\n"
        # as tall as the photo + caption + thumbnails: a 0 flex-basis collapsed it to nothing wherever the
        # panel has no fixed height (phones, and the Volcanos tab's stacked layout)
        ".cc-cams { flex:1 0 auto; display:flex; flex-direction:column; gap:8px; padding-top:10px; }\n"
        ".cc-cams[hidden], .cc-charts[hidden], .cc-tiers[hidden] { display:none; }\n"
        ".cam-main { position:relative; margin:0; border-radius:8px; overflow:hidden; background:#10131A; aspect-ratio:3/2; flex:none; }\n"
        ".cam-main img { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; }\n"
        ".cam-msg { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; padding:20px; text-align:center; color:var(--zero); font-size:13px; }\n"
        ".cam-msg[hidden] { display:none; }\n"
        ".cam-thumbs { display:grid; grid-template-columns:repeat(auto-fill,minmax(96px,1fr)); gap:8px; }\n"
        ".cam-thumbs:empty { display:none; }\n"
        ".cam-thumbs button { display:flex; flex-direction:column; gap:4px; padding:0; border:none; background:none; font:inherit; font-size:11.5px; font-weight:600; color:var(--mut); text-align:left; cursor:pointer; }\n"
        ".cam-thumbs img { width:100%; aspect-ratio:3/2; object-fit:cover; border-radius:6px; background:#10131A; transition:opacity .15s; }\n"
        ".cam-thumbs button:hover { color:var(--ink); }\n"
        ".cam-thumbs button:hover img { opacity:.85; }\n"
        ".cam-thumbs button:focus-visible { outline:2px solid var(--acc); outline-offset:2px; border-radius:6px; }\n"
        ".cam-cap { font-size:12px; color:var(--mut); line-height:1.5; }\n"
        ".cam-cap b { color:var(--ink); }\n"
        ".cam-cap .cam-when { font-variant-numeric:tabular-nums; }\n"
        ".cam-cap .cam-night { color:#8A5A00; }\n"
        ".cam-cap button { border:none; background:none; padding:0; font:inherit; font-weight:600; color:var(--acc); cursor:pointer; }\n"
        ".cam-cap a { color:var(--mut2); }\n"
    )
    map_js = (
        "mapboxgl.accessToken='__TOKEN__';\n"
        "var mtns=__MTNS__;\n"
        "var tmap=new mapboxgl.Map({container:'trailmap',style:'mapbox://styles/mapbox/outdoors-v12',center:[-121.9,45.0],zoom:6,attributionControl:false});\n"
        "tmap.fitBounds([[-122.3,44.55],[-121.2,46.95]],{padding:{top:70,bottom:30,left:20,right:20}});   // Jefferson to Rainier; pan for the rest\n"
        "if(window.ResizeObserver)new ResizeObserver(function(){tmap.resize();}).observe(document.getElementById('trailmap'));   // as tall as the table + charts\n"
        "tmap.on('load',function(){\n"
        "  tmap.addSource('mapbox-dem',{type:'raster-dem',url:'mapbox://mapbox.mapbox-terrain-dem-v1',tileSize:512});\n"
        "  tmap.setTerrain({source:'mapbox-dem',exaggeration:1.2});\n"
        "  mtns.forEach(function(m,i){\n"
        "    var el=document.createElement('button');el.className='mtn-marker mtn-pin';el.setAttribute('aria-label',m.name);el.style.setProperty('--s',m.scale);\n"
        "    el.innerHTML=m.icon+'<span class=\"mtn-pin-name\">'+m.name+'</span>';\n"
        "    el.addEventListener('click',function(){window.selectMountain(i);});\n"
        "    new mapboxgl.Marker({element:el,anchor:'bottom',offset:m.off}).setLngLat([m.lon,m.lat]).addTo(tmap);\n"
        "  });\n"
        "  window.pinFlip=function(){var r=tmap.getContainer().getBoundingClientRect();\n"
        "    document.querySelectorAll('.mtn-pin').forEach(function(el){var b=el.getBoundingClientRect(),n=el.querySelector('.mtn-pin-name');\n"
        "      var reach=b.right+(el.classList.contains('active')?b.width*0.5:b.width*0.1)+(n?n.offsetWidth:120)+8;   // where its name would end on the right\n"
        "      el.classList.toggle('flip',reach>r.right);});};\n"
        "  tmap.on('moveend',window.pinFlip);\n"
        "  window.selectMountain(undefined,true);\n"
        "  if(window.AQL){var sym;tmap.getStyle().layers.some(function(l){if(l.type==='symbol'){sym=l.id;return true;}});window.AQL.attach(tmap,sym);}\n"
        "});\n"
        # overview-map air-quality toggle (regional smoke is best seen at this scale)
        "var ov={l:'none',d:0},octl=document.getElementById('ovlyr'),oleg=document.getElementById('ovleg'),ovApply=null;\n"
        "if(octl&&window.AQL){\n"
        "  ovApply=function(){\n"
        "    octl.querySelectorAll('[data-l]').forEach(function(b){b.classList.toggle('active',b.dataset.l===ov.l);});\n"
        "    octl.querySelectorAll('[data-d]').forEach(function(b){b.classList.toggle('active',+b.dataset.d===ov.d);});\n"
        "    octl.querySelector('.lyr-days').hidden=ov.l==='none';\n"
        "    var p=document.getElementById('mtn-pick'),m=mtns[p?+p.value:0];\n"
        "    if(ov.l==='aq'){oleg.innerHTML=window.AQL.legend(ov.d,m.lat,m.lon,m.name);oleg.hidden=false;}else oleg.hidden=true;\n"
        "    window.AQL.show(tmap,ov.d,ov.l==='aq');\n"
        "  };\n"
        "  window.ovApply=ovApply;\n"
        "  octl.addEventListener('click',function(ev){var b=ev.target.closest('button');if(!b)return;\n"
        "    if(b.dataset.l)ov.l=b.dataset.l;if(b.dataset.d)ov.d=+b.dataset.d;ovApply();});\n"
        "}\n"
    ).replace("__TOKEN__", MAPBOX_TOKEN).replace("__MTNS__", markers_json)

    ov_ctl = ""
    if aq:
        ov_days = "".join(f'<button data-d="{i}"{" class=active" if i == 0 else ""}>{d["label"]}</button>'
                          for i, d in enumerate(aq["days"]))
        ov_ctl = ('<div class="lyr-ctl" id="ovlyr"><div><button class="active" data-l="none">Map</button>'
                  '<button data-l="aq">Air quality</button></div><div class="lyr-days" hidden>' + ov_days + '</div></div>'
                  '<div class="lyr-leg" id="ovleg" hidden></div>')

    opts = ''.join(f'<option value="{mi}">{html.escape(m["name"])}</option>' for mi, m in enumerate(MOUNTAINS))
    # page_css after detail_css so the trail-specific layout wins over render_hike_forecast's defaults
    full_html = '<html><head><style>' + detail_css + page_css + '</style></head><body><div class="trails">'
    full_html += '<div class="lay-a"><div class="la-main">'
    full_html += '<div class="detail-list">' + details + '</div>'   # the selected volcano's table, then its charts
    full_html += ('<div class="cc-panel" id="mtn-cc"><div class="cc-head"><div><div class="cc-kicker" id="mtn-kicker">Next 24 hours</div>'
                  '<label class="cc-pick"><span id="mtn-name">' + mtn_icon(MOUNTAINS[DEFAULT_MTN]["uid"], 30) + html.escape(MOUNTAINS[DEFAULT_MTN]["name"]) + '</span>'
                  '<svg width="10" height="6" aria-hidden="true"><path d="M1 1l4 4 4-4" fill="none" stroke="var(--faint)" stroke-width="1.6"/></svg>'
                  '<select id="mtn-pick" aria-label="Mountain" onchange="selectMountain(+this.value)">' + opts + '</select></label>'
                  '<div class="cc-wp" id="mtn-wp"></div></div>'
                  '<div class="cc-head-r"><div class="cc-view" id="mtn-view" role="group" aria-label="View">'
                  '<button class="active" data-view="fc">Forecast</button><button data-view="cams">Cameras<span id="mtn-camn"></span></button></div>'
                  '<div class="cc-now"></div></div></div>'
                  '<div class="cc-tiers" id="mtn-tiers" role="group" aria-label="Elevation"></div>'
                  '<div class="cc-charts"></div><div class="cc-tip" hidden></div>'
                  '<div class="cc-cams" id="mtn-cams" hidden>'
                  '<figure class="cam-main"><img class="cam-img" alt=""><div class="cam-msg" hidden></div></figure>'
                  '<div class="cam-cap"></div><div class="cam-thumbs" role="group" aria-label="Other cameras"></div></div></div>')
    full_html += '</div>'   # la-main
    full_html += ('<div class="la-map map-panel"><div class="map-wrap trail-map-wrap"><div id="trailmap"></div>' + ov_ctl +
                  '<div class="legend">Click a mountain for its forecast</div></div></div>')
    full_html += '</div></div>'   # lay-a, .trails
    full_html += '<script>' + AQ_JS.replace("__AQ__", json.dumps(aq, separators=(",", ":"))) + '</script>'
    full_html += '<script>' + TRAILS_JS.replace("__MT__", mt_json).replace("__DEF__", str(DEFAULT_MTN)) + '</script>'
    full_html += "<script>window.lazyMap('trails-overview',function(){\n" + map_js + "\n});</script>"
    full_html += '</body></html>'
    return full_html


# ---------------------------------------------------------------------------
# Page 3: Mt Hood Ski
# ---------------------------------------------------------------------------
def fetch_latest_youtube(channel_handle):
    """Get latest video from a YouTube channel handle (e.g. '@TheChristomer').
    Returns (video_id, title, published) or (None, None, None). No API key needed.
    Tries the channel's RSS feed first; YouTube has been 404ing those feeds, so it
    falls back to the newest video on the channel's /videos page + the oEmbed title."""
    try:
        resp = requests.get(f"https://www.youtube.com/{channel_handle}",
                            headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        m = re.search(r'"channelId":"(UC[^"]+)"', resp.text)
        if not m:
            m = re.search(r'channel_id=(UC[^&"]+)', resp.text)
        if m:
            feed = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={m.group(1)}", timeout=10)
            if feed.status_code == 200:
                ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
                entry = ET.fromstring(feed.text).find("a:entry", ns)
                if entry is not None:
                    vid = entry.find("yt:videoId", ns).text
                    title = entry.find("a:title", ns).text
                    pub = entry.find("a:published", ns).text[:10]  # YYYY-MM-DD
                    return vid, title, pub
    except Exception:
        pass
    try:
        page = requests.get(f"https://www.youtube.com/{channel_handle}/videos",
                            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US"}, timeout=10).text
        m = re.search(r'"videoId":"([\w-]{11})"', page)
        if not m:
            return None, None, None
        vid = m.group(1)
        title = requests.get("https://www.youtube.com/oembed",
                             params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"},
                             timeout=10).json().get("title")
        ago = re.search(r'"content":"(\d+ (?:second|minute|hour|day|week|month|year)s? ago)"', page)
        return vid, title, ago.group(1) if ago else ""
    except Exception:
        return None, None, None


def fetch_gorge_snow_forecast():
    """Temira's human Mt Hood snow forecast from thegorgeismygym.com.
    Returns (html_str, status, posted) - html_str is the forecast body, status 'current',
    'offseason' or 'stale', posted the post's date ("Thu Sep 24") or None. She posts daily; the snow section is only current when the
    post is from the last 2 days and the section isn't her end-of-season note (keyword checks
    alone passed week-old forecasts, since any weekday name or 'snow level' counted)."""
    try:
        r = requests.get("https://thegorgeismygym.com/forecast/",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code != 200:
            return None, None, None
        soup = BeautifulSoup(r.content, "html.parser")
        div = soup.find(id="snow-forecast")
        if div is not None and len(div.get_text(" ", strip=True)) < 200:
            div = None   # (Dec 2026: the id is back, but on a small anchor - 21 characters, the forecast isn't in it)
        if not div:
            # her newer posts (Oct 2026): a "MT HOOD SNOW FORECAST" heading, then paragraphs up to the next heading
            # (a section heading, not the post title, which also says "Mt Hood snow forecast"; copies, so the
            # page keeps its <time> for the date below)
            head = next((h for h in soup.find_all(["h2", "h3", "h4"])
                         if re.match(r"MT\.? HOOD SNOW FORECAST", h.get_text(" ", strip=True).upper())), None)
            if not head:
                return None, None, None
            div = soup.new_tag("div")
            for el in head.find_next_siblings():
                if el.name in ("h1", "h2", "h3", "h4") or el.find(["h1", "h2", "h3", "h4"]):
                    break
                div.append(copy.copy(el))
        now_pt = datetime.now(ZoneInfo('America/Los_Angeles'))
        # the post's own date: a <time datetime>, else the first "September 24, 2026" on the page
        posted = None
        t = soup.find("time", attrs={"datetime": True})
        try:
            if t:
                posted = datetime.fromisoformat(t["datetime"].replace("Z", "+00:00")).astimezone(ZoneInfo('America/Los_Angeles'))
        except ValueError:
            posted = None
        if posted is None:
            m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s*(\d{4})", soup.get_text(" "))
            if m:
                posted = datetime.strptime(" ".join(m.groups()), "%B %d %Y").replace(tzinfo=ZoneInfo('America/Los_Angeles'))
        fresh = posted is not None and (now_pt.date() - posted.date()).days <= 2
        lines = [l for l in div.get_text(separator='\n', strip=True).split('\n')
                 if l.strip() and l.strip().upper() != 'MT HOOD SNOW FORECAST']
        body = '\n'.join(lines)
        offseason = any(k in body.lower() for k in ('end-of-season', 'end of season', 'see you next', 'off-season', 'offseason'))
        status = 'offseason' if offseason else ('current' if fresh and len(body) >= 80 else 'stale')
        paras = [p.get_text(strip=True) for p in div.find_all(['p', 'li'])]
        paras = [x for x in paras if x and x.upper() != 'MT HOOD SNOW FORECAST'] or [body[:500]]
        forecast_html = ''.join(f'<p>{html.escape(x)}</p>' for x in paras)
        # her charts in the section (e.g. "Extended Mt Hood Snow Forecast"), not the subscribe banner
        for fig in div.find_all("figure"):
            img, cap = fig.find("img"), fig.find("figcaption")
            src = img.get("src") if img else None
            if not src or "subscribe" in src.lower() or not src.startswith("https://"):
                continue
            label = cap.get_text(" ", strip=True) if cap else "Temira's chart"
            forecast_html += (f'<p><img src="{html.escape(src)}" alt="{html.escape(label)}" '
                              f'style="display:block;width:100%;max-width:552px;height:auto;border-radius:8px;border:0;"></p>')
        return forecast_html, status, (posted.strftime("%a %b %d").replace(" 0", " ") if posted else None)
    except Exception as exc:
        print(f"  WARNING: Gorge Is My Gym forecast unavailable ({exc})")
        return None, None, None


# first = the page's default (10-day table, snow summary, 24-hour panel, selected map marker)
SKI_POINTS = [
    {"name":"Meadows Base","lat":45.33144,"lon":-121.66413,"color":"#6BBF68"},
    {"name":"Top of Blue","lat":45.34425,"lon":-121.67252,"color":"#4FB1BE"},
    {"name":"Top of Cascade","lat":45.34971,"lon":-121.68164,"color":"#525D45"},
]

LIFT_LINES = [
    {"name":"Blue","color":"#4FB1BE","dashed":0,"coords":[[-121.66413,45.33144],[-121.67252,45.34425]]},
    {"name":"Cascade","color":"#525D45","dashed":0,"coords":[[-121.66413,45.33144],[-121.68164,45.34971]]},
]


def meters_to_miles(v):
    return None if v is None else v * 0.000621371


def meters_to_inches(v):
    return 0 if v is None else v * 39.3701


def fmt_vis(mi):
    if mi is None:
        return "--"
    if mi >= 10:
        return "10+ mi"
    if mi >= 1:
        return f"{mi:.1f} mi"
    return f"{mi:.2f} mi"


def vis_color(mi):
    # Text color, not a fill: good visibility stays quiet, only poor visibility draws the eye
    if mi is None:
        return "var(--zero)"
    if mi < 1:
        return "#D11A24"
    if mi < 3:
        return "#C9760A"
    if mi < 6:
        return "#8C7440"
    return "var(--mut2)"


def wind_chill_f(t, w):
    if t is None or w is None: return t
    if t > 50 or w < 3: return t
    return 35.74 + 0.6215*t - 35.75*(w**0.16) + 0.4275*t*(w**0.16)


def fmt_depth(inches):
    if inches is None or inches < 0.25:
        return '0"'
    if inches >= 12:
        return f'{inches:.0f}"'
    if inches >= 3:
        return f'{inches:.1f}"'
    return f'{inches:.2f}"'


HOOD_SNOTEL = "651:OR:SNTL"   # Mt Hood Test Site, 5,370 ft, beside Meadows' base area
_hood_obs, _hood_base = {}, {}   # the station's numbers (fetched once a build); Meadows Base's model precip


def hood_snotel(now):
    """Measured at the Mt Hood Test Site SNOTEL: {"days": {date: {"gain", "prcp"}}, "last24": {"gain", "prcp"} or None},
    or None. gain = snow-depth increase (in; 0 when the depth is under 4", sensor noise on bare ground), prcp = gauge
    water (in). A daily value is the reading at the END of that day (checked against the hourly series), so a day's
    gain is its depth minus the day before's."""
    if "v" in _hood_obs:
        return _hood_obs["v"]
    out = None
    try:
        api = "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data"
        today = now.date()
        d = requests.get(api, params={"stationTriplets": HOOD_SNOTEL, "elements": "SNWD,PRCP", "duration": "DAILY",
                                      "beginDate": (today - timedelta(days=17)).isoformat(), "endDate": today.isoformat()},
                         timeout=60).json()
        v = {el["stationElement"]["elementCode"]: {x["date"][:10]: x["value"] for x in el.get("values", []) if x.get("value") is not None}
             for rec in d for el in rec.get("data", [])}
        sd, pr = v.get("SNWD", {}), v.get("PRCP", {})
        days = {}
        for k in range(1, 16):
            dd = today - timedelta(days=k)
            a, b = sd.get(dd.isoformat()), sd.get((dd - timedelta(days=1)).isoformat())
            if a is None or b is None or pr.get(dd.isoformat()) is None:
                continue
            days[dd] = {"gain": max(0.0, float(a) - float(b)) if a >= 4 else 0.0, "prcp": float(pr[dd.isoformat()])}
        last24 = None
        try:   # the last 24 hours from the hourly series (station local standard time)
            h = requests.get(api, params={"stationTriplets": HOOD_SNOTEL, "elements": "SNWD,PREC", "duration": "HOURLY",
                                          "beginDate": (now - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M"),
                                          "endDate": (now + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")}, timeout=60).json()
            hv = {el["stationElement"]["elementCode"]: [(datetime.strptime(x["date"][:16], "%Y-%m-%d %H:%M"), float(x["value"]))
                                                         for x in el.get("values", []) if x.get("value") is not None]
                  for rec in h for el in rec.get("data", [])}

            def change(series):
                if not series:
                    return None
                t1, v1 = series[-1]
                old = [v for t, v in series if t <= t1 - timedelta(hours=24)]
                return None if not old or now - t1 > timedelta(hours=4) else (v1, v1 - old[-1])
            g, p = change(hv.get("SNWD")), change(hv.get("PREC"))
            if g and p:
                last24 = {"gain": max(0.0, g[1]) if g[0] >= 4 else 0.0, "prcp": max(0.0, p[1])}
        except Exception as exc:
            print(f"  WARNING: SNOTEL hourly unavailable ({exc})")
        out = {"days": days, "last24": last24} if days else None
        print(f"  SNOTEL Mt Hood Test Site: {len(days)} days" + (f", last 24 h {last24['gain']:.0f} in / {last24['prcp']:.2f} in water" if last24 else ""))
    except Exception as exc:
        print(f"  WARNING: SNOTEL Mt Hood Test Site unavailable ({exc})")
    _hood_obs["v"] = out
    return out


def _water_factor(gauge, model_p):
    """the gauge's water against the model's at the base that day: how much the model under- or over-did the storm"""
    return 1.0 if model_p is None or model_p < 0.05 else min(2.5, max(0.25, gauge / model_p))


def snotel_depth_ratio(base_snow, base_p, days):
    """Measured depth gain at the base against the model's snowfall there (water-corrected), over the past days that
    were all snow at the base (model ratio >= 7:1, so warm days with rain at 5,370 ft don't count). Fresh snow settles,
    so the sensor gains less than what fell (~0.65 in the Oct 2026 backtest); this puts the lifts above in the same
    terms as the base's measured number. Clamped 0.4-1.2; 0.65 without enough snowy days."""
    got = want = 0.0
    for dd, o in days.items():
        p, sn = base_p.get(dd, 0.0), base_snow.get(dd, 0.0)
        if p >= 0.1 and sn >= 7 * p:
            got += o["gain"]
            want += sn * _water_factor(o["prcp"], p)
    return min(1.2, max(0.4, got / want)) if want >= 6 else 0.65


def snotel_refine(pi, snow, base_p, obs, k=0.65):
    """One past day (or the last 24 h) at lift pi: (inches, how). Meadows Base = the measured depth gain. Higher up,
    the model's snow x the water factor (the gauge's catch against the model's base precipitation that day: a storm
    the model under- or over-did is put right, while the rain / snow split by elevation stays the model's) x k
    (snotel_depth_ratio: snowfall -> depth gain, like the base's number), never less than the base gain. Without the
    station: the model's estimate."""
    if obs is None:
        return snow, "est"
    if pi == 0:
        return obs["gain"], "snotel"
    return max(snow * _water_factor(obs["prcp"], base_p) * k, obs["gain"]), "adj"


def snow_summary_html(pi, lat, lon, ev, now, entries):
    """OpenSnow-style snow summary for one point: the previous 5 days (owner, 2026-10-23; 15 are still
    fetched for the email's and widget's past week), the last 24 hours, and the next 10 days. The past is estimated like the forecast: Open-Meteo's
    recent-past record at the point's own elevation, through the same wet-bulb snow model."""
    past, last24, past_p, last24_p = {}, 0.0, {}, 0.0
    try:
        d = requests.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": lat, "longitude": lon, "hourly": ["precipitation", "temperature_2m", "dew_point_2m"],
            "temperature_unit": "fahrenheit", "precipitation_unit": "inch", "timezone": "auto",
            "past_days": 15, "forecast_days": 1, **ev}, timeout=60).json()["hourly"]
        for t, pr, tf, dw in zip(d["time"], d["precipitation"], d["temperature_2m"], d["dew_point_2m"]):
            dt = datetime.strptime(t, "%Y-%m-%dT%H:%M")
            if dt > now or not pr:
                continue
            sn = new_snow_in(pr, tf, rh_from_dew(tf, dw) if tf is not None and dw is not None else None)[0]
            if dt.date() < now.date():
                past[dt.date()] = past.get(dt.date(), 0.0) + sn
                past_p[dt.date()] = past_p.get(dt.date(), 0.0) + pr
            if dt > now - timedelta(hours=24):
                last24 += sn
                last24_p += pr
    except Exception as exc:
        print(f"  WARNING: past snow unavailable ({exc})")
    today = now.date()
    # measured history (owner, 2026-12-25): Meadows Base = the SNOTEL depth gain; the lifts above = the model
    # corrected to the station's gauge (snotel_refine). Lift 0 runs first, so its model water is there for the rest.
    obs = hood_snotel(now)
    if pi == 0:
        _hood_base.clear()
        _hood_base.update({"p": past_p, "p24": last24_p,
                           "k": snotel_depth_ratio(past, past_p, obs["days"]) if obs else 0.65})
        if obs:
            print(f"  Mt Hood past snow: lifts above the base scaled by {_hood_base['k']:.2f} (SNOTEL depth gain vs model snowfall)")
    how, kk = {}, _hood_base.get("k", 0.65)
    for k in range(15, 0, -1):
        dd = today - timedelta(days=k)
        past[dd], how[dd] = snotel_refine(pi, past.get(dd, 0.0), _hood_base.get("p", {}).get(dd), (obs or {}).get("days", {}).get(dd), kk)
    last24, how24 = snotel_refine(pi, last24, _hood_base.get("p24"), (obs or {}).get("last24"), kk)
    days_past = [(today - timedelta(days=k), past.get(today - timedelta(days=k), 0.0)) for k in range(15, 0, -1)]
    HOW = {"snotel": "measured at the Mt Hood Test Site SNOTEL", "adj": "estimated, corrected to the Mt Hood Test Site SNOTEL",
           "est": "estimated"}
    fut = OrderedDict()
    for e in entries:
        dd = datetime.strptime(e["date_key"], "%Y-%m-%d").date()
        if dd > today:
            fut[dd] = fut.get(dd, 0.0) + e["snow_in"]
    days_fut = list(fut.items())[:10]
    NEWS.setdefault("past", {})[SKI_POINTS[pi]["name"]] = [(d.isoformat(), round(v, 2)) for d, v in days_past]
    if SKI_POINTS[pi]["name"] == "Meadows Base":   # the snow-timeline widget: today + the next 6 days, and the past
        f7 = OrderedDict()
        for e in entries:
            dd = datetime.strptime(e["date_key"], "%Y-%m-%d").date()
            if dd >= today:
                f7[dd] = f7.get(dd, 0.0) + e["snow_in"]
        WIDGET["hood_fut"] = list(f7.items())[:7]
        WIDGET["hood_past"] = days_past

    def amt(v, big=False):
        if v < 0.05:
            return "0"
        return f"{v:.0f}" if v >= 10 or (big and v >= 1) else f"{v:.1f}"

    def group(label, ds, col):
        tot = sum(v for _, v in ds)
        return (f'<div class="ss-grp" style="grid-column:{col} / span {len(ds)}"><div class="ss-lbl">{label}</div>'
                f'<div class="ss-tot"><span>{amt(tot)}″</span></div></div>')

    shown = days_past[-5:]   # the chart's history
    s_max = max([1.0] + [v for _, v in shown + days_fut])   # one bar scale for past and future

    def cells(ds, col0, past_side):
        out = ""
        for k, (dd, v) in enumerate(ds):
            wk = " ss-wk" if dd.weekday() >= 5 else ""
            hpx = 0 if v < 0.05 else max(3, round(52 * v / s_max))
            out += (f'<div class="ss-day{wk}{" ss-past" if past_side else ""}{" ss-zero" if v < 0.05 else ""}" style="grid-column:{col0 + k}" '
                    f'title="{dd:%a %b} {dd.day}: {amt(v)}\u2033{" (" + HOW[how.get(dd, "est")] + ")" if past_side else " forecast"}">'
                    f'<div class="ss-bar"><b>{amt(v)}</b><em style="height:{hpx}px"></em></div><i>{dd.strftime("%a")[0]}<br>{dd.day}</i></div>')
        return out

    nf = len(days_fut)
    grid = (group("Prev 1–5 days", shown, 1)
            + f'<div class="ss-now" style="grid-column:6;grid-row:1 / span 3"><div class="ss-lbl">Last 24 hours</div>'
              f'<div class="ss-big">{amt(last24, True)}″</div><div class="ss-when">{now:%a} {now.day} '
              f'{now.strftime("%I:%M%p").lstrip("0").lower()[:-1]}<br><span title="{HOW[how24]}">'
              f'{ {"snotel": "Measured (SNOTEL)", "adj": "Corrected to SNOTEL", "est": "Estimated"}[how24]}</span></div></div>'
            + group("Next 1–5 days", days_fut[0:5], 7)
            + (group("Next 6–10 days", days_fut[5:10], 12) if nf > 5 else "")
            + cells(shown, 1, True) + cells(days_fut, 7, False))
    return (f'<div class="snowsum" data-p="{pi}"{" hidden" if pi else ""}><div class="ss-grid" '
            f'style="grid-template-columns:repeat(5,minmax(26px,1fr)) minmax(130px,1.6fr) repeat({max(nf, 1)},minmax(26px,1fr))">{grid}</div></div>')


def hood_layers(profile, lat=SKI_POINTS[0]["lat"], lon=SKI_POINTS[0]["lon"]):
    """The Meadows picture's terrain layers, hourly from now: temperature, gust, new snow since
    now and estimated snow depth at every PROFILE_ELEVS_M level. None without a profile."""
    if not profile or "frames" not in profile:
        return None
    F, now_ms = profile["frames"], datetime.now().timestamp() * 1000
    L = len(PROFILE_ELEVS_M)
    obs = snowpack.observed_depths(lat, lon)
    d0 = snowpack.initial_profile(PROFILE_ELEVS_M, [(z, d) for z, d, _ in obs])
    seq, prev_cum, cum_start = [], None, None
    for di in range(len(F["ts"])):
        before = [sum(F["day_snow"][k][li] for k in range(di)) for li in range(L)]   # snow in the days before
        for fi, ts in enumerate(F["ts"][di]):
            cum = [before[li] + F["snow"][di][fi][li] for li in range(L)]
            if ts < now_ms - 30 * 60000:
                prev_cum = cum
                continue
            if cum_start is None:
                cum_start = prev_cum or cum
                prev_cum = cum_start
            seq.append({"t": ts, "temp": F["temp"][di][fi], "gust": F["gust"][di][fi],
                        "snow": [round(max(0.0, c - s0), 1) for c, s0 in zip(cum, cum_start)],
                        "new": [max(0.0, c - p) for c, p in zip(cum, prev_cum)]})
            prev_cum = cum
    depth = snowpack.evolve(d0, seq, hours=1)
    for fr, dp in zip(seq, depth):
        fr["depth"] = dp
        del fr["new"]
    print(f"  Meadows layers: {len(seq)} frames; SNOTEL depths "
          + (", ".join(f"{n} {d:.0f}\"" for _, d, n in obs) or "none nearby"))
    return {"elev": PROFILE_ELEVS_M, "frames": seq,
            "stations": [{"name": n, "elev_ft": round(z * 3.28084), "depth": d} for z, d, n in obs]}


def layer_depth(layers, elev_m, dt):
    """Estimated depth (in) at one elevation and local time, from the nearest earlier frame."""
    fr = layers["frames"]
    if not fr:   # (no frames, e.g. a stale cache whose hours are all past: no estimate)
        return 0.0
    ts = dt.replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp() * 1000
    k = max([i for i, f in enumerate(fr) if f["t"] <= ts + 90 * 60000] or [0])
    E, D = layers["elev"], fr[k]["depth"]
    z = min(max(elev_m or 0, E[0]), E[-1])
    for i in range(1, len(E)):
        if z <= E[i]:
            return D[i - 1] + (D[i] - D[i - 1]) * (z - E[i - 1]) / (E[i] - E[i - 1])
    return D[-1]


# Mt Hood page, top-right panel: the next 24 hours at Top of Blue / Top of Cascade (with
# the cloud cross-section with the tier's elevation dotted), and Meadows' cameras.
HOOD_JS = r"""
var HP=__HP__, HCAMS=__HCAMS__, sel=0, view='fc', cam=0, daySel=null;
window.HOOD_HP=HP;   // the picture's weather (HoodScene)
var charts=WxCharts(document.getElementById('hood-cc')), tiers=document.getElementById('hood-tiers');
var camsEl=document.getElementById('hood-cams'), camsView=WxCams(camsEl);
function draw(){
  tiers.innerHTML=HP.map(function(p,j){return'<button class="'+(j===sel?'active':'')+'" data-t="'+j+'">'+p.name+'<small>'+p.elev_ft.toLocaleString('en-US')+'\u2032</small></button>';}).join('');
  document.getElementById('hood-wp').textContent=HP[sel].name+' \u00b7 '+HP[sel].elev_ft.toLocaleString('en-US')+'\u2032';
  document.querySelectorAll('#page3 .ski-marker').forEach(function(el,j){el.classList.toggle('active',j===sel);});
  document.querySelectorAll('#page3 [data-p]').forEach(function(el){el.hidden=+el.dataset.p!==sel;});
  document.querySelectorAll('#page3 .hood-pick [data-t]').forEach(function(b){b.classList.toggle('active',+b.dataset.t===sel);});
  charts.set(WxCharts.day(HP[sel].hrs,daySel),{elev:HP[sel].elev_ft});
  WxCharts.kick(document.querySelector('#hood-cc .cc-kicker'),HP[sel].hrs,daySel,'hood');
  document.querySelectorAll('#page3 .ski-tbl td.dsum').forEach(function(c){c.classList.toggle('dsel',WxCharts.has(daySel,c.dataset.d));});
}
function setView(v){
  var n=HCAMS.length;if(v==='cams'&&!n)v='fc';view=v;
  document.querySelectorAll('#hood-view [data-view]').forEach(function(b){b.classList.toggle('active',b.dataset.view===v);});
  document.getElementById('hood-view').hidden=!n;
  document.getElementById('hood-camn').textContent=n?' '+n:'';
  var fc=v==='fc';camsEl.hidden=fc;document.querySelector('#hood-cc .cc-charts').hidden=!fc;tiers.hidden=!fc;
  if(!fc)camsView.show(HCAMS,Math.min(cam,n-1),function(j){cam=j;});
}
window.hoodPick=function(i){if(i!==undefined)sel=i;WxState.set('hood',sel);draw();};
WxDayH.push(function(uid,di,mode){if(uid!=='hood')return false;daySel=WxCharts.pick(daySel,di,mode,'hood');
  WxState.set('hday',daySel==null?null:{d:daySel,on:WxState.today});draw();return true;});
(function(){   // the video poster: Mt Hood with the weather at the base right now
  var b=document.getElementById('yt-badge'),h=HP[0]&&HP[0].hrs[0];if(!b||!h||!window.wxArt)return;
  var w=window.wxArt(h),ic=b.querySelector('svg');
  if(w.back)ic.insertAdjacentHTML('beforebegin','<svg class="mtn-wx" viewBox="0 0 32 22" aria-hidden="true">'+w.back+'</svg>');
  if(w.front)ic.insertAdjacentHTML('afterend','<svg class="mtn-wx" viewBox="0 0 32 22" aria-hidden="true">'+w.front+'</svg>');
  document.getElementById('yt-wx').textContent=HP[0].name+' now \u00b7 '+w.label;
  var m=/(\d+)(AM|PM)/.exec(h.t),hr=m?(+m[1]%12+(m[2]==='PM'?12:0)):12;
  b.closest('.yt-card').classList.toggle('day',hr>=7&&hr<19);
})();
[tiers].concat([].slice.call(document.querySelectorAll('#page3 .hood-pick'))).forEach(function(g){
  g.addEventListener('click',function(ev){var b=ev.target.closest('[data-t]');if(b)window.hoodPick(+b.dataset.t);});});
document.getElementById('hood-view').addEventListener('click',function(ev){var b=ev.target.closest('[data-view]');if(b)setView(b.dataset.view);});
(function(){var h=WxState.get('hood'),dy=WxState.get('hday');if(typeof h==='number'&&HP[h])sel=h;
  if(dy&&dy.on===WxState.today)daySel=dy.d;})();
draw();setView('fc');
"""

# Terrain layers on a 3D Mapbox map: every pixel of Mapbox's elevation tiles coloured by the forecast
# at its own elevation (raster-color on the DEM), 3-hourly on a time slider; same colour ramps as the
# Map tab. TerrainLayers(map, HL, wrap, uid): HL = {elev, frames:[{t,temp,gust,snow,depth}], pts, tz,
# stations or depthNote}; wrap holds the .lyr-ctl / .lyr-leg / range input / .lyr-rtime controls.
# Used by the Mt Hood page and the live trail page.
TERRAIN_LAYERS_JS = r"""
window.TerrainLayers=function(map,HL,wrap,uid){
var st={l:((wrap.querySelector('.lyr-ctl [data-l].active')||{dataset:{}}).dataset.l||'temp'),k:0}, timer=null, tz=HL.tz||'America/Los_Angeles', src=uid+'-elev', lyr=uid+'-wx';
var RAMPS={
  temp:{S:[[-10,[75,44,127]],[5,[90,79,176]],[20,[79,127,201]],[29,[140,195,234]],[32,[250,252,255]],[35,[189,227,214]],[45,[124,196,122]],[60,[233,201,90]],[75,[242,154,59]],[90,[224,64,47]]],
        a:0.62,title:'Temperature',unit:'\u00b0F',lo:-10,hi:90,ticks:['-10\u00b0','32\u00b0','60\u00b0','90\u00b0F'],fmt:function(v){return Math.round(v)+'\u00b0F';}},
  gust:{S:[[0,[255,255,255,0]],[12,[255,255,255,0]],[20,[250,232,150,0.42]],[30,[250,190,80,0.58]],[40,[240,130,50,0.68]],[55,[215,55,45,0.76]],[70,[150,40,120,0.8]],[90,[75,20,85,0.85]]],
        a:1,title:'Wind gusts on exposed terrain',lo:0,hi:90,ticks:['0','30','60','90 mph'],fmt:function(v){return Math.round(v)+' mph';}},
  snow:{S:[[0,[255,255,255,0]],[0.1,[190,220,250,0.35]],[1,[150,195,245,0.6]],[3,[95,150,230,0.72]],[6,[60,100,210,0.8]],[12,[90,60,190,0.84]],[24,[150,50,170,0.88]]],
        a:1,title:'New snow',lo:0,hi:24,ticks:['0\u2033','6\u2033','12\u2033','24\u2033+'],fmt:function(v){return (v<1?v.toFixed(1):Math.round(v))+'\u2033';}},
  depth:{S:[[0,[255,255,255,0]],[1,[225,235,250,0.35]],[6,[180,205,240,0.55]],[12,[130,170,230,0.66]],[24,[85,125,215,0.74]],[48,[70,80,190,0.8]],[96,[110,60,170,0.84]],[150,[150,50,150,0.88]]],
        a:1,title:'Snow depth (estimated)',lo:0,hi:150,ticks:['0\u2033','36\u2033','72\u2033','150\u2033+'],fmt:function(v){return Math.round(v)+'\u2033';}}};
function rgba(c,a){return 'rgba('+Math.round(c[0])+','+Math.round(c[1])+','+Math.round(c[2])+','+(c.length>3?c[3]:a).toFixed(2)+')';}
function col(S,v,a){
  if(v<=S[0][0])return rgba(S[0][1],a);
  for(var i=1;i<S.length;i++){if(v<=S[i][0]){var f=(v-S[i-1][0])/(S[i][0]-S[i-1][0]),p=S[i-1][1],q=S[i][1];
    return rgba([0,1,2,3].map(function(k){var x=k<p.length?p[k]:a,y=k<q.length?q[k]:a;return x+(y-x)*f;}),a);}}
  return rgba(S[S.length-1][1],a);}
function vals(){return HL.frames[st.k][st.l];}
function lut(){   // the scene's colours: [r,g,b,alpha] every 10 m from 0 to 4,500 m
  var R=RAMPS[st.l],o=new Float32Array(451*4);
  for(var i=0;i<=450;i++){var m=/rgba\(([\d.]+),([\d.]+),([\d.]+),([\d.]+)\)/.exec(col(R.S,at(i*10),R.a));
    if(m){o[i*4]=+m[1];o[i*4+1]=+m[2];o[i*4+2]=+m[3];o[i*4+3]=+m[4];}}
  return o;}
function ramp(){var R=RAMPS[st.l],v=vals(),e=['interpolate',['linear'],['raster-value']];
  for(var i=0;i<HL.elev.length;i++)e.push(HL.elev[i],col(R.S,v[i],R.a));return e;}
function at(z){var E=HL.elev,v=vals();for(var i=1;i<E.length;i++)if(E[i]>=z)return v[i-1]+(v[i]-v[i-1])*(z-E[i-1])/(E[i]-E[i-1]);return v[v.length-1];}
var WHEN=new Intl.DateTimeFormat('en-US',{timeZone:tz,weekday:'short',day:'numeric',hour:'numeric'});
function when(t){var p={};WHEN.formatToParts(new Date(t)).forEach(function(x){p[x.type]=x.value;});return p.weekday+' '+p.day+', '+p.hour+' '+p.dayPeriod;}
var ctl=wrap.querySelector('.lyr-ctl'),leg=wrap.querySelector('.lyr-leg'),sl=wrap.querySelector('input[type=range]'),lab=wrap.querySelector('.lyr-rtime'),play=ctl.querySelector('[data-tplay]');
sl.max=HL.frames.length-1;
function legend(){
  if(st.l==='none'){if(map.wxScene){leg.innerHTML='<b>Weather</b> \u00b7 '+when(HL.frames[st.k].t)+'<div class="lyr-note">'+map.describe()+'</div>'
      +'<div class="lyr-src">Sky, cloud base and precipitation from the forecast hour; rain below the snow level, snow above.</div>';leg.hidden=false;}
    else leg.hidden=true;return;}
  var R=RAMPS[st.l],stops=R.S.filter(function(s){return s[0]>=R.lo&&s[0]<=R.hi;});
  var bar='linear-gradient(90deg,'+stops.map(function(s){return col(R.S,s[0],Math.max(R.a,0.9)).replace(/,([\d.]+)\)$/,function(m,a){return ','+Math.max(0.25,+a).toFixed(2)+')';})+' '+((s[0]-R.lo)/(R.hi-R.lo)*100).toFixed(1)+'%';}).join(',')+')';
  var pts=HL.pts.map(function(p){return p.name+' '+R.fmt(at(p.elev_ft/3.28084));}).join(' \u00b7 ');
  var sub=st.l==='snow'?'since '+when(HL.frames[0].t)+' \u2192 '+when(HL.frames[st.k].t):when(HL.frames[st.k].t);
  var stations=HL.stations||[],snowy=stations.filter(function(s){return s.depth>0;}),obs=!stations.length?'no SNOTEL stations nearby'
    :!snowy.length?'all '+stations.length+' nearby SNOTEL stations bare today'
    :'SNOTEL today: '+snowy.sort(function(a,b){return b.elev_ft-a.elev_ft;}).slice(0,3).map(function(s){return s.name+' '+Math.round(s.depth)+'\u2033 at '+s.elev_ft.toLocaleString('en-US')+'\u2032';}).join(', ');
  var note=st.l==='depth'?(HL.depthNote||'Estimated from '+obs+', plus forecast snow, minus melt and settling. No wind loading or grooming; glaciers not included.')
    :st.l==='gust'?'Exposed ridges feel this; trees and gullies less.':'';
  leg.innerHTML='<b>'+R.title+'</b> \u00b7 '+sub+'<div class="lyr-bar" style="background:'+bar+'"></div><div class="lyr-ticks">'+R.ticks.map(function(t){return '<span>'+t+'</span>';}).join('')+'</div>'
    +'<div class="lyr-note">'+pts+'</div>'+(note?'<div class="lyr-src">'+note+'</div>':'');
  leg.hidden=false;}
function apply(){
  ctl.querySelectorAll('[data-l]').forEach(function(b){b.classList.toggle('active',b.dataset.l===st.l);});
  ctl.querySelector('.lyr-time').hidden=st.l==='none'&&!map.wxScene;
  sl.value=st.k;lab.textContent=when(HL.frames[st.k].t);
  if(map.wxScene){map.set({l:st.l,k:st.k,t:HL.frames[st.k].t,fr:HL.frames[st.k],elev:HL.elev,
    lut:st.l==='none'?null:lut(),val:at,fmt:st.l==='none'?null:RAMPS[st.l].fmt});legend();return;}
  legend();
  if(!map.getLayer(lyr))return;
  map.setLayoutProperty(lyr,'visibility',st.l==='none'?'none':'visible');
  if(st.l!=='none')map.setPaintProperty(lyr,'raster-color',ramp());}
function stop(){if(timer){clearInterval(timer);timer=null;}play.textContent='\u25B6 Play';play.classList.remove('active');}
ctl.addEventListener('click',function(ev){var b=ev.target.closest('button');if(!b)return;
  if(b.dataset.tplay!==undefined){if(timer){stop();return;}play.textContent='\u275A\u275A Pause';play.classList.add('active');
    timer=setInterval(function(){st.k=(st.k+1)%HL.frames.length;apply();},450);return;}
  if(b.dataset.l){st.l=b.dataset.l;if(st.l==='none'&&!map.wxScene)stop();apply();}});
sl.addEventListener('input',function(){stop();st.k=+this.value;apply();});
// the DEM tiles as a plain raster, decoded to metres and coloured by elevation (Mapbox maps only)
if(!map.wxScene){
map.addSource(src,{type:'raster',url:'mapbox://mapbox.mapbox-terrain-dem-v1',tileSize:512});
var sym;map.getStyle().layers.some(function(l){if(l.type==='symbol'){sym=l.id;return true;}});
map.addLayer({id:lyr,type:'raster',source:src,layout:{visibility:'visible'},
  paint:{'raster-color':ramp(),'raster-color-mix':[1671168,6528,25.5,-10000],'raster-color-range':[0,4500],'raster-fade-duration':0}},sym);}
apply();
return {stop:stop};
};
"""

HOOD_LAYER_JS = "window.TerrainLayers(map,__HL__,document.getElementById('hoodmap').parentNode,'hood');"

# The Mt Hood tab's picture (owner, 2026-10-23: our own painting in place of the static Mapbox 3D map).
# tools/hood_art.py renders it once from USGS 3DEP elevation + OpenStreetMap runs/lifts into hood3d/ (copied next
# to the page): clear.jpg / flat.jpg / gold.jpg (the painting in sun, overcast and low sun, no sky), data.png
# (half-res: R,G = elevation dm, B = log distance code, 255 = sky), noise.png (R = cloud wisps / sky puffs,
# G = cloud-sea billows, B = 255 on terrain), scene.json (lift polylines with terrain visibility, the 3 points).
# HoodScene draws each forecast hour into it: sun height (gold light at sunrise/sunset, dim at night), sky cover,
# a cloud deck (the mountain hidden above the cloud base) or a cloud sea (low cloud with clear air above: the summit
# above its top), extra haze in low visibility, rain below / snow above the snow level (animated, under the cloud),
# and the TerrainLayers colours by elevation. It stands in for the Mapbox map in TerrainLayers (wxScene, set()).
HOOD_SCENE_JS = r"""
window.HoodScene=function(root,base,marks,HP){
var NS='http://www.w3.org/2000/svg',W=1600,H=1000,S=null,st=null,wx=null,out=null;
var cv=document.createElement('canvas'),ctx=cv.getContext('2d'),pc=document.createElement('canvas'),pctx=pc.getContext('2d');
cv.className='hs-cv';pc.className='hs-pc';
var svg=document.createElementNS(NS,'svg');svg.setAttribute('class','hs-svg');svg.setAttribute('preserveAspectRatio','xMidYMid slice');
var path=document.createElementNS(NS,'path');path.setAttribute('class','hs-lift');svg.appendChild(path);
var mk=document.createElement('div');mk.className='hs-marks';
var tip=document.createElement('div');tip.className='hs-tip';tip.hidden=true;
root.classList.add('hs-root');[cv,svg,pc,mk,tip].forEach(function(e){root.appendChild(e);});
function sm(a,b,x){var t=(x-a)/(b-a);t=t<0?0:t>1?1:t;return t*t*(3-2*t);}
function img(u){return new Promise(function(ok,no){var i=new Image();i.onload=function(){ok(i);};i.onerror=no;i.src=base+u;});}
function px(i,w,h){var c=document.createElement('canvas');c.width=w;c.height=h;var x=c.getContext('2d',{willReadFrequently:true});
  x.drawImage(i,0,0,w,h);return x.getImageData(0,0,w,h).data;}
// the forecast hour at each point, by Pacific date + hour
var FMT=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',year:'numeric',month:'2-digit',day:'2-digit',hour:'numeric',hourCycle:'h23'});
function key(ms){var p={};FMT.formatToParts(new Date(ms)).forEach(function(x){p[x.type]=x.value;});return p.year+'-'+p.month+'-'+p.day+' '+(+p.hour%24);}
var IDX=(HP||[]).map(function(pt){var m={};pt.hrs.forEach(function(h){var r=/(\d+)(AM|PM)/.exec(h.t);if(r)m[h.date+' '+(+r[1]%12+(r[2]==='PM'?12:0))]=h;});return m;});
function sunAlt(ms){var r=Math.PI/180,d=ms/864e5-10957.5,g=(357.529+0.98560028*d)*r,L=(280.459+0.98564736*d+1.915*Math.sin(g)+0.02*Math.sin(2*g))*r,
  e=(23.439-0.00000036*d)*r,ra=Math.atan2(Math.cos(e)*Math.sin(L),Math.cos(L)),dec=Math.asin(Math.sin(e)*Math.sin(L)),
  ha=((18.697374558+24.06570982441908*d)%24*15-121.67)*r-ra,lat=45.33*r;
  return Math.asin(Math.sin(lat)*Math.sin(dec)+Math.cos(lat)*Math.cos(dec)*Math.cos(ha))/r;}
function weather(s){
  var k=key(s.t),b=IDX[0]&&IDX[0][k],c=(IDX[2]&&IDX[2][k])||b,w={cover:0,ov:0,deck:null,sea:null,rate:0,snowM:1e9,vis:10,wind:0,alt:sunAlt(s.t)};
  if(s.fr&&s.elev){var E=s.elev,T=s.fr.temp;   // snow level: where the temperature drops to 34F going up
    for(var i=0;i<E.length;i++)if(T[i]<=34){w.snowM=i?E[i-1]+(E[i]-E[i-1])*(T[i-1]-34)/(T[i-1]-T[i]):0;break;}}
  else if(b&&b.temp<=34)w.snowM=0;
  if(c){var cover=(c.sky||0)/100,cl=(c.cl||0)/100,cm=(c.cm||0)/100,ch=(c.ch||0)/100,p=Math.max(b.p||0,c.p||0),
      cbm=c.cb!=null?Math.max(1300,c.cb/3.28084):null;
    w.cover=cover;w.ov=sm(0.55,0.95,cover);w.vis=b.vis==null?10:b.vis;w.wind=c.wind||0;
    if(p>=0.005)w.rate=Math.min(1,Math.max(0.2,p/0.06));
    if(cbm!=null&&cl>=0.4&&cm<0.3&&ch<0.6&&!w.rate){var top=cbm+450+600*cl;   // low cloud, clear above: a cloud sea
      if(top<2700){w.sea=top;w.ov=0;w.cover=ch;}else w.deck=cbm;}
    else if(cbm!=null&&cbm<3500&&(cl>=0.4||cm>=0.5||cover>=0.85))w.deck=cbm;
    if(w.rate&&w.deck==null)w.deck=cbm!=null&&cbm<3500?cbm:3000;}
  var ft=function(m){return(Math.round(m*3.28084/100)*100).toLocaleString('en-US')+'\u2032';},t=[];
  t.push(w.alt<-6?'Night':w.sea!=null?'Clear above the clouds':w.cover<0.15?'Clear':w.cover<0.5?'Partly cloudy':w.cover<0.85?'Mostly cloudy':'Overcast');
  if(w.sea!=null)t.push('cloud tops ~'+ft(w.sea));else if(w.deck!=null)t.push('cloud base ~'+ft(w.deck));
  if(w.rate)t.push(w.snowM<1400?'snow':w.snowM>3300?'rain':'rain, snow above ~'+ft(w.snowM));
  if(w.vis<5)t.push('visibility '+(w.vis<1?w.vis.toFixed(1):Math.round(w.vis))+' mi');
  w.text=t.join(' \u00b7 ');return w;}
function draw(){
  if(!S||!wx)return;
  if(!out)out=ctx.createImageData(W,H);
  var o=out.data,CL=S.clear,FL=S.flat,GD=S.gold,bw=S.bw,w=wx,lut=st.lut,ov=w.ov,alt=w.alt,cloud=S.cloud,cover=w.cover;
  // night (owner: a dark sky, but keep the mountain visible): the sky goes navy with a few stars; the terrain only
  // dims to a cool moonlit ~60-80%
  var gold=(1-ov)*sm(14,2,alt)*sm(-7,-1,alt),night=1-sm(-9,1,alt),nr=1-0.42*night,ng=1-0.36*night,nb=1-0.2*night;
  var stars=night>0.5&&cover<0.6?(1-cover/0.6)*night:0;
  var T0=[115+(158-115)*ov,161+(166-161)*ov,217+(179-217)*ov],H0=[237+(199-237)*ov,227+(204-227)*ov,214+(212-214)*ov];
  if(gold){H0=[H0[0]+(250-H0[0])*gold,H0[1]+(199-H0[1])*gold,H0[2]+(153-H0[2])*gold];}
  var kx=Math.max(0,1.6/Math.max(150,w.vis*1609)-S.j.haze),hz=S.hz;for(var c=0;c<256;c++)hz[c]=kx&&c<255?1-Math.exp(-S.dist[c]*kx):0;
  var hr=204+(194-204)*ov,hg=217+(199-217)*ov,hb=230+(207-230)*ov;
  var dk=w.deck,dkA=lut?0.35:1,sea=w.sea,seaA=lut?0.5:1,puffs=cover>0.05&&ov<0.95;
  for(var y=0;y<H;y++){
    var tt=sm(0,0.55,y/H),sr=T0[0]+(H0[0]-T0[0])*tt,sg=T0[1]+(H0[1]-T0[1])*tt,sb=T0[2]+(H0[2]-T0[2])*tt,row=(y>>1)*bw;
    if(night){sr+=(10+24*tt+(30-10)*ov*0.4-sr)*night;sg+=(14+30*tt+(34-14)*ov*0.4-sg)*night;sb+=(30+44*tt+(46-30)*ov*0.4-sb)*night;}
    for(var x=0;x<W;x++){
      var i=(y*W+x)*4,bi=row+(x>>1),r,g,b,a;
      if(!S.hit[bi]){r=sr;g=sg;b=sb;
        if(puffs){var n=S.wisp[bi];a=sm(1-cover*0.9,1.05-cover*0.6,n)*(1-ov);
          if(a>0){var sh=(0.88+0.12*sm(0.4,0.9,n))*250*(1-0.72*night),pr=sh,pg=sh-(sh-195)*gold*0.75,pb=sh-(sh-170)*gold*0.75;
            r+=(pr-r)*a;g+=(pg-g)*a;b+=(pb-b)*a;}}
        if(stars&&((bi*2654435761)>>>0)%1000<2&&y<H*0.5){var sv=(120+((bi*40503)>>>0)%110)*stars;r+=sv;g+=sv;b+=sv;}
        cloud[bi]=0;o[i]=r;o[i+1]=g;o[i+2]=b;o[i+3]=255;continue;}
      r=CL[i]+(FL[i]-CL[i])*ov;g=CL[i+1]+(FL[i+1]-CL[i+1])*ov;b=CL[i+2]+(FL[i+2]-CL[i+2])*ov;
      if(gold){r+=(GD[i]-r)*gold;g+=(GD[i+1]-g)*gold;b+=(GD[i+2]-b)*gold;}
      var e=S.elev[bi];
      if(lut){var li=(e/10|0)*4;a=lut[li+3];if(a>0){var f=0.45+0.75*(r+g+b)/765;r+=(lut[li]*f-r)*a;g+=(lut[li+1]*f-g)*a;b+=(lut[li+2]*f-b)*a;}}
      if(kx){a=hz[S.dc[bi]];r+=(hr-r)*a;g+=(hg-g)*a;b+=(hb-b)*a;}
      var ca=0;
      if(dk!=null){var wi=S.wisp[bi];a=sm(dk-40,dk+260,e+(wi-0.5)*220);
        if(a>0){ca=a;a*=dkA;var m=0.93+0.12*wi;r+=(sr*m-r)*a;g+=(sg*m-g)*a;b+=(sb*m-b)*a;}}
      if(sea!=null){var bl=S.bill[bi];a=sm(sea+40,sea-140,e+(bl-0.5)*180);
        if(a>0){ca=Math.max(ca,a);a*=seaA;var L=(0.8+0.22*sm(0.3,0.8,bl))*248;r+=(L-r)*a;g+=(L-g)*a;b+=(L*1.01-b)*a;}}
      cloud[bi]=ca;o[i]=r*nr;o[i+1]=g*ng;o[i+2]=b*nb;o[i+3]=255;}}
  ctx.putImageData(out,0,0);
  var d='';S.j.lifts.forEach(function(L){var on=false;L.pts.forEach(function(q){
    var v=q[2]&&q[0]>=0&&q[0]<W&&q[1]>=0&&q[1]<H&&cloud[((q[1]/2)|0)*bw+((q[0]/2)|0)]<0.5;
    if(v){d+=(on?'L':'M')+q[0]+' '+q[1];on=true;}else on=false;});});
  path.setAttribute('d',d);path.style.opacity=(0.85-0.3*night).toFixed(2);
  precip();}
// rain / snow: particles on a half-resolution canvas, shown only where the ground is under the cloud and not hidden
var parts=[],raf=0,seen=true,still=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
function precip(){
  if(!S||!wx||!wx.rate){pctx.clearRect(0,0,pc.width,pc.height);return;}
  var n=Math.round(1100*Math.pow(wx.rate,1.2));
  while(parts.length<n)parts.push({x:Math.random()*pc.width,y:Math.random()*pc.height,v:0.6+Math.random()*0.8});
  parts.length=n;if(!raf)raf=requestAnimationFrame(tick);}
function tick(){
  raf=0;if(!S||!wx||!wx.rate)return;
  var bw=S.bw,bh=S.bh,sl=Math.min(0.6,wx.wind/40),deck=wx.deck==null?1e9:wx.deck;
  pctx.clearRect(0,0,bw,bh);pctx.lineCap='round';
  for(var j=0;j<parts.length;j++){var p=parts[j],ix=p.x|0,iy=p.y|0;
    var ok=ix>=0&&ix<bw&&iy>=0&&iy<bh,bi=iy*bw+ix,e=ok?S.elev[bi]:0,dc=ok?S.dc[bi]:255;
    var near=dc<255?Math.min(1.6,Math.max(0.45,3500/S.dist[dc])):1,rain=e<wx.snowM;
    if(ok&&S.hit[bi]&&S.cloud[bi]<0.5&&e<deck){
      if(rain){pctx.strokeStyle='rgba(225,236,242,'+(0.75*Math.min(1,near)).toFixed(2)+')';pctx.lineWidth=near>1?1.6:1.1;
        pctx.beginPath();pctx.moveTo(p.x,p.y);pctx.lineTo(p.x-sl*15*near,p.y+15*near);pctx.stroke();}
      else{pctx.fillStyle='rgba(255,255,255,'+(0.9*Math.min(1,near)).toFixed(2)+')';pctx.beginPath();pctx.arc(p.x,p.y,1.7*near,0,6.283);pctx.fill();}}
    var sp=rain?7*p.v*near:1.1*p.v*near;p.y+=sp;p.x-=sl*sp*(rain?1:0.6)+(rain?0:Math.sin((p.y+j)*0.05)*0.3);
    if(p.y>bh||p.x<-20){p.y=-5;p.x=Math.random()*(bw+40);}}
  if(!still&&seen)raf=requestAnimationFrame(tick);}
if(window.IntersectionObserver)new IntersectionObserver(function(es){seen=es[0].isIntersecting;if(seen&&!raf)precip();}).observe(root);
// the points: the same pins as before, placed over the picture (object-fit: cover maths)
var pins=[];
function layout(){if(!S)return;var R=root.getBoundingClientRect(),k=Math.max(R.width/W,R.height/H),ox=(R.width-W*k)/2,oy=(R.height-H*k)/2;
  pins.forEach(function(el,i){var q=S.j.points[i],x=ox+q.x*k;el.style.left=x+'px';el.style.top=(oy+q.y*k)+'px';
    el.classList.toggle('hs-flip',x+el.offsetWidth-9>R.width-4);});   // keep a pin inside the picture: open it leftwards
  S.k=k;S.ox=ox;S.oy=oy;}
function mkPins(){
  var tc=function(t){if(t>=70)return'#FAA21B';if(t>=50)return'#6BBF68';if(t>=35)return'#4FB1BE';return'#368994';};
  (marks||[]).forEach(function(m,i){if(!S.j.points[i])return;
    var vis=m.vis_mi===null?'--':(m.vis_mi>=10?'10+':m.vis_mi.toFixed(1)+'mi'),fl=Math.round(m.hi);
    var pin=document.createElement('div');pin.className='hs-pin';
    pin.innerHTML='<div class="ski-marker'+(i===0?' active':'')+'" style="border-left-color:'+m.color+'"><div class="sm-name">'+m.icon+' '+m.name+'</div>'
      +'<div class="sm-row"><span class="sm-fl" style="background:'+tc(fl)+'">'+fl+'\u00b0</span>'
      +'<span class="sm-wind">\uD83C\uDF2C'+Math.round(m.wind)+'('+Math.round(m.gust)+')</span><span class="sm-vis">\uD83D\uDC41'+vis+'</span></div></div>'
      +'<i class="hs-dot" style="border-color:'+m.color+'"></i>';
    pin.addEventListener('click',function(){if(window.hoodPick)window.hoodPick(i);});
    mk.appendChild(pin);pins.push(pin);});}
// hover / tap: the height there, and the layer's value
function hover(ev){if(!S||!S.k||!st){return;}var R=root.getBoundingClientRect(),cx=ev.clientX-R.left,cy=ev.clientY-R.top,
    x=(cx-S.ox)/S.k,y=(cy-S.oy)/S.k,bi=((y/2)|0)*S.bw+((x/2)|0);
  if(ev.target.closest&&ev.target.closest('.hs-pin,.lyr-ctl,.lyr-leg')||x<0||y<0||x>=W||y>=H||!S.hit[bi]){tip.hidden=true;return;}
  var e=S.elev[bi],t=(Math.round(e*3.28084/10)*10).toLocaleString('en-US')+'\u2032';
  if(st.lut&&st.val)t+=' \u00b7 '+st.fmt(st.val(e));else if(wx&&wx.rate&&S.cloud[bi]<0.5)t+=' \u00b7 '+(e<wx.snowM?'rain':'snow');
  if(S.cloud[bi]>=0.5)t+=' \u00b7 in cloud';
  tip.textContent=t;tip.hidden=false;tip.style.left=Math.min(cx+12,R.width-tip.offsetWidth-4)+'px';tip.style.top=Math.max(4,cy-30)+'px';}
root.addEventListener('mousemove',hover);root.addEventListener('mouseleave',function(){tip.hidden=true;});
root.addEventListener('pointerdown',function(ev){if(ev.pointerType!=='mouse')hover(ev);});
if(window.ResizeObserver)new ResizeObserver(layout).observe(root);else window.addEventListener('resize',layout);
var api={wxScene:true,set:function(s){st=s;wx=weather(s);draw();},describe:function(){return wx?wx.text:'';},
  force:function(o){if(st){wx=Object.assign(weather(st),o);draw();}}};   // console testing: HOOD_SCENE.force({deck:1980,rate:.8})
Promise.all([img('clear.jpg'),img('flat.jpg'),img('gold.jpg'),img('data.png'),img('noise.png'),
             fetch(base+'scene.json').then(function(r){return r.json();})]).then(function(a){
  var j=a[5];W=j.w;H=j.h;cv.width=W;cv.height=H;pc.width=j.bw;pc.height=j.bh;svg.setAttribute('viewBox','0 0 '+W+' '+H);
  var bw=j.bw,bh=j.bh,n=bw*bh,d=px(a[3],bw,bh),q=px(a[4],bw,bh);
  S={j:j,bw:bw,bh:bh,clear:px(a[0],W,H),flat:px(a[1],W,H),gold:px(a[2],W,H),elev:new Float32Array(n),dc:new Uint8Array(n),
     wisp:new Float32Array(n),bill:new Float32Array(n),hit:new Uint8Array(n),cloud:new Float32Array(n),dist:new Float32Array(256),hz:new Float32Array(256)};
  for(var i=0;i<n;i++){S.elev[i]=(d[i*4]*256+d[i*4+1])/10;S.dc[i]=d[i*4+2];S.wisp[i]=q[i*4]/255;S.bill[i]=q[i*4+1]/255;S.hit[i]=q[i*4+2]>127?1:0;}
  for(var c=0;c<255;c++)S.dist[c]=j.dlo*Math.pow(j.dhi/j.dlo,c/254);
  mkPins();layout();if(!st)api.set({l:'none',k:0,t:Date.now()});else draw();
}).catch(function(e){root.classList.add('hs-fail');console.error('Mt Hood picture',e);});
return api;};
"""




def build_ski_page():
    url = "https://api.open-meteo.com/v1/forecast"
    point_tables = []
    summary_cards = []
    map_points = []
    blue_today_entries = []
    blue_elev_ft = 0
    local_tz = "America/Los_Angeles"
    pred = {}   # (no predictability badges any more, owner 2026-10-09)
    nws_pts = [nws.point(p["lat"], p["lon"]) for p in SKI_POINTS]   # the base forecast, per point's grid box
    qpf = [merge_qpf(n, b) for n, b in zip(nws_pts, blended_qpf(SKI_POINTS, 10))]
    # the same forecast-by-elevation as the Trails tab and the Map: moves temperature and wind to
    # each point's real elevation, and colours the map's terrain layers
    profile = elevation_profile(SKI_POINTS, qpf, days=7, nws_pts=nws_pts, frame_hours=tuple(range(24)))   # hourly layers
    layers = hood_layers(profile)
    h24_all = []
    hrs_all = []   # every forecast hour per lift (with its date), for a clicked day in the charts
    snow_sums = []

    for pi, pt in enumerate(SKI_POINTS):
        lat, lon = pt["lat"], pt["lon"]
        pe = requests.get(
            "https://api.open-meteo.com/v1/elevation",
            params={"latitude": lat, "longitude": lon}
        ).json().get("elevation", [None])[0]
        ev = {"elevation": pe} if pe is not None else {}

        base = requests.get(
            url,
            params={
                "latitude": lat, "longitude": lon,
                "hourly": [
                    "temperature_2m", "dew_point_2m", "cloud_cover", "cloud_cover_low",
                    "cloud_cover_mid", "cloud_cover_high", "cloud_base", "wind_speed_10m",
                    "wind_gusts_10m", "precipitation", "snowfall"
                ],
                "temperature_unit": "fahrenheit", "precipitation_unit": "inch",
                "wind_speed_unit": "mph", "timezone": "auto", "forecast_days": 11,
                "models": "ecmwf_ifs", **ev
            }
        ).json()
        h = base["hourly"]
        local_tz = base.get("timezone", local_tz)
        now = datetime.now(ZoneInfo(local_tz)).replace(tzinfo=None)
        n = len(h["time"])
        elev_ft = base.get("elevation", 0) * 3.28084

        extra = requests.get(
            url,
            params={
                "latitude": lat, "longitude": lon,
                "hourly": ["visibility", "snow_depth", "precipitation_probability", *CLOUD_LAYERS],
                "timezone": "auto", "forecast_days": 11, **ev
            }
        ).json().get("hourly", {})
        h["visibility"] = extra.get("visibility", [None] * n)
        h["snow_depth"] = extra.get("snow_depth", [0] * n)
        h["precipitation_probability"] = extra.get("precipitation_probability", [0] * n)
        alt = alt_layers(extra)

        tr = requests.get(
            url,
            params={
                "latitude": lat, "longitude": lon,
                "hourly": ["temperature_2m", "dew_point_2m"],
                "temperature_unit": "fahrenheit", "timezone": "auto", "forecast_days": 11, **ev
            }
        ).json().get("hourly", {})
        if "temperature_2m" in tr and len(tr["temperature_2m"]) == n:
            h["temperature_2m"] = tr["temperature_2m"]
            h["dew_point_2m"] = tr["dew_point_2m"]

        hr = requests.get(
            url,
            params={
                "latitude": lat, "longitude": lon,
                "hourly": [
                    "temperature_2m", "dew_point_2m", "cloud_cover", "cloud_cover_low",
                    "cloud_cover_mid", "cloud_cover_high", "cloud_base", "visibility",
                    "wind_speed_10m", "wind_gusts_10m", "precipitation", "snowfall",
                    "snow_depth", "precipitation_probability"
                ],
                "temperature_unit": "fahrenheit", "precipitation_unit": "inch",
                "wind_speed_unit": "mph", "timezone": "auto", "forecast_days": 2,
                "models": "gfs_hrrr", **ev
            }
        ).json().get("hourly", {})
        hrrr_idx = {t: i for i, t in enumerate(hr.get("time", []))}
        today_key = now.strftime("%Y-%m-%d")
        for i, t in enumerate(h["time"]):
            if t.startswith(today_key) and t in hrrr_idx:
                j = hrrr_idx[t]
                for k in [
                    "temperature_2m", "dew_point_2m", "cloud_cover", "cloud_cover_low",
                    "cloud_cover_mid", "cloud_cover_high", "cloud_base", "visibility",
                    "wind_speed_10m", "wind_gusts_10m", "precipitation", "snowfall",
                    "snow_depth", "precipitation_probability"
                ]:
                    if k in hr and j < len(hr[k]) and hr[k][j] is not None:
                        h[k][i] = hr[k][j]

        nbm_overlay(h, lat, lon, ev, 10)
        for i, t in enumerate(h["time"]):  # our blend: the fallback where the NWS has no hours
            if qpf[pi].get(t) is not None:
                h["precipitation"][i] = qpf[pi][t]
        nw = nws_pts[pi]   # the NWS forecast is the base, moved to this point's elevation
        if nw:
            tsh = (profile or {}).get("_wp_tshift", [{}] * len(SKI_POINTS))[pi]
            std = region.STD_LAPSE_F_PER_M * ((nw["elev_m"] or 0) - (pe or 0))
            nws_overlay(h, nw, lambda t, tsh=tsh, std=std: tsh.get(t, std))
        harmonize_clouds(h, alt)
        if profile and profile.get("_wp_gust"):
            # exposed-ridge wind, as on the Trails tab: the stronger of the surface model and the free air
            pw, pg = profile["_wp_wind"][pi], profile["_wp_gust"][pi]
            for i, t in enumerate(h["time"]):
                if pg.get(t) is not None:
                    h["wind_gusts_10m"][i] = max(h["wind_gusts_10m"][i] or 0, pg[t])
                if pw.get(t) is not None:
                    h["wind_speed_10m"][i] = max(h["wind_speed_10m"][i] or 0, pw[t])

        entries = []
        allh = []   # every hour from now on, for the charts (the next 24, or a clicked day)
        prev_date = None
        day_num = 0
        acc_p = acc_s = 0
        for i, t in enumerate(h["time"]):
            dt = datetime.strptime(t, "%Y-%m-%dT%H:%M")
            dk = dt.strftime("%Y-%m-%d")
            if dk != prev_date:
                day_num += 1
                prev_date = dk
            # rain/snow accumulate over every hour a column covers (3 h after today)
            p_h = h.get("precipitation", [0] * n)[i] or 0
            t_h, d_h = h["temperature_2m"][i], h["dew_point_2m"][i]
            s_h, f_h = new_snow_in(p_h, t_h, rh_from_dew(t_h, d_h) if t_h is not None and d_h is not None else None)
            if day_num == 1:
                if dt < now.replace(minute=0, second=0, microsecond=0):
                    acc_p = acc_s = 0
                    continue
            acc_p += p_h
            acc_s += s_h
            if day_num <= 10:   # the chart panel's hours (the table's 10 days)
                ty = "" if p_h < 0.005 else ("snow" if f_h >= 0.8 else "mix" if f_h > 0.2 else "rain")
                vm = meters_to_miles(h.get("visibility", [None] * n)[i])
                allh.append({"t": dt.strftime("%a %I%p").replace(" 0", " "), "date": dk, "temp": round(t_h or 0),
                               "feels": round(feels_like(t_h, h["wind_speed_10m"][i], d_h) or t_h or 0),
                               "wind": round(h["wind_speed_10m"][i] or 0), "gust": round(h["wind_gusts_10m"][i] or 0),
                               "sky": round(h["cloud_cover"][i] or 0), "p": round(p_h, 3), "s": round(s_h, 2), "ty": ty,
                               "vis": None if vm is None else round(vm, 2),
                               "cl": round(h["cloud_cover_low"][i] or 0), "cm": round(h["cloud_cover_mid"][i] or 0),
                               "ch": round(h["cloud_cover_high"][i] or 0)})
                bft = _base_ft(cloud_base_display(h["cloud_base"][i], h["cloud_cover_low"][i], h["cloud_cover_mid"][i],
                                                  h["cloud_cover_high"][i], h["cloud_cover"][i], t_h, d_h,
                                                  h.get("visibility", [None] * n)[i], elev_ft), pe)
                allh[-1]["cb"] = None if bft is None else bft * 100
            if day_num != 1 and (dt.hour - 2) % 3 != 0:
                continue
            vis_m = h.get("visibility", [None] * n)[i]
            vis_mi = meters_to_miles(vis_m)
            depth_in = layer_depth(layers, pe, dt) if layers else meters_to_inches((h.get("snow_depth", [0] * n)[i] or 0))
            precip_in, snow_in = acc_p, acc_s
            acc_p = acc_s = 0
            entries.append({
                "time": dt.strftime("%I%p").lstrip("0").lower(),
                "date_lbl": day_label(dt),
                "date_key": dk,
                "day_num": day_num,
                "temp": h["temperature_2m"][i],
                "clouds": h["cloud_cover"][i],
                "wind": h["wind_speed_10m"][i],
                "gust": h["wind_gusts_10m"][i],
                "precip": h["precipitation_probability"][i],
                "precip_in": precip_in,
                "snow_in": snow_in,
                "snow_depth_in": depth_in,
                "vis_mi": vis_mi,
                "cb": cloud_base_display(
                    h["cloud_base"][i], h["cloud_cover_low"][i], h["cloud_cover_mid"][i],
                    h["cloud_cover_high"][i], h["cloud_cover"][i], h["temperature_2m"][i],
                    h["dew_point_2m"][i], vis_m, elev_ft
                )
            })

        next24 = allh[:24]
        hrs_all.append(allh)
        today = [e for e in entries if entries and e["day_num"] == entries[0]["day_num"]]   # the first day with hours ahead
        h24_all.append(next24)
        if pt["name"] == "Top of Blue":
            blue_today_entries = next24
            blue_elev_ft = elev_ft
        cur = today[0] if today else entries[0]
        min_vis = min((e["vis_mi"] for e in today if e["vis_mi"] is not None), default=None)
        max_depth = max((e["snow_depth_in"] for e in today), default=0)
        new_snow = sum(e["snow_in"] for e in today)
        summary = {
            "name": pt["name"],
            "lat": lat, "lon": lon, "color": pt["color"],
            "hi": max(e["temp"] for e in today) if today else cur["temp"],
            "lo": min(e["temp"] for e in today) if today else cur["temp"],
            "wind": max(e["wind"] for e in today) if today else cur["wind"],
            "gust": max(e["gust"] for e in today) if today else cur["gust"],
            "precip": max(e["precip"] for e in today) if today else cur["precip"],
            "vis_mi": min_vis,
            "snow_depth_in": max_depth,
            "new_snow_in": new_snow,
            "icon": condition_icon(today or [cur]),
            "elev_ft": elev_ft,
            "base": cur["cb"],
            "feels_like": min((wind_chill_f(e["temp"], e["wind"]) for e in today), default=cur["temp"]),
        }
        map_points.append(summary)
        print(f"{summary['name']}: {summary['hi']:.0f}/{summary['lo']:.0f}F wind {summary['wind']:.0f}mph vis {fmt_vis(summary['vis_mi'])} depth {fmt_depth(summary['snow_depth_in'])}")

        summary_cards.append(
            '<div class="ski-card">'
            + f'<div class="ski-card-title"><span class="ski-icon">{summary["icon"]}</span>{html.escape(summary["name"])}</div>'
            + f'<div class="ski-card-sub">{summary["elev_ft"]:.0f}\u2032 MSL &nbsp; {lat:.4f}, {lon:.4f}</div>'
            + '<div class="ski-stat-grid">'
            + f'<div class="ski-stat"><div class="lbl">Temp</div><div class="val"><span class="temp-pill" style="background:{temp_bg(summary["hi"])}">{summary["hi"]:.0f}\u00b0</span> <span class="temp-pill low" style="background:{temp_bg(summary["lo"])}">{summary["lo"]:.0f}\u00b0</span></div></div>'
            + f'<div class="ski-stat"><div class="lbl">Wind</div><div class="val"><span style="color:{wind_color(summary["wind"])}">{summary["wind"]:.0f}</span><span class="gust">({summary["gust"]:.0f})</span> mph</div></div>'
            + f'<div class="ski-stat"><div class="lbl">Visibility</div><div class="val"><span class="vis-pill" style="color:{vis_color(summary["vis_mi"])}">{fmt_vis(summary["vis_mi"])}</span></div></div>'
            + f'<div class="ski-stat"><div class="lbl">Snow depth</div><div class="val">{fmt_depth(summary["snow_depth_in"])}</div></div>'
            + f'<div class="ski-stat"><div class="lbl">New snow</div><div class="val">{fmt_depth(summary["new_snow_in"])}</div></div>'
            + f'<div class="ski-stat"><div class="lbl">Chance</div><div class="val">{summary["precip"]}%</div></div>'
            + '</div></div>'
        )

        days = OrderedDict()
        for e in entries:
            days.setdefault(e["date_lbl"], {"entries": [], "day_num": e["day_num"]})["entries"].append(e)

        # the snow summary: estimated snow for the past 15 days and last 24 h, then the forecast's
        snow_sums.append(snow_summary_html(pi, lat, lon, ev, now, entries))

        # shared scales across the 10 days, so bars compare day to day
        ten = [d["entries"] for d in list(days.values())[:10]]
        t_lo = min(e["temp"] for ents in ten for e in ents) - 2
        t_hi = max(e["temp"] for ents in ten for e in ents) + 2

        rows = {"time": "", "snow": "", "temp": "", "wind": "", "vis": "", "chance": "", "base": ""}
        for di, (dk, dinfo) in enumerate(days.items()):
            if di >= 10:   # the 11th day only feeds the snow summary
                break
            ents = dinfo["entries"]
            nc = len(ents)
            hi2, lo2 = max(e["temp"] for e in ents), min(e["temp"] for e in ents)
            mw, mg = max(e["wind"] for e in ents), max(e["gust"] for e in ents)
            mv = min((e["vis_mi"] for e in ents if e["vis_mi"] is not None), default=None)
            sn = sum(e["snow_in"] for e in ents)
            mp = max(e["precip"] for e in ents)
            NEWS.setdefault("hood", {}).setdefault(pt["name"], []).append(
                {"d": ents[0]["date_key"], "snow": round(sn, 2), "hi": round(hi2), "lo": round(lo2), "gust": round(mg), "pop": round(mp or 0)})
            bases = [e["cb"] for e in ents if e["cb"] not in ("Clear", "Few", "Scattered", "Cloudy", "--")]
            cb = bases[0] if len(set(bases)) <= 1 and bases else ("Clear" if not bases else f'{bases[0]}–{bases[-1]}')
            ci = condition_icon(ents)
            dd = datetime.strptime(ents[0]["date_key"], "%Y-%m-%d")
            tt = ' <span class="tt">TODAY</span>' if di == 0 else ''
            wk = ' wkd' if dd.weekday() >= 5 else ''
            d_hide = 'display:none;'
            s_cls, d_cls = f'd{di} dsum{wk}', f'd{di} ddet'
            oc = f'onclick="wxDay(\'hood\',{di})" title="Show this day in the charts"'
            td = f'<td class="{s_cls}" data-d="{di}" {oc}>'
            rows["time"] += (td + f'<div class="dh"><b>{dd:%a}</b> <span>{dd.day}</span>{tt}</div>'
                             f'<div class="ds-ci">{ci}</div></td>')
            # new snow: the day's total (the snow summary below charts it)
            rows["snow"] += td + (f'<span class="snow-day">{sn:.1f}\u2033</span>' if 0.05 <= sn < 10
                                  else f'<span class="snow-day">{sn:.0f}\u2033</span>' if sn >= 10
                                  else '<span class="snow-none">0</span>') + '</td>'
            # temperature: the day's high-low range on the 10-day scale
            top = (t_hi - hi2) / (t_hi - t_lo) * 100
            bot = (lo2 - t_lo) / (t_hi - t_lo) * 100
            rows["temp"] += (td + f'<div class="trange"><span class="th">{hi2:.0f}°</span><div class="tr-track">'
                             f'<i style="top:{top:.0f}%;bottom:{bot:.0f}%;background:linear-gradient({temp_bg(hi2)},{temp_bg(lo2)})"></i></div>'
                             f'<span class="tl2">{lo2:.0f}°</span></div></td>')
            rows["wind"] += td + f'<span class="wv" style="color:{wind_color(mw)}">{mw:.0f}</span><span class="gust">g{mg:.0f}</span></td>'
            rows["vis"] += td + f'<span class="vis-pill" style="color:{vis_color(mv)}">{fmt_vis(mv)}</span></td>'
            rows["chance"] += td + f'{precip_icon(mp)} {mp}%</td>'
            rows["base"] += td + f'{html.escape(cb)}</td>'
            # (no 3-hourly columns any more: a clicked day shows its hours in the charts, as on Cities)

        actual_rows = ""
        for key, label in [
            ("time", ""),
            ("snow", ri("flake") + 'New snow'),
            ("temp", ri("temp") + 'High / low'),
            ("wind", ri("wind") + 'Wind, gust'),
            ("vis", ri("eye") + 'Visibility'),
            ("chance", ri("chance") + 'Chance')
        ]:
            actual_rows += f'<tr class="r-{key}"><th>{label}</th>{rows[key]}</tr>\n'

        point_tables.append(
            f'<div class="ski-section">'
            f'<div class="wp-header"><span class="wp-dot" style="background:{pt["color"]}"></span><span class="wp-name">{html.escape(pt["name"])}</span><span class="wp-meta">{elev_ft:,.0f}\u2032 MSL \u00b7 {lat:.4f}, {lon:.4f}</span></div>'
            f'<div class="scroll-wrap"><table class="ski-tbl">{actual_rows}</table></div>'
            f'</div>'
        )

    markers_json = json.dumps(map_points)
    lifts_json = json.dumps({
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": l["name"], "color": l["color"], "dashed": l["dashed"]},
                "geometry": {"type": "LineString", "coordinates": l["coords"]}
            }
            for l in LIFT_LINES
        ]
    })

    ski_css = """
    * { box-sizing:border-box; }
    body { font-family:'Helvetica Neue',Arial,sans-serif; margin:0; padding:14px; background:var(--page); color:var(--ink); }
    .ski-card { background:var(--card); border-radius:10px; padding:12px 14px; box-shadow:0 1px 4px rgba(0,0,0,0.08); }
    .ski-card-title { font-size:15px; font-weight:700; display:flex; align-items:center; gap:6px; }
    .ski-card-sub { margin-top:4px; color:var(--mut2); font-size:11px; }
    .ski-card-sub a { color:var(--mut2); }
    .ski-card-placeholder { border:2px dashed var(--line); box-shadow:none; background:transparent; display:flex; flex-direction:column; align-items:center; justify-content:center; min-height:150px; }
    .ski-card-placeholder .ski-card-title { color:var(--faint); font-size:14px; }
    .ski-card-placeholder .ski-card-sub { color:var(--faint); }
    .gorge-card, .report-card { overflow-y:auto; max-height:300px; }
    .gorge-body p, .report-body { margin:6px 0 0; font-size:12px; line-height:1.55; color:var(--ink); }
    .hood-word { margin:28px 0; }
    .hood-row1 { display:grid; grid-template-columns:minmax(0,3fr) minmax(0,2fr); gap:14px; align-items:start; margin-bottom:24px; }
    .hood-row1 .gorge-card { max-height:560px; }
    .hood-row1 .ski-card-placeholder { min-height:220px; height:100%; }
    .hood-fc-head { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; margin-bottom:6px; }
    .hood-fc-head .sec-h { margin:0; }
    .hood-pick { margin-top:0 !important; }
    .hood-fc .ski-section { margin-bottom:0; }
    .hood-fc .wp-header { margin:0 0 4px 2px; }
    .hood-sum { margin-bottom:28px; }
    .hood-sfyi { margin-bottom:28px; }
    .ss-wrap { overflow-x:auto; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:14px 16px 10px; }
    .ss-grid { display:grid; grid-template-rows:auto auto auto; column-gap:4px; min-width:600px; }
    .ss-grp { grid-row:1 / span 2; text-align:center; padding:0 2px 8px; }
    .ss-lbl { font-size:11px; font-weight:600; color:var(--mut); letter-spacing:.02em; white-space:nowrap; }
    .ss-tot { position:relative; margin-top:6px; }
    .ss-tot::before { content:""; position:absolute; left:0; right:0; top:50%; border-top:1.5px solid var(--line); }
    .ss-tot span { position:relative; padding:0 8px; background:var(--card); font-size:18px; font-weight:800; color:var(--ink); font-variant-numeric:tabular-nums; }
    .ss-day { grid-row:3; text-align:center; font-variant-numeric:tabular-nums; padding-top:2px; }
    .ss-bar { display:flex; flex-direction:column; align-items:center; justify-content:flex-end; height:74px; border-bottom:1.5px solid var(--line); }
    .ss-bar b { font-size:12px; font-weight:800; color:var(--ink); margin-bottom:3px; }
    .ss-bar em { display:block; width:62%; max-width:18px; border-radius:3px 3px 0 0; background:#7A5A99; }
    .ss-past .ss-bar em { background:#A9A3E8; }
    .ss-zero .ss-bar b { color:var(--zero); font-weight:500; }
    .ss-day i { display:block; font-style:normal; font-size:10.5px; line-height:1.3; color:var(--faint); margin-top:4px; }
    .ss-day.ss-wk i { color:var(--ink); font-weight:700; }
    .ss-now { display:flex; flex-direction:column; align-items:center; justify-content:center; gap:4px; margin:0 6px; padding:10px 8px; border-radius:10px; background:var(--soft); text-align:center; }
    .ss-big { font-size:40px; font-weight:800; line-height:1; color:var(--ink); font-variant-numeric:tabular-nums; }
    .ss-when { font-size:11px; color:var(--mut); line-height:1.4; }
    .ss-when span { color:var(--mut2); }
    .ss-foot { margin-top:6px; font-size:11px; color:var(--faint); }
    .ss-key { display:inline-block; width:9px; height:9px; border-radius:2px; background:#7A5A99; margin-right:5px; vertical-align:-1px; }
    .ss-key.ss-key-p { background:#A9A3E8; }
    .sec-h { margin:0 0 10px; font-size:15px; font-weight:700; color:var(--ink); }
    .temp-pill { border-radius:5px; color:#fff; font-size:12px; font-weight:700; padding:2px 5px; display:inline-block; }
    .temp-pill.low { opacity:.7; }
    .gust { font-size:10.5px; color:var(--mut2); margin-left:3px; }
    .vis-pill { font-size:11px; font-weight:500; display:inline-block; }
    #hoodmap { width:100%; height:600px; border-radius:8px; }
    .hs-root { position:relative; overflow:hidden; background:#C9D3DE; }
    .hs-root .hs-cv, .hs-root .hs-pc, .hs-root .hs-svg { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; display:block; }
    .hs-pc, .hs-svg { pointer-events:none; }
    .hs-lift { fill:none; stroke:#141A20; stroke-width:1.6; vector-effect:non-scaling-stroke; stroke-linejoin:round; }
    .hs-marks { position:absolute; inset:0; pointer-events:none; }
    .hs-pin { position:absolute; pointer-events:auto; display:flex; flex-direction:column; align-items:flex-start; gap:3px;
      transform:translate(-9px, calc(-100% + 9px)); cursor:pointer; }
    .hs-pin.hs-flip { transform:translate(calc(-100% + 9px), calc(-100% + 9px)); align-items:flex-end; }
    .hs-pin.hs-flip .hs-dot { margin:0 3px 0 0; }
    @media (max-width:760px) { .hs-pin .sm-wind, .hs-pin .sm-vis { display:none; } .hs-pin .ski-marker { padding:3px 7px; } .hs-pin .sm-name { font-size:12.5px; } }
    .hs-dot { width:13px; height:13px; border-radius:50%; background:#fff; border:3px solid; box-sizing:border-box; margin-left:3px; box-shadow:0 1px 3px rgba(0,0,0,.35); }
    .hs-tip { position:absolute; z-index:3; pointer-events:none; padding:3px 8px; border-radius:6px; background:var(--solid); color:var(--solid-ink);
      font-size:12px; font-weight:600; white-space:nowrap; }
    .hs-fail::after { content:"The Mt Hood picture did not load"; position:absolute; inset:0; display:grid; place-items:center; color:var(--mut); font-size:13px; }
    /* The Christomer: the thumbnail as a poster, Mt Hood + current weather over it */
    .yt-wrap { flex:1; min-width:0; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:12px; }
    .yt-h { font-size:15px; font-weight:700; color:var(--ink); margin-bottom:8px; }
    .yt-card { position:relative; display:flex; align-items:flex-end; min-height:220px; padding:20px 18px 18px; border-radius:8px; overflow:hidden; color:#fff; text-decoration:none;
      background:radial-gradient(120% 90% at 20% 0%, #3E5578 0%, #243249 45%, #141B28 100%); }
    .yt-card.day { background:radial-gradient(120% 90% at 20% 0%, #8DB8DD 0%, #5A86B2 45%, #2E4766 100%); }
    .yt-card:focus-visible { outline:2px solid var(--acc); outline-offset:2px; }
    /* a faint far ridge along the bottom, for depth */
    .yt-ridge { position:absolute; left:0; right:0; bottom:0; height:38%; background:rgba(8,12,20,.35);
      clip-path:polygon(0 60%,12% 38%,22% 52%,35% 22%,46% 45%,58% 30%,70% 50%,83% 26%,100% 48%,100% 100%,0 100%); }
    .yt-play { position:absolute; top:14px; right:14px; width:42px; height:42px; border-radius:50%; background:rgba(255,255,255,.14); box-shadow:inset 0 0 0 1px rgba(255,255,255,.35); transition:background .15s; }
    .yt-play::after { content:""; position:absolute; left:16px; top:12px; border-style:solid; border-width:9px 0 9px 15px; border-color:transparent transparent transparent var(--card); }
    .yt-card:hover .yt-play { background:#525D45; box-shadow:none; }
    .yt-foot { position:relative; display:flex; align-items:flex-end; flex-wrap:wrap; gap:12px 18px; width:100%; }
    .yt-badge { position:relative; flex:none; width:130px; height:89px; margin-top:26px; filter:drop-shadow(0 3px 6px rgba(0,0,0,.4)); }
    .yt-badge svg { position:absolute; left:0; top:0; width:100%; height:100%; overflow:visible; }
    .yt-text { flex:1 1 170px; display:flex; flex-direction:column; gap:3px; min-width:0; padding-bottom:2px; }
    .yt-wx { font-size:11px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:#FFC9AE; }
    .yt-t { font-size:16px; font-weight:700; line-height:1.3; overflow:hidden; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; }
    .yt-d { font-size:12px; color:#DDE3EC; }
    .yt-d b { color:#fff; font-weight:700; }
    .ski-section { margin-bottom:18px; }
    .scroll-wrap { overflow-x:auto; background:var(--card); border-radius:10px; box-shadow:0 1px 4px rgba(0,0,0,0.08); padding:8px; margin-top:4px; }
    table { border-collapse:separate; border-spacing:4px 0; white-space:nowrap; font-size:13px; }
    th { position:sticky; left:0; z-index:2; background:var(--card); text-align:left; padding:3px 10px 3px 0; font-size:12px; color:var(--mut); font-weight:600; min-width:96px; }
    th .ri { font-size:14px; margin-right:3px; }
    td { text-align:center; padding:3px 6px; min-width:58px; }
    .dsum { cursor:pointer; min-width:84px; border-left:1px solid var(--line); }
    .dsum:hover { background:rgba(82,93,69,0.04); }
    .ddet { cursor:pointer; }
    .dl { font-size:11px; font-weight:700; color:var(--ink); letter-spacing:.5px; text-transform:uppercase; }
    .ds-ci { font-size:18px; margin-top:2px; }
    .tt { background:#525D45; color:#fff; font-size:9px; padding:1px 5px; border-radius:3px; margin-left:3px; vertical-align:middle; }
    /* 10-day table: day headers, snow bars, temperature range bars, row rules, weekend tint */
    .ski-tbl { border-spacing:0; }
    .ski-tbl td.dsum { padding:7px 10px; min-width:78px; vertical-align:middle; }
    .ski-tbl tr + tr td.dsum, .ski-tbl tr + tr th { border-top:1px solid var(--soft); }
    .ski-tbl th { padding:7px 12px 7px 0; vertical-align:middle; }
    .ski-tbl td.wkd { background:var(--card2); }
    .ski-tbl td.dsum.dsel { background:var(--accbg); }
    .dh { white-space:nowrap; }
    .dh b { font-size:12.5px; font-weight:800; letter-spacing:.05em; text-transform:uppercase; color:var(--ink); }
    .dh span { font-size:12.5px; font-weight:600; color:var(--mut2); }
    .snow-day { font-size:14px; font-weight:800; color:var(--snowink); font-variant-numeric:tabular-nums; }
    .snow-none { font-size:13px; color:var(--zero); }
    .dh .tt { color:#fff; font-size:9px; font-weight:700; letter-spacing:.03em; }
    .trange { display:flex; flex-direction:column; align-items:center; gap:3px; }
    .tr-track { position:relative; width:8px; height:54px; border-radius:4px; background:var(--soft); }
    .tr-track i { position:absolute; left:0; right:0; border-radius:4px; }
    .trange .th { font-size:13px; font-weight:700; color:var(--ink); font-variant-numeric:tabular-nums; }
    .trange .tl2 { font-size:12px; color:var(--mut2); font-variant-numeric:tabular-nums; }
    .wv { font-weight:700; }
    .snow-txt { color:var(--snowink); font-weight:700; }
    .tl { font-size:11px; color:var(--faint); font-weight:600; }
    .ski-marker { background:var(--card); border-radius:6px; padding:5px 10px; font-size:13px; box-shadow:0 2px 6px rgba(0,0,0,0.25); white-space:nowrap; border-left:3px solid #6BBF68; cursor:pointer; }
    .ski-marker.active { box-shadow:0 0 0 2px var(--acc), 0 2px 6px rgba(0,0,0,0.25); }
    .ski-marker .sm-name { font-weight:700; color:var(--ink); font-size:14px; }
    .ski-marker .sm-row { display:flex; gap:6px; align-items:center; margin-top:1px; }
    .ski-marker .sm-fl { font-weight:700; font-size:16px; color:#fff; border-radius:3px; padding:1px 4px; }
    .mhm-cams { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:8px; }
    .mhm-cam { display:block; text-align:center; text-decoration:none; }
    .mhm-cam img { width:100%; aspect-ratio:16/9; object-fit:cover; border-radius:6px; display:block; background:var(--soft); }
    .mhm-cam span { display:block; font-size:10px; font-weight:600; color:var(--mut); margin-top:3px; }
    .mhm-cam:hover span { color:var(--acc); }
    @media (max-width:760px) { .mhm-cams { grid-template-columns:repeat(2, minmax(0, 1fr)); } }
    .ski-marker .sm-wind { color:#6F7FD1; font-size:12px; }
    .ski-marker .sm-vis { font-size:12px; }
    @media (max-width:1000px) { .hood-row1 { grid-template-columns:minmax(0,1fr); } #hoodmap { height:460px; } }
    """

    # the picture: our painting of Mt Hood with the forecast hour's weather (HoodScene), the points, the terrain layers
    map_js = ("var sc=window.HOOD_SCENE=window.HoodScene(document.getElementById('hoodmap'),'hood3d/',__MARKERS__,window.HOOD_HP);\n"
              "if(window.hoodLayers)window.hoodLayers(sc);\n"
              "if(window.hoodPick)window.hoodPick();\n").replace("__MARKERS__", markers_json)

    # Meadows' own cameras (skihood.com), for the panel's Cameras view
    try:
        _mhm_cams = requests.get("https://www.skihood.com/api/weather/webcam",
                                 headers={"User-Agent": "Mozilla/5.0"}, timeout=8).json().get("data", [])
    except Exception:
        _mhm_cams = []
    cam_desc = {"Top of Blue": "Top of the Blue chair", "Top of Cascade": "Top of the Cascade Express",
                "Snowstake": "The snow stake: new snow at a glance", "Top of Heather": "Top of the Heather chair",
                "Top of Vista": "Top of the Vista Express", "Base Area": "The main lodge and base area"}
    by_name = {c.get("name"): c for c in _mhm_cams}
    hood_cams = [{"url": by_name[n]["image"], "page": by_name[n].get("url"), "label": n, "desc": d,
                  "note": "Live Mt Hood Meadows camera"} for n, d in cam_desc.items() if n in by_name and by_name[n].get("image")]
    # two USGS-tracked views of the mountain too: timestamped, and at night they show the last daylight photo
    live_hood = {c.get("code"): c for c in webcams.build().get("mh2", []) if c.get("code")}
    for code, label, desc in (("hood-mhm-heather", "Summit from Meadows", "USGS copy of the Heather cam, looking up at the summit"),
                              ("hood-palmer", "Palmer (Timberline)", "Timberline's Palmer lift, the south side")):
        if code in live_hood:
            hood_cams.append({**live_hood[code], "label": label, "desc": desc})

    # Meadows' daily report (skihood.com)
    _rpt_text = ''
    try:
        _sky = requests.get("https://www.skihood.com/api/weather/report", headers={"User-Agent": "Mozilla/5.0"},
                            timeout=8).json().get("data", {}).get("weather", {}).get("weatherSkyInfos", [])
        by_type = {x.get("type"): (x.get("data") or [{}])[0].get("data", "") for x in _sky}
        for k in ("WEATHER_BULLETIN_OF_THE_DAY", "WEATHER_OTHER"):
            txt = BeautifulSoup(by_type.get(k) or "", "html.parser").get_text(separator=" ", strip=True)
            if len(txt) >= 20:
                _rpt_text = txt
                break
    except Exception:
        pass

    # the word on the mountain: Temira's forecast + the Meadows report
    gorge_html, gorge_status, gorge_posted = fetch_gorge_snow_forecast()
    NEWS["temira"] = {"html": gorge_html, "status": gorge_status, "posted": gorge_posted}
    if gorge_status == 'current' and gorge_html:
        gorge_card = (
            '<div class="ski-card gorge-card">'
            '<div class="ski-card-title">\U0001F3D4 Meteorologist Forecast</div>'
            f'<div class="ski-card-sub">Temira, The Gorge Is My Gym \u00b7 posted {gorge_posted} \u00b7 <a href="https://thegorgeismygym.com/forecast/" target="_blank" rel="noopener">full post \u2197</a></div>'
            f'<div class="gorge-body">{gorge_html}</div>'
            '</div>')
    else:
        why = ("Off-season \u2014 Temira's snow forecast<br/>will return when snow season starts." if gorge_status == 'offseason'
               else f"No new snow forecast since {gorge_posted or 'the last post'}.<br/>Check back tomorrow." if gorge_status
               else "The Gorge Is My Gym couldn't be reached.")
        gorge_card = (
            '<div class="ski-card ski-card-placeholder">'
            '<div class="ski-card-title">\U0001F3D4 Meteorologist Forecast</div>'
            '<div class="ski-card-sub">via The Gorge Is My Gym</div>'
            f'<div style="color:var(--faint);font-size:11px;margin-top:10px;text-align:center;line-height:1.5;">{why}</div></div>')
    report_card = (
        '<div class="ski-card report-card"><div class="ski-card-title">\U0001F4CB Meadows Report</div>'
        '<div class="ski-card-sub">Mt Hood Meadows \u00b7 <a href="https://www.skihood.com/" target="_blank" rel="noopener">skihood.com \u2197</a></div>'
        f'<div class="report-body">{html.escape(_rpt_text[:900])}</div></div>'
        if _rpt_text else
        '<div class="ski-card ski-card-placeholder"><div class="ski-card-title">\U0001F4CB Meadows Report</div>'
        '<div class="ski-card-sub">Mt Hood Meadows</div><div style="color:var(--faint);font-size:11px;margin-top:10px;">No report posted today.</div></div>')

    hp = [{"name": pt["name"], "elev_ft": round(mp["elev_ft"]), "hrs": hrs}
          for pt, mp, hrs in zip(SKI_POINTS, map_points, hrs_all)]
    if layers:
        layers["pts"] = [{"name": x["name"], "elev_ft": x["elev_ft"]} for x in hp]   # for the layer legend's readouts
    lyr_ctl = ('<div class="lyr-ctl" id="hlyr"><div><button class="active" data-l="none">Weather</button><button data-l="temp">Temperature</button>'
               '<button data-l="gust">Wind gusts</button><button data-l="snow">New snow</button><button data-l="depth">Snow depth</button></div>'
               '<div class="lyr-time"><button data-tplay>\u25B6 Play</button><input type="range" id="hslider" min="0" max="0" step="1" value="0" aria-label="Forecast time">'
               '<span id="hlabel" class="lyr-rtime"></span></div></div><div class="lyr-leg" id="hleg" hidden></div>') if layers else ''

    full_html = '<html><head><style>' + ski_css + '</style></head><body>'
    pick = ('<div class="cc-tiers hood-pick" role="group" aria-label="Point">' + ''.join(
        f'<button class="{"active" if i == 0 else ""}" data-t="{i}">{html.escape(x["name"])}<small>{x["elev_ft"]:,}\u2032</small></button>'
        for i, x in enumerate(hp)) + '</div>')
    full_html += ('<div class="hood-row1"><div class="hood-fc"><div class="hood-fc-head"><h2 class="sec-h">10-day forecast</h2>' + pick + '</div>'
                  + ''.join(f'<div data-p="{i}"{" hidden" if i else ""}>{t}</div>' for i, t in enumerate(point_tables))
                  + '</div>' + gorge_card + '</div>')
    full_html += ('<div class="hood-sum"><div class="hood-fc-head"><h2 class="sec-h">Snow summary</h2>' + pick +
                  '</div><div class="ss-wrap">' + ''.join(snow_sums) + '</div>'
                  '<div class="ss-foot"><span class="ss-key ss-key-p"></span>Past days: snow-depth gain measured at the Mt Hood Test Site SNOTEL (5,370\u2032, by the base area); '
                  'higher up, model snowfall corrected to that station\u2019s gauge and depth \u00b7 '
                  '<span class="ss-key"></span>Next days: the forecast above \u00b7 wet-bulb rain/snow split</div></div>')
    # SNOW.fyi's 14-day forecast card for Meadows (owner, 2026-12-25): their own embed, shown unchanged as their terms
    # (s5.4) ask - no restyling, their branding and links kept; personal sites may embed it. Pulling their data is not
    # allowed (s4.2), so it stays an iframe; lazy so it loads only when scrolled to.
    full_html += ('<div class="hood-sfyi"><h2 class="sec-h">SNOW.fyi forecast</h2>'
                  '<iframe src="https://snow.fyi/?mode=embed&amp;resort=hoodmeadows" width="100%" height="560" '
                  'style="max-width:624px;display:block;border:0" frameborder="0" loading="lazy" title="SNOW.fyi Forecast"></iframe>'
                  '<div class="ss-foot">Mt Hood Meadows from SNOW.fyi (their 14-day model forecast, shown as they provide it)</div></div>')
    # then, as on Cities and Trails: the map, and the next 24 hours for the chosen point
    full_html += (
        '<div class="dashboard-layout">'
        '<div class="map-panel"><div class="map-wrap trail-map-wrap"><div id="hoodmap"></div>' + lyr_ctl +
        '<div class="legend">Click a point (base, Top of Blue, Top of Cascade) for its forecast \u00b7 Weather shows the forecast hour\u2019s sky, cloud and rain/snow; the other layers colour every slope for its own elevation \u00b7 painted from USGS 3DEP elevation; runs and lifts \u00a9 OpenStreetMap contributors</div></div></div>'
        '<div class="cc-panel" id="hood-cc"><div class="cc-head"><div><div class="cc-kicker">Next 24 hours</div>'
        '<div class="cc-pick"><span>Mt Hood Meadows</span></div><div class="cc-wp" id="hood-wp"></div></div>'
        '<div class="cc-head-r"><div class="cc-view" id="hood-view" role="group" aria-label="View">'
        '<button class="active" data-view="fc">Forecast</button><button data-view="cams">Cameras<span id="hood-camn"></span></button></div>'
        '<div class="cc-now"></div></div></div>'
        '<div class="cc-tiers" id="hood-tiers" role="group" aria-label="Point"></div>'
        '<div class="cc-charts"></div><div class="cc-tip" hidden></div>'
        '<div class="cc-cams" id="hood-cams" hidden>'
        '<figure class="cam-main"><img class="cam-img" alt=""><div class="cam-msg" hidden></div></figure>'
        '<div class="cam-cap"></div><div class="cam-thumbs" role="group" aria-label="Other cameras"></div></div></div></div>')
    full_html += '<div class="hood-word">' + report_card + '</div>'
    full_html += ('<script>' + HOOD_JS.replace("__HP__", json.dumps(hp, separators=(",", ":")))
                  .replace("__HCAMS__", json.dumps(hood_cams)) + '</script>')
    if layers:
        full_html += ("<script>window.hoodLayers=function(map){\n"
                      + HOOD_LAYER_JS.replace("__HL__", json.dumps(layers, separators=(",", ":"))) + "\n};</script>")

    # Latest YouTube video from The Christomer
    yt_vid, yt_title, yt_pub = fetch_latest_youtube("@TheChristomer")
    NEWS["video"] = {"id": yt_vid, "title": yt_title, "published": yt_pub}
    # ODOT TripCheck traffic cameras along Hwy 26 & 35
    TRAFFIC_CAMS = [
        {"name": "Brightwood", "lat": 45.3756, "lon": -121.9382, "img": "https://www.tripcheck.com/roadcams/cams/Brightwood2_pid1381.jpg"},
        {"name": "Ski Bowl West", "lat": 45.3029, "lon": -121.7649, "img": "https://www.tripcheck.com/roadcams/cams/US26 at Ski Bowl West EB_pid4117.jpg"},
        {"name": "Blue Box Pass", "lat": 45.2843, "lon": -121.7067, "img": "https://www.tripcheck.com/roadcams/cams/Blue Box Pass_pid1919.JPG"},
        {"name": "Hood River (I-84)", "lat": 45.7083, "lon": -121.5122, "img": "https://www.tripcheck.com/roadcams/cams/Hood River Exit 64a_pid1863.JPG"},
        {"name": "OR35 Parkdale", "lat": 45.3747, "lon": -121.5825, "img": "https://www.tripcheck.com/roadcams/cams/ORE35 at Parkdale Maint SB_pid4121.jpg"},
        {"name": "OR35 Meadows Dr", "lat": 45.3199, "lon": -121.6598, "img": "https://www.tripcheck.com/roadcams/cams/ORE35 at Meadows Dr SB_pid3874.jpg"},
    ]

    cams_json = json.dumps(TRAFFIC_CAMS)

    # Server-side route fetches (fetch() is blocked inside displayHTML iframe)
    # Mapbox Directions route
    try:
        _mb_dir = requests.get(
            f"https://api.mapbox.com/directions/v5/mapbox/driving/-122.8110,45.5250;-121.66413,45.33144",
            params={"geometries": "geojson", "overview": "full", "access_token": MAPBOX_TOKEN},
            timeout=10
        ).json()
        _mb_rt = _mb_dir["routes"][0]
        _mb_min = round(_mb_rt["duration"] / 60)
        _mb_h, _mb_m = divmod(_mb_min, 60)
        _mb_tstr = f'{_mb_h}h {_mb_m}m' if _mb_h else f'{_mb_min} min'
        _mb_mi = round(_mb_rt["distance"] * 0.000621371)
        mb_route_geojson = json.dumps({"type": "Feature", "geometry": _mb_rt["geometry"]})
        mb_route_info = f'{_mb_mi} mi \u00b7 ~{_mb_tstr}'
    except Exception:
        mb_route_geojson = 'null'
        mb_route_info = ''

    # OSRM travel time (free, no key)
    try:
        _osrm = requests.get(
            "http://router.project-osrm.org/route/v1/driving/-122.8110,45.5250;-121.66413,45.33144",
            params={"overview": "false"}, timeout=8
        ).json()
        _osrm_rt = _osrm["routes"][0]
        _osrm_min = round(_osrm_rt["duration"] / 60)
        _osrm_h, _osrm_m = divmod(_osrm_min, 60)
        _osrm_mi = round(_osrm_rt["distance"] * 0.000621371)
        osrm_line = f'{_osrm_mi} mi \u00b7 ~{_osrm_h}h {_osrm_m}m' if _osrm_h else f'{_osrm_mi} mi \u00b7 ~{_osrm_min} min'
    except Exception:
        osrm_line = ''

    # Side-by-side: YouTube video + Mapbox traffic/camera route map
    bottom_row = '<div style="display:flex;gap:12px;margin-top:18px;align-items:flex-start;">'
    if yt_vid:
        # the video can't play inside the dashboard, so the card is a poster: Mt Hood with the current
        # weather at the base, the post date, and the whole card links to YouTube
        try:
            posted = "Posted " + datetime.strptime(yt_pub, "%Y-%m-%d").strftime("%a, %b %d").replace(" 0", " ")
        except (TypeError, ValueError):
            posted = f"Posted {yt_pub}" if yt_pub else "Latest video"
        bottom_row += (
            '<div class="yt-wrap">'
            '<div class="yt-h">\U0001F3AC The Christomer \u2014 latest video</div>'
            f'<a class="yt-card" href="https://www.youtube.com/watch?v={yt_vid}" target="_blank" rel="noopener" aria-label="Watch on YouTube: {html.escape(yt_title or "latest video")}">'
            '<span class="yt-ridge" aria-hidden="true"></span><span class="yt-play" aria-hidden="true"></span>'
            '<span class="yt-foot">'
            f'<span class="yt-badge" id="yt-badge">{mtn_icon("mh2", 150)}</span>'
            f'<span class="yt-text"><span class="yt-wx" id="yt-wx">Mt Hood Meadows</span>'
            f'<span class="yt-t">{html.escape(yt_title or "Latest video")}</span>'
            f'<span class="yt-d">{html.escape(posted)} \u00b7 <b>Watch on YouTube \u2197</b></span></span>'
            '</span></a></div>'
        )
    # Mapbox traffic + camera route map (Cedar Mill to Meadows)
    bottom_row += (
        '<div style="flex:1;min-width:0;background:var(--card);border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,0.08);padding:12px;">'
        '<div style="font-size:15px;font-weight:700;color:var(--ink);margin-bottom:4px;">\U0001F697 Cedar Mill \u2192 Meadows &nbsp;\U0001F4F7 Road Cams</div>'
        + (f'<div style="font-size:22px;font-weight:800;color:#4FB1BE;margin-bottom:2px;">{mb_route_info}</div>' if mb_route_info else '')
        + '<div style="font-size:11px;color:var(--mut2);margin-bottom:2px;">Mapbox estimate</div>'
        + (f'<div style="font-size:11px;color:var(--faint);margin-bottom:6px;">\U0001F310 OSRM: {osrm_line}</div>' if osrm_line else '')
        + '<div style="position:relative;padding-bottom:56.25%;height:0;overflow:hidden;border-radius:8px;">'
        '<div id="routemap" style="position:absolute;top:0;left:0;width:100%;height:100%;"></div></div>'
        '</div>'
    )
    bottom_row += '</div>'
    full_html += bottom_row

    # Camera snapshot strip — single row across full width
    cam_cards = ''
    for ci2, cam in enumerate(TRAFFIC_CAMS):
        cam_cards += (
            f'<div style="flex:1;min-width:0;text-align:center;">'
            f'<img src="{cam["img"]}" alt="{cam["name"]}" style="width:100%;border-radius:6px;display:block;"/>'
            f'<div style="font-size:9px;font-weight:700;color:var(--acc);margin-top:3px;">\U0001F4F7{ci2+1}</div>'
            f'<div style="font-size:9px;font-weight:600;color:var(--mut);">{cam["name"]}</div>'
            f'</div>'
        )
    full_html += (
        '<div style="margin-top:10px;background:var(--card);border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,0.08);padding:10px 12px;">'
        '<div style="font-size:13px;font-weight:700;color:var(--ink);margin-bottom:6px;">\U0001F4F7 Hwy 26 &amp; 35 \u2014 Live ODOT Snapshots</div>'
        f'<div style="display:flex;gap:8px;">{cam_cards}</div>'
        '</div>'
    )
    # Mt Hood Meadows' cameras on the mountain (owner, 2026-10-26), each linking to its live stream
    mhm = [c for c in _mhm_cams if c.get("image")]
    if mhm:
        full_html += (
            '<div style="margin-top:10px;background:var(--card);border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,0.08);padding:10px 12px;">'
            '<div style="font-size:13px;font-weight:700;color:var(--ink);margin-bottom:6px;">\U0001F3BF Mt Hood Meadows \u2014 Mountain Cameras</div>'
            '<div class="mhm-cams">' + "".join(
                f'<a class="mhm-cam" href="{html.escape(c.get("url") or c["image"])}" target="_blank" rel="noopener">'
                f'<img src="{html.escape(c["image"])}" alt="{html.escape(c.get("name") or "Meadows camera")}" loading="lazy">'
                f'<span>{html.escape(c.get("name") or "")}</span></a>' for c in mhm) +
            '</div><div style="font-size:10px;color:var(--faint);margin-top:6px;">Live from skihood.com \u00b7 tap a camera for its stream</div></div>')

    full_html += '<link href="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.css" rel="stylesheet">'
    full_html += '<script src="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.js"></script>'
    full_html += '<script>function toggleSkiDay(idx){var s=document.querySelectorAll(".ski-tbl .d"+idx+".dsum");var d=document.querySelectorAll(".ski-tbl .d"+idx+".ddet");var open=d[0]&&d[0].style.display!=="none";s.forEach(function(el){el.style.display=open?"":"none"});d.forEach(function(el){el.style.display=open?"none":""})}document.querySelectorAll(".ski-tbl").forEach(function(tbl){tbl.addEventListener("click",function(ev){var td=ev.target.closest("td");if(!td)return;var m=td.className.match(/d(\\d+)/);if(m&&td.classList.contains("ddet"))toggleSkiDay(parseInt(m[1]))})});</script>'
    # the Mt Hood picture and the route map are built the first time the tab is opened (the route map is a billed Mapbox load)
    full_html += "<script>" + HOOD_SCENE_JS + "</script>"
    full_html += "<script>window.lazyMap('hood',function(){\n" + map_js + "\n});</script>"

    # Route map JS: route geometry is pre-fetched server-side and injected
    route_map_js = (
        "(function(){\n"
        "var cams=__CAMS__;\n"
        "var routeGeo=__ROUTE_GEO__;\n"
        "var map2=new mapboxgl.Map({container:'routemap',"
        "style:'mapbox://styles/mapbox/streets-v12',"
        "center:[-121.85,45.35],zoom:9.3,"
        "attributionControl:false});\n"
        "map2.on('load',function(){\n"
        "  var fl=null;\n"
        "  map2.getStyle().layers.forEach(function(ly){\n"
        "    if(!fl&&ly.type==='symbol')fl=ly.id;});\n"
        "  map2.addSource('mapbox-traffic',{type:'vector',"
        "    url:'mapbox://mapbox.mapbox-traffic-v1'});\n"
        "  map2.addLayer({id:'traffic-major',type:'line',"
        "    source:'mapbox-traffic','source-layer':'traffic',"
        "    filter:['in','class',"
        "      'primary','secondary','tertiary','trunk','motorway'],"
        "    paint:{'line-color':['match',['get','congestion'],"
        "      'low','#6BBF68','moderate','#FAA21B',"
        "      'heavy','#525D45','severe','#ED1E29','#999'],"
        "      'line-width':3,'line-opacity':0.7}},"
        "    fl||undefined);\n"
        "  if(routeGeo){\n"
        "    map2.addSource('route',{type:'geojson',data:routeGeo});\n"
        "    map2.addLayer({id:'route-outline',type:'line',"
        "      source:'route',layout:{'line-cap':'round','line-join':'round'},"
        "      paint:{'line-color':'#368994',"
        "        'line-width':8,'line-opacity':0.3}},"
        "      fl||undefined);\n"
        "    map2.addLayer({id:'route-line',type:'line',"
        "      source:'route',layout:{'line-cap':'round','line-join':'round'},"
        "      paint:{'line-color':'#4FB1BE',"
        "        'line-width':4,'line-opacity':0.9}});\n"
        "  }\n"
        "  cams.forEach(function(c,i){\n"
        "    var el=document.createElement('div');\n"
        "    el.style.cssText='background:var(--card);border:2px solid var(--acc);'"
        "      +'border-radius:4px;padding:1px 5px;font-size:10px;'"
        "      +'font-weight:700;color:var(--ink);cursor:pointer;'"
        "      +'box-shadow:0 1px 4px rgba(0,0,0,0.3);';\n"
        "    el.textContent='\U0001F4F7'+(i+1);\n"
        "    var popup=new mapboxgl.Popup({offset:12,"
        "      closeButton:false,maxWidth:'220px'})\n"
        "      .setHTML('<div style=\"font-size:11px;font-weight:700;\">'"
        "        +c.name+'</div>'"
        "        +'<img src=\"'+c.img"
        "        +'\" style=\"width:200px;border-radius:4px;'"
        "        +'margin-top:4px;\"/>');\n"
        "    new mapboxgl.Marker(el)\n"
        "      .setLngLat([c.lon,c.lat])\n"
        "      .setPopup(popup).addTo(map2);\n"
        "  });\n"
        "  var mk=function(ll,lbl,bg){\n"
        "    var d=document.createElement('div');\n"
        "    d.style.cssText='background:'+bg+';color:#fff;'"
        "      +'border-radius:50%;width:22px;height:22px;'"
        "      +'text-align:center;line-height:22px;font-size:11px;'"
        "      +'font-weight:700;box-shadow:0 1px 4px rgba(0,0,0,0.3);';\n"
        "    d.textContent=lbl;\n"
        "    new mapboxgl.Marker(d).setLngLat(ll).addTo(map2);};\n"
        "  mk([-122.8110,45.5250],'A','#6BBF68');\n"
        "  mk([-121.66413,45.33144],'B','#525D45');\n"
        "});\n"
        "})();\n"
    ).replace("__CAMS__", cams_json).replace("__ROUTE_GEO__", mb_route_geojson)

    full_html += "<script>window.lazyMap('hood',function(){\n" + route_map_js + "\n});</script>"
    full_html += '</body></html>'
    return full_html


# ---------------------------------------------------------------------------
# Combine into one tabbed page
# ---------------------------------------------------------------------------
def _extract(full_html):
    """Return (css, clean_body, list_of_inline_script_strings) from a full HTML doc."""
    styles = re.findall(r'<style>(.*?)</style>', full_html, re.DOTALL)
    css = '\n'.join(styles)
    body_m = re.search(r'<body[^>]*>(.*)</body>', full_html, re.DOTALL)
    body = body_m.group(1) if body_m else full_html
    # Capture inline scripts only (not <script src="...">)
    inline = re.findall(r'<script>(.*?)</script>', body, re.DOTALL)
    # Strip ALL script/link tags from body
    clean = re.sub(r'<script[^>]*>.*?</script>', '', body, flags=re.DOTALL)
    clean = re.sub(r'<link[^>]*>', '', clean)
    return css, clean.strip(), inline


def scope_css(css, scope):
    """Prefix every selector in `css` with `scope`, recursing into @media blocks, so one
    page's stylesheet can't leak onto the others. body/html rules are dropped - they
    styled the page when it stood alone; in the dashboard the shell owns the page."""
    out, i = [], 0
    while i < len(css):
        j = css.find("{", i)
        if j < 0:
            break
        head = css[i:j].strip()
        if head.startswith("@"):   # @media etc: scope the rules inside the block
            depth, k = 1, j + 1
            while depth and k < len(css):
                depth += {"{": 1, "}": -1}.get(css[k], 0)
                k += 1
            out.append(head + " {" + scope_css(css[j + 1:k - 1], scope) + "}")
            i = k
            continue
        k = css.find("}", j)
        # a dark-mode rule (html[data-theme=dark] .x) keeps its html part in front: html[...] #pageN .x
        sels = [(f"{s.split(' ', 1)[0]} {scope} {s.split(' ', 1)[1]}" if s.startswith("html[") else f"{scope} {s}")
                for s in (s.strip() for s in head.split(",")) if s and s not in ("body", "html")]
        if sels:
            out.append(", ".join(sels) + " " + css[j:k + 1])
        i = k + 1
    return "\n".join(out)


def _wrap_iife(script_str):
    toggle_fns = re.findall(r'function\s+(toggle(?:Day_\w+|SkiDay)|showWp_\w+)\s*\(', script_str)
    exports = '\n'.join('window.' + fn + '=' + fn + ';' for fn in toggle_fns)
    return '(function(){\n' + script_str + '\n' + exports + '\n})();'


def build_dashboard() -> str:
    # verify first, so every forecast below uses the freshly tuned precipitation blend
    stage("Verifying against SNOTEL")
    report = verification.run(MOUNTAINS)
    cal = (report or {}).get("calibration")
    if cal:
        print(f"  blend tuned from {cal['wet_station_days']} wet station-days "
              f"(trust {cal['trust']:.0%}, precip x{cal['qpf_scale']:.2f})")

    stage("Building region map fields")
    region_data, region_frames = region.build()
    # 3-hourly frames live next to the page, one file per day, loaded only when viewed
    for rel, body in region_frames.items():
        path = os.path.join(os.path.dirname(OUTPUT_PATH), rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)

    # (the public trail set - trail_explorer.build() -> docs/explorer/trails.json - is no longer built:
    # the Map tab shows only your own trails, owner 2026-10-04)

    stage("Generating Oregon cities")
    cities_full_html = build_cities_page()

    stage("Fetching air quality")
    aq = aqi_grid()
    aq_on = bool(aq)
    stage("Fetching smoke forecast")
    smoke_data = smoke.build(region.BOUNDS, os.path.dirname(OUTPUT_PATH))
    stage("Fetching active fire perimeters")
    fire_data = fires.active_perimeters(region.BOUNDS)
    n_fires = len(fire_data["features"]) if fire_data else 0
    print(f"  {n_fires} active fires")
    # an overlay toggle, not one of the exclusive layers: fires show over temperature, smoke, radar...
    fire_btn = (f'<button class="lyr-fire" data-fires aria-pressed="false" title="{n_fires} active wildfires">'
                '<svg viewBox="0 0 12 14" width="11" height="13" aria-hidden="true"><path d="M6 .5C6.5 3 9 4.5 9.8 7.3A4 4 0 0 1 2.2 9.5C1.6 7.5 2.8 6 3.6 5c.2 1.3.8 2 1.6 2.3C4.8 5 5.2 2.6 6 .5Z" fill="#E4572E"/></svg>Fires</button>'
                if fire_data else "")
    trails_btn = ('<button class="lyr-fire lyr-trl" data-trails aria-pressed="false" title="Your trails">'
                  '<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true"><path d="M3 19c3-1 4-5 7-6s4 3 7 1 3-7 4-9" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-dasharray="3 3"/></svg>Trails</button>')
    # the Map tab's layer controls; the Trail Forecast map uses the same ones
    region_ctl = (
        '<div class="lyr-ctl"><div><button class="active" data-l="temp">Temperature</button><button data-l="snow">New snow</button>'
        '<button data-l="gust">Wind gusts</button><button data-l="cloud">Clouds</button><button data-l="radar">Radar</button>'
        + ('<button data-l="aq">Air quality</button>' if aq else '') + ('<button data-l="smoke">Smoke</button>' if smoke_data else '')
        + '<button data-l="none">Terrain</button>' + fire_btn + trails_btn + '</div>'
        '<div class="lyr-time"><button data-tplay>\u25B6 Play</button><span class="lyr-mode"><button class="active" data-mode="hourly">Hourly</button>'
        '<button data-mode="daily">Daily</button></span><input type="range" min="0" max="0" step="1" value="0" aria-label="Forecast date and time">'
        '<span class="lyr-rtime"></span><button data-total hidden>7-day total</button><span class="lyr-mode lyr-smode" hidden>'
        '<button class="active" data-smode="cum">Cumulative</button><button data-smode="24h">24-hour</button></span>'
        '<span class="lyr-mode lyr-kmode" hidden><button class="active" data-kmode="sfc" title="Smoke at breathing level">Surface</button>'
        '<button data-kmode="vert" title="All the smoke overhead">Sky</button></span></div></div>'
        '<div class="lyr-leg" hidden></div><div class="rmap-tip" hidden></div><div class="rmap-busy" hidden>Updating\u2026</div>')
    stage("Generating mountain trails")
    trails_full_html = build_trails_page(aq)

    stage("Generating Mt Hood ski conditions")
    ski_full_html = build_ski_page()

    stage("Assembling the page")
    # Page 1: Cities
    c_css, c_body, c_scripts = _extract(cities_full_html)

    # Page 2: Volcanos
    trails_css, trails_body, trails_scripts = _extract(trails_full_html)

    # Page 3: Mt Hood Ski
    k_css, k_body, k_scripts = _extract(ski_full_html)

    # ---- Merge CSS (shared base + page-specific) ----
    # the Mt Hood page's stylesheet uses generic names (.map-panel, table, th...) - scope it to
    # its own tab so it can't restyle the Cities / Trails pages
    merged_css = c_css + '\n' + trails_css + '\n' + scope_css(k_css, '#page3') + '\n' + trail_explorer.TRAILS_CSS + '\n' + scope_css(trail_live.TRAIL_CSS, '#page4') + '\n' + scope_css(trail_live.TABLE_CSS, '#page0') + '\n' + scope_css(sections.CSS, '#page6') + '\n' + LAYOUT_CSS

    # Shell CSS: left sidebar nav, page headers, section headers (loaded last, so it wins)
    tab_css = """
    .shell{display:flex;min-height:100vh;}
    .side-nav{flex:0 0 188px;position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:2px;
      padding:22px 12px 16px;background:var(--soft);border-right:1px solid var(--line);z-index:1000;box-sizing:border-box;}
    .brand{padding:0 10px 20px;font-size:15px;font-weight:700;color:var(--ink);letter-spacing:-.01em;line-height:1.25;}
    .brand small{display:block;margin-top:3px;font-size:10px;font-weight:600;color:var(--faint);letter-spacing:.08em;text-transform:uppercase;}
    .tab-btn{position:relative;display:flex;align-items:center;gap:10px;width:100%;padding:9px 10px;border:none;background:none;
      border-radius:8px;color:var(--mut);font:inherit;font-size:13.5px;font-weight:600;text-align:left;cursor:pointer;
      transition:background .15s,color .15s;}
    .tab-btn .nv{width:18px;height:18px;flex:none;color:var(--mut2);transition:color .15s;}
    .tab-btn:hover{background:var(--soft);color:var(--ink);}
    .tab-btn.active{background:var(--card);color:var(--ink);box-shadow:0 0 0 1px var(--line),0 1px 2px rgba(20,24,35,.05);}
    .tab-btn.active::before{content:"";position:absolute;left:-12px;top:8px;bottom:8px;width:3px;border-radius:0 3px 3px 0;background:#525D45;}
    .tab-btn.active .nv{color:var(--acc);}
    .tab-btn:focus-visible{outline:2px solid var(--acc);outline-offset:2px;}
    .updated{margin-top:auto;padding:0 10px;font-size:10.5px;line-height:1.5;color:var(--faint);font-variant-numeric:tabular-nums;}
    .updated b{display:block;font-weight:600;color:var(--mut);}
    .main{flex:1;min-width:0;position:relative;}
    .page-section{padding:24px 26px;}
    .page-head{margin:0 0 18px;}
    .page-head h1{margin:0;font-size:24px;font-weight:700;letter-spacing:-.02em;color:var(--ink);}
    .page-head p{margin:4px 0 0;font-size:12px;color:var(--mut2);}
    .sec-rule{margin:32px 0;border:none;border-top:1px solid var(--line);}
    /* section headers: city rows, trail waypoints, ski points */
    .city-detail{margin-bottom:24px;}
    .city-detail[hidden]{display:none!important;}
    .city-detail-header{display:flex;align-items:center;flex-wrap:wrap;gap:4px 10px;padding:4px 2px 9px;
      border-bottom:1px solid var(--line);cursor:pointer;color:var(--ink);}
    .ch-icon{display:flex;font-size:20px;}
    .ch-name{font-size:17px;font-weight:700;letter-spacing:-.01em;transition:color .15s;}
    .city-detail-header:hover .ch-name{color:var(--acc);}
    .ch-temps{font-size:13px;color:var(--mut2);font-variant-numeric:tabular-nums;}
    .ch-temps b{color:var(--ink);font-weight:600;}
    .ch-meta{margin-left:auto;font-size:11px;color:var(--faint);font-variant-numeric:tabular-nums;}
    .ch-chev{width:16px;height:16px;color:var(--faint);transition:transform .2s;}
    .city-detail-header.collapsed .ch-chev{transform:rotate(-90deg);}
    .city-detail-body{margin-top:10px;}
    .city-detail .wp-header{display:none;}
    .wp-header{display:flex;align-items:baseline;flex-wrap:wrap;gap:2px 8px;margin:14px 0 8px;}
    .wp-dot{width:8px;height:8px;border-radius:50%;align-self:center;flex:none;}
    .wp-name{font-size:14px;font-weight:700;color:var(--ink);}
    .wp-meta{font-size:11px;color:var(--faint);font-variant-numeric:tabular-nums;}
    .wp-chips{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 10px;}
    .wp-chip{display:inline-flex;align-items:center;gap:6px;padding:6px 11px;border:1px solid var(--line);border-radius:999px;
      background:var(--card);color:var(--mut);font:inherit;font-size:12px;font-weight:600;cursor:pointer;
      transition:border-color .15s,color .15s;}
    .wp-chip:hover{border-color:var(--line);color:var(--ink);}
    .wp-chip.active{color:var(--ink);border-color:var(--ink);}
    .wp-chip:focus-visible{outline:2px solid var(--acc);outline-offset:2px;}
    .wp-chip-el{font-weight:500;color:var(--faint);font-variant-numeric:tabular-nums;}
    .mtn-chips .wp-chip{font-size:13px;padding:7px 14px;}
    /* Map tab */
    .rmap-wrap{position:relative;height:calc(100vh - 170px);min-height:520px;border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--soft);}
    #regionmap{position:absolute;inset:0;}
    #rlyr{right:60px;}
    .rmap-tip{position:absolute;z-index:4;pointer-events:none;transform:translate(14px,14px);padding:6px 9px;border-radius:7px;
      background:rgba(17,17,17,.86);color:#fff;font-size:11.5px;line-height:1.4;white-space:nowrap;font-variant-numeric:tabular-nums;}
    .rmap-tip[hidden],.rmap-busy[hidden]{display:none;}
    .rmap-busy{position:absolute;right:60px;bottom:12px;z-index:3;padding:4px 9px;border-radius:7px;background:var(--glass);
      font-size:11px;font-weight:600;color:var(--mut);box-shadow:0 1px 3px rgba(20,24,35,.15);}
    /* Accuracy tab */
    .acc{max-width:1000px;}
    .acc h2{margin:28px 0 4px;font-size:15px;font-weight:700;color:var(--ink);}
    .acc-status{margin:0;padding:11px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:13px;line-height:1.5;color:var(--ink);max-width:80ch;}
    .acc-sub{margin:0 0 10px;font-size:12px;line-height:1.5;color:var(--mut2);max-width:90ch;}
    .acc-tbl{border-spacing:0;font-size:13px;}
    .acc-tbl th,.acc-tbl td{position:static;padding:9px 16px;border-bottom:1px solid var(--soft);background:none;text-align:right;
      font-variant-numeric:tabular-nums;white-space:nowrap;min-width:0;}
    .acc-tbl th{text-align:left;font-size:13px;font-weight:600;color:var(--ink);}
    .acc-tbl tr:first-child th{font-size:10.5px;font-weight:600;color:var(--mut2);text-transform:uppercase;letter-spacing:.05em;text-align:right;vertical-align:bottom;}
    .acc-tbl tr:first-child th:first-child{text-align:left;}
    .acc-tbl th span,.acc-tbl td span{display:block;font-size:10.5px;font-weight:400;color:var(--faint);text-transform:none;letter-spacing:0;}
    .acc-up::before{content:"\\25B2  ";font-size:8px;color:#4E9A51;}
    .acc-down::before{content:"\\25BC  ";font-size:8px;color:#B7791F;}
    .acc-ok{color:#2F7D32;} .acc-warn{color:#B7791F;} .acc-bad{color:#C53030;}
    .acc-blend th,.acc-blend td{font-weight:700;background:var(--card2);}
    .acc-nodata td{text-align:left;font-style:italic;color:var(--faint);}
    .acc-foot{margin-top:16px;font-size:11px;line-height:1.55;color:var(--faint);max-width:90ch;}
    .acc-empty{color:var(--mut2);}
    /* 3D terrain map layers */
    .terrain-wrap{position:relative;}
    .lyr-ctl{position:absolute;top:10px;left:10px;right:10px;z-index:2;display:flex;flex-wrap:wrap;gap:6px;align-items:flex-start;pointer-events:none;}
    .lyr-ctl>div{pointer-events:auto;display:inline-flex;flex-wrap:wrap;gap:2px;padding:3px;border-radius:9px;
      background:var(--glass);backdrop-filter:blur(6px);box-shadow:0 1px 3px rgba(20,24,35,.18);}
    .lyr-ctl>div[hidden],.lyr-ctl button[hidden],.lyr-ctl span[hidden],.lyr-leg[hidden]{display:none;}
    .lyr-ctl button{border:none;background:none;padding:5px 10px;border-radius:7px;font:inherit;font-size:12px;font-weight:600;
      color:var(--mut);cursor:pointer;white-space:nowrap;}
    .lyr-ctl button:hover{color:var(--ink);}
    .lyr-ctl button.active{background:var(--solid);color:var(--solid-ink);}
    /* the fire overlay toggles on/off beside the layer choice, set apart by a divider */
    .lyr-ctl .lyr-fire{display:inline-flex;align-items:center;gap:5px;margin-left:5px;position:relative;}
    .lyr-ctl .lyr-fire::before{content:"";position:absolute;left:-4px;top:5px;bottom:5px;width:1px;background:var(--track);}
    .lyr-ctl .lyr-fire.active{background:#FCE3DB;color:#8A1F14;box-shadow:inset 0 0 0 1px #E4572E;}
    .lyr-ctl button:focus-visible{outline:2px solid var(--acc);outline-offset:1px;}
    .lyr-leg{position:absolute;left:10px;bottom:36px;z-index:2;width:240px;max-width:calc(100% - 20px);padding:8px 10px;
      border-radius:9px;background:var(--glass);backdrop-filter:blur(6px);box-shadow:0 1px 3px rgba(20,24,35,.18);
      font-size:11px;color:var(--ink);}
    .lyr-bar{height:8px;border-radius:4px;margin:6px 0 3px;box-shadow:inset 0 0 0 1px rgba(0,0,0,.08);}
    .lyr-ticks{display:flex;justify-content:space-between;font-size:10px;color:var(--mut2);font-variant-numeric:tabular-nums;}
    .lyr-note{margin-top:5px;font-weight:600;color:var(--ink);}
    .lyr-src{margin-top:4px;max-width:260px;font-size:10px;line-height:1.4;color:var(--mut2);}
    .lyr-where{display:flex;align-items:center;gap:8px;margin-top:3px;color:var(--mut);font-variant-numeric:tabular-nums;}
    .lyr-ctl .lyr-time{align-items:center;gap:6px;padding:3px 10px 3px 3px;flex-wrap:nowrap;max-width:100%;}
    .lyr-mode{display:inline-flex;gap:2px;padding:0 6px;border-left:1px solid var(--line);border-right:1px solid var(--line);}
    .lyr-ctl button:disabled{opacity:.4;cursor:default;}
    #tslider{flex:1 1 140px;min-width:80px;max-width:280px;accent-color:#111;cursor:pointer;}
    #tslider:disabled{opacity:.35;cursor:default;}
    .lyr-rtime{min-width:112px;font-size:12px;font-weight:700;color:var(--ink);white-space:nowrap;font-variant-numeric:tabular-nums;}
    .lyr-pt{display:grid;grid-template-columns:34px 1fr;align-items:center;gap:6px;font-size:10.5px;color:var(--mut);}
    .lyr-pt .lyr-bar{margin:3px 0;}
    .lyr-go{margin-left:auto;border:none;padding:3px 10px;border-radius:6px;background:var(--solid);color:var(--solid-ink);font:inherit;font-size:11px;font-weight:600;cursor:pointer;}
    .lyr-go:focus-visible{outline:2px solid var(--acc);outline-offset:2px;}
    .tab-btn .ns{display:none;}
    @media (max-width:760px){
      .shell{flex-direction:column;}
      .side-nav{position:fixed;left:0;right:0;bottom:0;top:auto;height:auto;flex-direction:row;align-items:stretch;gap:0;
        padding:2px 4px calc(2px + env(safe-area-inset-bottom,0px));border-right:none;border-top:1px solid var(--line);
        background:var(--bar);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);}
      .brand,.updated{display:none;}
      .tab-btn{flex:1 1 0;min-width:0;width:auto;flex-direction:column;justify-content:center;gap:3px;padding:7px 2px 6px;
        border-radius:10px;font-size:10.5px;font-weight:600;text-align:center;white-space:nowrap;}
      .tab-btn .nv{width:22px;height:22px;}
      .tab-btn .nl{display:none;}
      .tab-btn .ns{display:block;}
      .tab-btn:hover{background:none;}
      .tab-btn.active{background:none;box-shadow:none;color:var(--acc);}
      .tab-btn.active::before{left:30%;right:30%;top:-3px;bottom:auto;width:auto;height:3px;border-radius:0 0 3px 3px;}
      .main{padding-bottom:calc(64px + env(safe-area-inset-bottom,0px));}
      .page-section{padding:18px 16px;}
      /* maps: a bit over half the screen, so the page around them stays reachable */
      .lay-a .city-mapbox,.lay-a #citymap,.lay-a #trailmap{min-height:56vh;}
      #page3 #hoodmap,#page4 #tlmap{height:56vh;}
      .rmap-wrap{height:62vh;min-height:360px;}
      .lyr-ctl>div:first-child{flex-wrap:nowrap;overflow-x:auto;max-width:100%;scrollbar-width:none;}
      .lyr-ctl>div:first-child::-webkit-scrollbar{display:none;}
      .lyr-ctl>div:first-child button{flex:none;}
      .lyr-ctl .lyr-time{width:100%;box-sizing:border-box;}
      .lyr-ctl .lyr-time input[type=range]{flex:1;min-width:60px;}
      .lyr-leg{width:200px;bottom:30px;}
      .rmap-wrap .mapboxgl-ctrl-top-right,.trail-map-wrap .mapboxgl-ctrl-top-right{display:none;}
      /* tables: they scroll sideways in their own box; narrower row labels (they wrap, and stay pinned
         on the left) and tighter day columns, so ~4 days show at once instead of 3 */
      .scroll-wrap{padding:6px 4px;}
      .scroll-wrap table{border-spacing:2px 0;}
      .scroll-wrap th{min-width:60px;max-width:72px;white-space:normal;font-size:11px;line-height:1.2;padding:3px 6px 3px 0;}
      .scroll-wrap th.cch{min-width:60px;font-size:9px;}
      .scroll-wrap th .rl{width:1.05em;height:1.05em;margin-right:2px;}
      .scroll-wrap td{min-width:40px;padding:3px 3px;}
      .scroll-wrap td.dsum{min-width:64px;}
      .scroll-wrap .tp{font-size:12px;padding:2px 4px;}
      .scroll-wrap td.dsum .tp{display:block;width:max-content;margin:1px auto;}   /* high over low: a narrower day */
      .scroll-wrap .tt,#page3 .ski-tbl .tt{display:block;width:max-content;margin:2px auto 0;}   /* TODAY under the date */
      .scroll-wrap .dl{white-space:normal;}
      #page3 .ski-tbl th{min-width:64px;max-width:76px;white-space:normal;font-size:11px;line-height:1.2;padding:6px 6px 6px 0;}
      .tl-tbl th{min-width:64px !important;max-width:76px;white-space:normal;font-size:11px !important;line-height:1.2;}
      .tl-tbl td{min-width:58px !important;padding:6px 5px !important;}
      .acc-tbl th,.acc-tbl td{padding:7px 9px;font-size:12px;}
      .acc-tbl tr>:first-child{position:sticky;left:0;z-index:1;background:var(--card);max-width:112px;white-space:normal;text-align:left;}
      /* headers: a place's name row keeps its collapse arrow on the right, elevation + coordinates below */
      .city-detail-header{gap:2px 8px;}
      .city-detail-header .ch-chev{order:4;margin-left:auto;}
      .city-detail-header .ch-meta{order:5;flex-basis:100%;margin-left:0;}
      .city-detail-header .cq-clear{order:4;}
      /* the elevation chips (Volcanos) in one row you swipe, like the map's layer buttons */
      .wp-chips{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;padding-bottom:2px;}
      .wp-chips::-webkit-scrollbar{display:none;}
      .wp-chip{flex:none;}
      /* sunrise / sunset / daylight / moon in two lines instead of three */
      .city-sun{gap:4px 12px;font-size:12px;}
      .city-sun svg{width:15px;height:15px;}
      .page-head h1{font-size:22px;}
      .page-head p{font-size:12.5px;}
    }
    @media (prefers-reduced-motion:reduce){.tab-btn,.tab-btn .nv,.ch-chev,.ch-name{transition:none;}}
    .wxi{display:inline-flex;align-items:center;gap:1px;vertical-align:middle;}
    .wx{width:1.35em;height:1.35em;}
    .wx.wx-wind{width:1.1em;height:1.1em;}
    .ds-ci{display:flex;justify-content:center;}
    th .rl{width:1.25em;height:1.25em;vertical-align:-0.28em;margin-right:4px;color:var(--mut2);}
    td{padding-top:4px;padding-bottom:4px;}
    td.cc{position:relative;height:20px;padding:0;}
    .cf{position:absolute;inset:-2px -6px;border-radius:12px;filter:blur(5px);pointer-events:none;}
    .pd{width:1.05em;height:1.05em;vertical-align:-0.15em;margin-right:2px;}
    .pd0{color:#E3E7EC;} .pd1{color:#A9D6DC;} .pd2{color:#4FB1BE;} .pd3{color:#2F8794;}
    .pb{display:flex;align-items:center;justify-content:center;gap:4px;margin-top:3px;font-size:10px;font-weight:600;
      color:var(--mut2);font-variant-numeric:tabular-nums;}
    .pb i{width:6px;height:6px;border-radius:50%;box-shadow:inset 0 0 0 1px rgba(0,0,0,.12);}
    """

    # ---- Build combined tabbed HTML ----
    now_pt = datetime.now(ZoneInfo('America/Los_Angeles'))
    # '%A %B %-d, %Y %-I:%M %p %Z' without the Windows-incompatible "%-" codes
    now_str = f"{now_pt:%A %B} {now_pt.day}, {now_pt:%Y} {now_pt.hour % 12 or 12}:{now_pt:%M %p %Z}"
    updated_str = f"{now_pt:%a %b} {now_pt.day} · {now_pt.hour % 12 or 12}:{now_pt:%M %p %Z}"

    combined = f"""<!DOCTYPE html>
    <html><head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <link rel="manifest" href="manifest.webmanifest">
    <meta name="theme-color" content="#111317">
    {THEME_HEAD}
    <link rel="icon" type="image/png" sizes="192x192" href="icon-192.png">
    <link rel="apple-touch-icon" href="apple-touch-icon.png">
    <title>Oregon Weather Forecast — {now_str}</title>
    <link href="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.css" rel="stylesheet">
    <script src="https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.js"></script>
    <script>
    // on a touch screen every map takes two fingers to pan / zoom, so a swipe down the page scrolls
    // the page instead of getting stuck in a map (Mapbox shows a hint on a one-finger drag); dark mode: night maps
    {MAP_WRAP_JS}
    // the Chrome extension's "save" (#save=...): a background tab that only measures and keeps one trail
    // (trail_live.py) and is closed by the extension - no maps are created, so no Mapbox map loads
    window.WX_SAVE_ONLY=location.hash.indexOf('#save=')===0;
    if(window.WX_SAVE_ONLY&&window.mapboxgl){{mapboxgl.Map=function(){{throw new Error('save-only page: no maps');}};}}
    </script>
    <style>
    {merged_css}
    {tab_css}
    </style>
    </head>
    <body style="margin:0;padding:0;background:var(--page);">
    {WX_DEFS}
    <div class="shell">
    <nav class="side-nav" aria-label="Forecast sections">
      <div class="brand">Oregon Weather<small>Daily forecast</small></div>
      <button class="tab-btn active" onclick="showTab(0)"><svg class="nv" aria-hidden="true"><use href="#ri-city"/></svg><span class="nl">Cities</span><span class="ns">Cities</span></button>
      <button class="tab-btn" onclick="showTab(1)"><svg class="nv" aria-hidden="true"><use href="#ri-peak"/></svg><span class="nl">Volcanos</span><span class="ns">Volcanos</span></button>
      <button class="tab-btn" onclick="showTab(2)"><svg class="nv" aria-hidden="true"><use href="#ri-map"/></svg><span class="nl">Map</span><span class="ns">Map</span></button>
      <button class="tab-btn" onclick="showTab(3)"><svg class="nv" aria-hidden="true"><use href="#ri-lift"/></svg><span class="nl">Mt Hood</span><span class="ns">Mt Hood</span></button>
      <button class="tab-btn" onclick="showTab(4)"><svg class="nv" aria-hidden="true"><use href="#ri-route"/></svg><span class="nl">Trail Forecast</span><span class="ns">Trails</span></button>
      <button class="tab-btn" onclick="showTab(5)"><svg class="nv" aria-hidden="true"><use href="#ri-target"/></svg><span class="nl">Accuracy</span><span class="ns">Accuracy</span></button>
      <button class="tab-btn" onclick="showTab(6)"><svg class="nv" aria-hidden="true"><use href="#ri-areas"/></svg><span class="nl">Trail Sections</span><span class="ns">Sections</span></button>
      <div class="updated"><b>Updated</b>{updated_str}</div>
      <button class="theme-tg" type="button" onclick="wxThemeToggle()" aria-label="Switch light / dark mode"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg><span>Light / dark</span></button>
    </nav>
    <main class="main">
    <div class="page-section" id="page0">
      <header class="page-head ph-split"><div><h1>Cities</h1><p>{len(CITIES)} towns across Oregon and Washington \u00B7 click a city for its forecast \u00B7 search the map for any other town</p></div>
        <div class="city-sun" id="city-sun" aria-live="polite"></div></header>
      {c_body}</div>
    <div class="page-section" id="page1" style="display:none" data-init="trailsShown">
      <header class="page-head"><h1>Volcanos</h1><p>{len(MOUNTAINS)} peaks from Mt. Baker to Crater Lake, the Olympics to the Wallowas \u00B7 pick a mountain, then summit, mid or base</p></header>
      {trails_body}</div>
    <div class="page-section" id="page2" style="display:none" data-init="initRegionMap">
      <header class="page-head"><h1>Map</h1><p>Oregon and Washington \u00B7 temperature, new snow and wind gusts at every elevation, plus air quality \u00B7 your saved hikes and MTB trails (Trails), any of them one click from Trail Forecast \u00B7 drag, zoom and tilt, hover for values</p></header>
      <div class="rmap-row">
      <div class="rmap-wrap">
        <div id="regionmap"></div>
        {region_ctl}
      </div>
      {trail_explorer.TRAILS_PANEL_HTML}
      </div>
      <p class="acc-foot">National Weather Service forecast every {region.CELL_KM:g} km, evaluated at each spot's real elevation: NWS temperature, dew point, gusts and sky cover near the ground, joined to GFS upper-air levels aloft. New snow: NWS precipitation for its first ~3 days (our SNOTEL-tuned model blend after that) with wet-bulb rain/snow. Gusts rise to the GFS free-air wind \u00D7{region.GUST_FACTOR} on exposed ridges; sheltered and forested terrain sees less. Radar: NOAA HRRR for 18 h, then precipitation drawn radar-style.</p>
    </div>
    <div class="page-section" id="page3" style="display:none" data-lazy="hood">
      <header class="page-head"><h1>Mt Hood Meadows</h1><p>Meadows Base, Top of Blue and Top of Cascade \u00B7 next 24 hours, cameras and terrain layers \u00B7 10-day forecast below</p></header>
      {k_body}</div>
    <div class="page-section" id="page4" style="display:none" data-init="trailLiveShown">
      <header class="page-head"><h1>Trail Forecast</h1><p>Any trail: drop in its GPX (or send it from AllTrails or onX with the Chrome extension) for a base and peak forecast and the Map tab\u2019s layers in 3D \u00B7 computed live in your browser</p></header>
      {trail_live.TRAIL_PAGE_HTML.replace("__REGION_CTL__", region_ctl)}</div>
    <div class="page-section" id="page5" style="display:none">
      <header class="page-head"><h1>Forecast Accuracy</h1><p>How our precipitation forecasts compare with SNOTEL gauges near the mountains · re-scored and re-tuned every run</p></header>
      {verification.report_html(report)}</div>
    <div class="page-section" id="page6" style="display:none" data-init="sectionsShown">
      {sections.PAGE_HTML}</div>
    </main>
    </div>

    <script>
    // Maps are built the first time they're actually shown: Mapbox bills every map created,
    // so a visit that only looks at Cities shouldn't pay for the Trails and Mt Hood maps.
    // lazyMap(key, fn) queues fn; runLazy(key) runs that key's queue once, in a visible container.
    window.LAZY={{q:{{}},done:{{}}}};
    window.lazyMap=function(k,fn){{if(LAZY.done[k]){{fn();return;}}(LAZY.q[k]=LAZY.q[k]||[]).push(fn);}};
    window.runLazy=function(k){{LAZY.done[k]=true;var q=LAZY.q[k]||[];LAZY.q[k]=[];
      q.forEach(function(f){{try{{f();}}catch(e){{console.error(e);}}}});}};
    function showTab(idx) {{
      if(window.WxState)WxState.set('tab',idx);
      var was=document.getElementById('page'+idx);if(was&&was.style.display==='none')window.scrollTo(0,0);
      for(var i=0;i<document.querySelectorAll('.page-section').length;i++) {{
        var p=document.getElementById('page'+i);
        p.style.display=i===idx?'block':'none';
        document.querySelectorAll('.tab-btn')[i].classList.toggle('active', i===idx);
      }}
      // first view of a page builds its maps: data-init names a function, data-lazy a lazyMap key
      var pg=document.getElementById('page'+idx);
      if(pg&&pg.dataset.init&&window[pg.dataset.init]){{var f=pg.dataset.init;pg.dataset.init='';window[f]();}}
      if(pg&&pg.dataset.lazy){{window.runLazy(pg.dataset.lazy);}}
      setTimeout(function(){{ window.dispatchEvent(new Event('resize')); }}, 200);
    }}
    </script>

    """

    # Wrap each page's scripts in IIFEs to avoid 'var map' collisions between pages.
    # Expose toggle functions (used by onclick attrs) to window scope.
    def _wrap_iife(script_str):
        toggle_fns = re.findall(r'function\s+(toggle(?:Day_\w+|SkiDay)|showWp_\w+)\s*\(', script_str)
        exports = '\n'.join('window.' + fn + '=' + fn + ';' for fn in toggle_fns)
        return '(function(){\n' + script_str + '\n' + exports + '\n})();'

    combined += '<script>' + STATE_JS + '</script>\n'   # where you are in the page, kept through a refresh
    combined += '<script>' + CHARTS_LIB_JS + '</script>\n'   # the 24-hour chart panel, used by Cities, Trails and Mt Hood
    combined += '<script>' + CAMS_LIB_JS + '</script>\n'     # the camera view, used by Trails and Mt Hood
    combined += '<script>' + TERRAIN_LAYERS_JS + '</script>\n'   # terrain layers on a 3D map, Mt Hood and the trail page
    combined += '<script>' + trail_live.TRAIL_LIVE_JS + '</script>\n'   # the Trail Forecast tab's in-browser engine
    combined += '<script>' + trail_explorer.TRAILS_JS.replace('__TRAILS_VER__', str(int(time.time()))) + '</script>\n'   # the Map tab's Trails layer + panel
    combined += '<script>' + sections.JS.replace('__SECTIONS__', sections.sections_json()) + '</script>\n'   # the Trail Sections tab (uses WxMine)
    for s in c_scripts:
        combined += '<script>' + _wrap_iife(s) + '</script>\n'
    for s in trails_scripts:
        combined += '<script>' + _wrap_iife(s) + '</script>\n'
    for s in k_scripts:
        combined += '<script>' + _wrap_iife(s) + '</script>\n'
    combined += '<script>' + RADAR_JS + '</script>\n'
    combined += '<script>' + (REGION_JS.replace("__DATA__", json.dumps(region_data, separators=(",", ":")))
                              .replace("__TOKEN__", MAPBOX_TOKEN)
                              .replace("__FIRES__", json.dumps(fire_data, separators=(",", ":")))
                              .replace("__SMOKE__", json.dumps(smoke_data, separators=(",", ":")))) + '</script>\n'

    combined += '<script>' + RELOAD_JS.replace("__BUILD__", str(BUILD_ID)) + '</script>\n'
    combined += ('<script>(function(){var t=window.WxState&&WxState.get("tab");'
                 'if(typeof t==="number"&&t>0&&!location.hash&&document.getElementById("page"+t))showTab(t);})();</script>\n')
    combined += '</body></html>'
    return combined


# Each build's id (its time); the build also writes it to docs/version.json. An open dashboard checks
# that file every 5 minutes: a newer build reloads a tab in the background, and shows a small notice
# in a tab you're looking at (so a reload never pulls the page out from under you).
# Dark mode (owner, 2026-10-23: dark by default, a sun/moon toggle for light, remembered per device in
# localStorage 'wx-theme'). Colours throughout are CSS variables (themeify pass): surfaces --page / --card /
# --card2 / --soft / --track, lines --line, text --ink / --ink2 / --mut / --mut2 / --faint / --zero, the
# "solid" chip/tooltip pair --solid / --solid-ink, the accent as text/lines --acc (lighter in dark; as a
# button fill it stays #525D45), accent tints --accbg..4, snow / rain text --snowink / --rainink. Data
# colours (temps, rain/snow/mix bars, gusts, AQI, trail grades) are literals on purpose. The theme is set
# before anything draws (no white flash); switching reloads, because the maps pick their style on creation.
THEME_HEAD = r"""<script>
(function(){var t='dark';try{t=localStorage.getItem('wx-theme')||'dark';}catch(e){}
  document.documentElement.setAttribute('data-theme',t);
  var m=document.querySelector('meta[name=theme-color]');if(m)m.content=t==='dark'?'#111317':'#FAFAFA';
  window.wxThemeToggle=function(){var n=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
    try{localStorage.setItem('wx-theme',n);}catch(e){}location.reload();};})();
</script>
<style>
:root{--page:#FAFAFA;--card:#FFFFFF;--card2:#F7F8FA;--soft:#F0F1F4;--track:#E3E5EA;--line:#DDE0E6;--zero:#C9CDD5;
  --faint:#9A9FAB;--mut2:#8A8F9C;--mut:#5A5F6B;--ink2:#3F4450;--ink:#111111;--solid:#111111;--solid-ink:#FFFFFF;
  --acc:#525D45;--accbg:#EBF0E6;--accbg2:#E0E8D9;--accbg3:#F5F7F2;--accbg4:#F0F4EC;--snowink:#7A5A99;--snowbg:#F5F1F8;
  --rainink:#0B6F7C;--glass:rgba(255,255,255,.92);--tide:#CFE6F2;--errink:#9B1C1C;--errbg:#FDF1F1;--bar:rgba(250,250,251,.97);color-scheme:light;}
html[data-theme=dark]{--page:#111317;--card:#1A1D22;--card2:#1F2329;--soft:#252A31;--track:#2C3139;--line:#343A44;--zero:#4B525D;
  --faint:#7D8593;--mut2:#949BA8;--mut:#B2B8C3;--ink2:#CBD0D8;--ink:#ECEFF3;--solid:#ECEFF3;--solid-ink:#111317;
  --acc:#A7BE8E;--accbg:#27301F;--accbg2:#303B27;--accbg3:#1E241B;--accbg4:#222A1D;--snowink:#BFA3DD;--snowbg:#2A2333;
  --rainink:#5FC6D3;--glass:rgba(26,29,34,.9);--tide:#2A5870;--errink:#F2A0A0;--errbg:#3A1F22;--bar:rgba(22,24,29,.97);color-scheme:dark;}
html[data-theme=dark] body{background:var(--page);color:var(--ink);}
html[data-theme=dark] .mapboxgl-popup-content{background:var(--card);color:var(--ink);box-shadow:0 2px 10px rgba(0,0,0,.5);}
html[data-theme=dark] .mapboxgl-popup-anchor-top .mapboxgl-popup-tip,html[data-theme=dark] .mapboxgl-popup-anchor-top-left .mapboxgl-popup-tip,html[data-theme=dark] .mapboxgl-popup-anchor-top-right .mapboxgl-popup-tip{border-bottom-color:var(--card);}
html[data-theme=dark] .mapboxgl-popup-anchor-bottom .mapboxgl-popup-tip,html[data-theme=dark] .mapboxgl-popup-anchor-bottom-left .mapboxgl-popup-tip,html[data-theme=dark] .mapboxgl-popup-anchor-bottom-right .mapboxgl-popup-tip{border-top-color:var(--card);}
html[data-theme=dark] .mapboxgl-popup-anchor-left .mapboxgl-popup-tip{border-right-color:var(--card);}
html[data-theme=dark] .mapboxgl-popup-anchor-right .mapboxgl-popup-tip{border-left-color:var(--card);}
html[data-theme=dark] .mapboxgl-popup-close-button{color:var(--mut);}
html[data-theme=dark] .mapboxgl-ctrl-group{background:var(--card);}
html[data-theme=dark] .lyr-ctl .lyr-fire.active{background:#3A221C;color:#F2A491;}
html[data-theme=dark] .lyr-ctl .lyr-trl.active{background:#2C2238;color:#C9B0EE;}
html[data-theme=dark] .mapboxgl-ctrl-group button+button{border-top-color:var(--line);}
html[data-theme=dark] .mapboxgl-ctrl-group button .mapboxgl-ctrl-icon{filter:invert(1);}
html[data-theme=dark] .mapboxgl-ctrl-attrib{background:rgba(17,19,23,.6);}
html[data-theme=dark] .mapboxgl-ctrl-attrib a{color:var(--mut);}
.theme-tg{display:flex;align-items:center;gap:8px;margin:10px 10px 0;padding:7px 10px;border:1px solid var(--line);border-radius:9px;
  background:var(--card);color:var(--mut);font:inherit;font-size:12px;font-weight:600;cursor:pointer;}
.theme-tg:hover{color:var(--ink);border-color:var(--acc);}
.theme-tg svg{width:15px;height:15px;}
@media (max-width:760px){.theme-tg{position:fixed;right:12px;bottom:calc(76px + env(safe-area-inset-bottom,0px));z-index:40;margin:0;
  width:38px;height:38px;padding:0;justify-content:center;border-radius:50%;box-shadow:0 2px 8px rgba(0,0,0,.25);}
  .theme-tg span{display:none;}}
</style>"""
# Every map goes through this: two-finger pan on touch screens, and in dark mode the night map (Mapbox
# dark-v11) with our own hillshade under the roads and labels, so mountains still read.
MAP_WRAP_JS = r"""
if(window.mapboxgl){
  var _M=mapboxgl.Map,coarse=window.matchMedia&&matchMedia('(pointer:coarse)').matches,
      dark=document.documentElement.getAttribute('data-theme')==='dark';
  mapboxgl.Map=function(o){
    o=Object.assign(coarse?{cooperativeGestures:true}:{},o);
    if(dark&&typeof o.style==='string'&&/styles\/mapbox\/(outdoors|streets)-v12/.test(o.style))o.style='mapbox://styles/mapbox/dark-v11';
    var m=new _M(o);
    if(dark)m.on('style.load',function(){
      if(m.getSource('wx-hs'))return;
      m.addSource('wx-hs',{type:'raster-dem',url:'mapbox://mapbox.mapbox-terrain-dem-v1',tileSize:512});
      var before;m.getStyle().layers.some(function(l){if(l.type==='line'||l.type==='symbol'){before=l.id;return true;}});
      m.addLayer({id:'wx-hillshade',type:'hillshade',source:'wx-hs',paint:{'hillshade-exaggeration':0.55,
        'hillshade-shadow-color':'#000000','hillshade-highlight-color':'#4A5363','hillshade-accent-color':'#151A21'}},before);});
    return m;};
  mapboxgl.Map.prototype=_M.prototype;
}"""


BUILD_ID = int(time.time())
# Where you are in the page (owner, 2026-10-13): the tab, the city / searched town, the day clicked, the
# volcano + elevation, the Mt Hood lift, the Map tab's layer and view. Kept in sessionStorage: it survives a
# refresh and the hourly auto-reload, but a fresh open of the app starts clean. Restored by each page's script.
STATE_JS = r"""
window.WxState=(function(){var K='wx-view',o={};
  try{o=JSON.parse(sessionStorage.getItem(K)||'{}')||{};}catch(e){o={};}
  return{get:function(k){return o[k];},has:function(k){return k in o;},
    set:function(k,v){if(v===undefined||v===null)delete o[k];else o[k]=v;try{sessionStorage.setItem(K,JSON.stringify(o));}catch(e){}}};})();
// a day clicked in a table is only kept on the same date (index 2 means something else tomorrow)
window.WxState.today=new Date().toDateString();
"""
WIDGET = {}   # home-screen widgets (widgets.py): Portland's days, Meadows Base past + forecast snow
NEWS = {}     # the daily Mt Hood email (newsletter.py): each lift's days, past snow, Temira, Chris's video
RELOAD_JS = r"""
(function(){
var BUILD=__BUILD__,note=null;
function check(){
  fetch('version.json?t='+Date.now(),{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(v){
    if(!v||!(v.build>BUILD))return;
    if(document.hidden){location.reload();return;}
    if(note)return;
    note=document.createElement('div');note.className='wx-newer';
    note.innerHTML='Newer forecast available <button type="button">Reload</button><button type="button" aria-label="Dismiss">\u00d7</button>';
    var b=note.querySelectorAll('button');b[0].onclick=function(){location.reload();};b[1].onclick=function(){note.remove();};
    document.body.appendChild(note);}).catch(function(){});}
setInterval(check,5*60000);
document.addEventListener('visibilitychange',function(){if(!document.hidden)check();});
var st=document.createElement('style');
st.textContent='.wx-newer{position:fixed;right:16px;bottom:16px;z-index:50;display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;background:var(--solid);color:var(--solid-ink);font:13px/1.3 "Helvetica Neue",Arial,sans-serif;box-shadow:0 6px 20px rgba(0,0,0,.25)}'
  +'.wx-newer button{border:0;border-radius:6px;padding:5px 10px;font:inherit;font-weight:700;cursor:pointer;background:#525D45;color:#fff}'
  +'.wx-newer button+button{background:none;color:var(--zero);padding:2px 4px;font-size:16px}'
  +'@media (max-width:760px){.wx-newer{right:12px;left:12px;bottom:calc(72px + env(safe-area-inset-bottom,0px));justify-content:space-between}}';   // above the tab bar
document.head.appendChild(st);
// installed as an app (owner, 2026-10-12): the service worker keeps the last good copy for offline use
if('serviceWorker' in navigator)addEventListener('load',function(){navigator.serviceWorker.register('sw.js').catch(function(){});});
})();
"""


_T0 = time.time()


def stage(msg):
    """Timestamped build-log line, so a slow run shows where the time went."""
    t = int(time.time() - _T0)
    print(f"[{t // 60:02d}:{t % 60:02d}] {msg}  ({http_cache.progress()})", flush=True)


def _heartbeat():
    while True:
        time.sleep(60)
        stage("...still working")


def main():
    threading.Thread(target=_heartbeat, daemon=True).start()
    html_out = build_dashboard()
    stage("Done")
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        f.write(html_out)
    with open(os.path.join(os.path.dirname(OUTPUT_PATH), "version.json"), "w", encoding="utf-8") as f:
        json.dump({"build": BUILD_ID}, f)   # what open dashboards check to know a newer build is out
    app_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app")   # the installable app's files
    for fn in os.listdir(app_dir):
        shutil.copyfile(os.path.join(app_dir, fn), os.path.join(os.path.dirname(OUTPUT_PATH), fn))
    hood3d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hood3d")   # the Mt Hood picture (tools/hood_art.py)
    if os.path.isdir(hood3d):
        shutil.copytree(hood3d, os.path.join(os.path.dirname(OUTPUT_PATH), "hood3d"), dirs_exist_ok=True)
    if WIDGET.get("city_days") and WIDGET.get("hood_fut"):
        widgets.render(os.path.dirname(OUTPUT_PATH), WIDGET["city_days"], WIDGET.get("hood_past", []), WIDGET["hood_fut"],
                       datetime.now(ZoneInfo("America/Los_Angeles")).date(), WIDGET.get("city_hrs"), WIDGET.get("city_sun"),
                       datetime.now(ZoneInfo("America/Los_Angeles")).replace(tzinfo=None))
    if NEWS.get("hood"):   # what newsletter.py sends (after the 6 AM build, tools/publish.sh)
        os.makedirs(".cache", exist_ok=True)
        with open(os.path.join(".cache", "newsletter_data.json"), "w", encoding="utf-8") as f:
            json.dump(NEWS, f)
    print(f"Wrote {OUTPUT_PATH} ({len(html_out) / 1024:.0f} KB)")
    print(f"API usage: {http_cache.summary()}")


if __name__ == "__main__":
    main()
