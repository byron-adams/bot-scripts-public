#!/usr/bin/env python3
"""Morning-brief data fetch: weather (NWS, optional Tempest) + market close/futures/oil/BTC.

Deterministic, no judgment, no LLM. Read-only HTTP GETs to public endpoints.
  python3 brief_fetch.py            -> human-readable block (paste-ready facts)
  python3 brief_fetch.py --json     -> JSON
Env (all optional):
  TEMPEST_TOKEN   WeatherFlow personal token for your Tempest station (TEMPEST_STATION_ID). If unset, Tempest is skipped
                  and reported as 'not configured' (tokens are read from environment variables).
Exit code 0 even if one source fails (the failure is printed per section); 2 if every source failed.
"""
import json, os, sys, time, urllib.request, urllib.parse, datetime as dt

LAT = float(os.environ.get("WEATHER_LAT", "47.6062"))
LON = float(os.environ.get("WEATHER_LON", "-122.3321"))
STATION = int(os.environ.get("TEMPEST_STATION_ID", "0"))  # Set TEMPEST_STATION_ID in env
UA = os.environ.get("BRIEF_USER_AGENT", "brief-fetch/1.0 (contact@example.com)")

def get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def c2f(c): return None if c is None else round(c * 9 / 5 + 32)
def ms2mph(v): return None if v is None else round(v * 2.23694)

def nws():
    out = {}
    pt = get(f"https://api.weather.gov/points/{LAT},{LON}")["properties"]
    fc = get(pt["forecast"])["properties"]["periods"][:4]
    out["forecast"] = [{"name": p["name"], "temp": p["temperature"], "unit": p["temperatureUnit"],
                        "wind": p["windSpeed"] + " " + p["windDirection"], "pop": (p.get("probabilityOfPrecipitation") or {}).get("value"),
                        "short": p["shortForecast"]} for p in fc]
    al = get(f"https://api.weather.gov/alerts/active?point={LAT},{LON}")["features"]
    out["alerts"] = [{"event": a["properties"]["event"], "headline": a["properties"].get("headline"),
                      "ends": a["properties"].get("ends") or a["properties"].get("expires")} for a in al]
    try:
        st = get(pt["observationStations"])["features"][0]["properties"]["stationIdentifier"]
        ob = get(f"https://api.weather.gov/stations/{st}/observations/latest")["properties"]
        out["observation"] = {"station": st, "time": ob["timestamp"], "desc": ob.get("textDescription"),
                              "temp_f": c2f(ob["temperature"]["value"]), "wind_mph": ms2mph(ob["windSpeed"]["value"] and ob["windSpeed"]["value"] / 3.6 if ob["windSpeed"].get("unitCode", "").endswith("km_h-1") else ob["windSpeed"]["value"])}
    except Exception as e:
        out["observation_error"] = str(e)
    return out

def tempest():
    tok = os.environ.get("TEMPEST_TOKEN")
    if not tok:
        return {"status": "not configured (no TEMPEST_TOKEN); use NWS or the Tempest connector in the routine"}
    d = get(f"https://swd.weatherflow.com/swd/rest/observations/station/{STATION}?token={urllib.parse.quote(tok)}")
    obs = (d.get("obs") or [None])[0]
    if not obs:
        return {"status": "station reporting no observations"}
    age_min = round((time.time() - obs["timestamp"]) / 60)
    return {"age_min": age_min, "stale": age_min > 90, "temp_f": c2f(obs.get("air_temperature")),
            "humidity": obs.get("relative_humidity"), "wind_mph": ms2mph(obs.get("wind_avg")),
            "gust_mph": ms2mph(obs.get("wind_gust"))}

SYMS = {"Dow": "^DJI", "S&P 500": "^GSPC", "Nasdaq": "^IXIC", "Brent": "BZ=F", "WTI": "CL=F", "Bitcoin": "BTC-USD",
        "S&P fut": "ES=F", "Dow fut": "YM=F", "Nasdaq-100 fut": "NQ=F"}

def chart(sym):
    d = get("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym) + "?range=10d&interval=1d")
    r = d["chart"]["result"][0]
    ts, cl = r["timestamp"], r["indicators"]["quote"][0]["close"]
    rows = [(dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=r["meta"].get("gmtoffset", 0) / 3600))).date().isoformat(), c)
            for t, c in zip(ts, cl) if c is not None]
    return r["meta"], rows

def markets():
    out = {}
    today = dt.date.today().isoformat()
    for name, sym in SYMS.items():
        try:
            meta, rows = chart(sym)
            live = meta.get("regularMarketPrice")
            # last COMPLETED session = last row dated before today's market date (or last row if market is closed)
            market_open_today = rows and rows[-1][0] == today and meta.get("marketState", "") in ("REGULAR", "PRE", "")
            done = rows[:-1] if (rows and rows[-1][0] == today) else rows
            last, prev = done[-1], done[-2]
            out[name] = {"symbol": sym, "close_date": last[0], "close": round(last[1], 2),
                         "chg_pct": round((last[1] / prev[1] - 1) * 100, 2), "live": live,
                         "live_vs_last_close_pct": None if live is None else round((live / last[1] - 1) * 100, 2)}
        except Exception as e:
            out[name] = {"symbol": sym, "error": str(e)}
    return out

def run(fn):
    try: return fn()
    except Exception as e: return {"error": f"{type(e).__name__}: {e}"}

def main():
    t0 = time.time()
    res = {"fetched_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "nws": run(nws), "tempest": run(tempest), "markets": run(markets)}
    res["elapsed_s"] = round(time.time() - t0, 2)
    if "--json" in sys.argv:
        print(json.dumps(res, indent=1)); 
    else:
        n = res["nws"]
        print(f"# Brief data fetched {res['fetched_at']} ({res['elapsed_s']}s)")
        print("## Weather (NWS)")
        if "error" in n: print("  NWS ERROR:", n["error"])
        else:
            for p in n["forecast"][:3]: print(f"  {p['name']}: {p['temp']}{p['unit']}, {p['short']}, wind {p['wind']}, rain chance {p['pop']}%")
            print("  Alerts:", "; ".join(a["event"] for a in n["alerts"]) or "none")
            if "observation" in n: print("  Nearest obs:", n["observation"])
        print(f"## Tempest {STATION}:", res["tempest"])
        print("## Markets (last completed session)")
        m = res["markets"]
        for k, v in m.items():
            if "error" in v: print(f"  {k}: ERROR {v['error']}")
            else: print(f"  {k}: {v['close']:,} ({v['chg_pct']:+}%) close {v['close_date']}; live {v['live']} ({v['live_vs_last_close_pct']:+}% vs close)")
    ok = [("error" not in res["nws"]), ("error" not in res["markets"])]
    sys.exit(0 if any(ok) else 2)

if __name__ == "__main__":
    main()
