import os
#!/usr/bin/env python3
"""Thursday heartbeat site checks (deterministic part). Read-only GETs.

For each site: HTTP status after redirects, final URL, response ms, <title>, noindex flag (meta + X-Robots-Tag),
sitemap.xml status + URL count, TLS cert days-to-expiry. Prints 'HEARTBEAT OK' or 'HEARTBEAT PROBLEMS: ...'.
Judgment (is noindex intended? did copy change?) stays with the routine; it only needs to read output on PROBLEMS.
  site_heartbeat.py [--json] [--sites a.com,b.com]
Defaults come from SITES below (edit when a site is added). Exit 0 ok, 1 problems.
"""
import json, re, socket, ssl, sys, time, urllib.request, datetime as dt

SITES = [s.strip() for s in os.environ.get("HEARTBEAT_SITES", "https://example.com").split(",") if s.strip()]
UA = "Mozilla/5.0 (site-heartbeat/1.0)"
WARN_CERT_DAYS, WARN_MS = 14, 4000

def fetch(url):
    t = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(400000).decode("utf-8", "replace")
            return r.status, r.geturl(), int((time.time() - t) * 1000), dict(r.headers), body
    except urllib.error.HTTPError as e:
        return e.code, url, int((time.time() - t) * 1000), dict(e.headers), ""
    except Exception as e:
        return 0, url, int((time.time() - t) * 1000), {}, f"{type(e).__name__}: {e}"

def cert_days(host):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=10) as s, ctx.wrap_socket(s, server_hostname=host) as ss:
        exp = dt.datetime.strptime(ss.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z")
        return (exp - dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)).days

def check(site):
    host = site.split("//")[1].split("/")[0]
    st, final, ms, hdr, body = fetch(site)
    r = {"site": site, "status": st, "final_url": final, "ms": ms, "problems": []}
    if st != 200: r["problems"].append(f"status {st}" + (f" ({body})" if st == 0 else ""))
    if ms > WARN_MS: r["problems"].append(f"slow {ms}ms")
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    r["title"] = re.sub(r"\s+", " ", m.group(1)).strip() if m else None
    if st == 200 and not r["title"]: r["problems"].append("no <title>")
    meta = re.search(r'<meta[^>]+name=["\']robots["\'][^>]*content=["\']([^"\']+)', body, re.I)
    r["noindex"] = bool((meta and "noindex" in meta.group(1).lower()) or "noindex" in hdr.get("X-Robots-Tag", "").lower())
    s2, _, _, _, sx = fetch(site.rstrip("/") + "/sitemap.xml")
    r["sitemap"] = {"status": s2, "urls": len(re.findall(r"<loc>", sx)) if s2 == 200 else 0}
    if s2 != 200: r["problems"].append(f"sitemap status {s2}")
    try:
        r["cert_days"] = cert_days(host)
        if r["cert_days"] < WARN_CERT_DAYS: r["problems"].append(f"cert expires in {r['cert_days']}d")
    except Exception as e:
        r["problems"].append(f"tls check failed: {e}")
    return r

def main(argv):
    sites = SITES
    if "--sites" in argv:
        sites = ["https://" + s.strip().replace("https://", "") for s in argv[argv.index("--sites") + 1].split(",")]
    t0 = time.time()
    res = [check(s) for s in sites]
    if "--json" in argv: print(json.dumps(res, indent=1))
    else:
        for r in res:
            print(f"{r['site']}: {r['status']} {r['ms']}ms title={r['title']!r} noindex={r['noindex']} sitemap={r['sitemap']} cert_days={r.get('cert_days')}")
    bad = [(r["site"], r["problems"]) for r in res if r["problems"]]
    print(f"HEARTBEAT {'PROBLEMS: ' + str(bad) if bad else 'OK'} ({time.time() - t0:.1f}s)")
    return 1 if bad else 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
