#!/usr/bin/env python3
"""xAI news sitemap check for the twice-monthly 'xAI news review for the bot team' routine.

x.ai now 308-redirects to spacexsi.com, so we follow redirects. Compares sitemap /news/<slug> entries
(lastmod) to a local state file and prints only NEW or UPDATED posts. Read-only HTTP GETs.

  xai_news_check.py                 -> print new/updated posts since last run, then record them
  xai_news_check.py --seed          -> record everything currently listed as seen; print nothing new
  xai_news_check.py --dry-run       -> do not write state
  xai_news_check.py --since DATE    -> treat posts with lastmod < DATE as already seen (first-run baseline)
  xai_news_check.py --crosscheck    -> also scrape the /news index page for slugs missing from the sitemap
  xai_news_check.py --state FILE    -> state path (default: ./xai_news_state.json beside this script)
Output: 'NO_NEW_POSTS' (routine should end quietly) or 'NEW_POSTS <n>' followed by one line per post:
  <lastmod-date>\t<url>\t(new|updated)
Exit 0 on success, 2 if the sitemap could not be fetched (routine should report that, not stay silent).
"""
import json, os, re, sys, urllib.request

D = os.path.dirname(os.path.abspath(__file__))
SITEMAP = "https://x.ai/sitemap.xml"
INDEX = "https://x.ai/news"
UA = "Mozilla/5.0 (xai-news-check/1.0)"

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")

def parse_sitemap(xml):
    out = {}
    for m in re.finditer(r"<url>(.*?)</url>", xml, re.S):
        blk = m.group(1)
        loc = re.search(r"<loc>([^<]+)</loc>", blk)
        if not loc: continue
        u = loc.group(1).strip()
        if not re.search(r"/news/[^/]+$", u): continue      # posts only, not the /news index
        lm = re.search(r"<lastmod>([^<]+)</lastmod>", blk)
        out[u] = (lm.group(1)[:10] if lm else "")
    return out

def main(argv):
    arg = lambda k, d=None: argv[argv.index(k) + 1] if k in argv else d
    state_path = arg("--state", os.path.join(D, "xai_news_state.json"))
    since = arg("--since")
    try:
        cur = parse_sitemap(fetch(SITEMAP))
    except Exception as e:
        print(f"SITEMAP_FETCH_FAILED {type(e).__name__}: {e}"); return 2
    if not cur:
        print("SITEMAP_PARSED_EMPTY (format changed?)"); return 2
    seen = json.load(open(state_path))["seen"] if os.path.exists(state_path) else None
    if seen is None:
        seen = {u: lm for u, lm in cur.items() if since and lm and lm < since} if since else {}
        if "--seed" not in argv and not since:
            print("NOTE first run with no state and no --since: every post will be reported; use --seed to baseline.", file=sys.stderr)
    if "--seed" in argv:
        new = []; seen = dict(cur)
    else:
        new = [(lm, u, "new" if u not in seen else "updated") for u, lm in cur.items() if u not in seen or seen[u] != lm]
        new.sort(reverse=True)
        for _, u, _k in new: seen[u] = cur[u]
    extra = []
    if "--crosscheck" in argv:
        try:
            html = fetch(INDEX)
            slugs = set(re.findall(r'href="(?:https?://[^"/]*)?/news/([a-z0-9][a-z0-9-]*)"', html))
            known = {u.rsplit("/", 1)[1] for u in cur}
            extra = sorted(slugs - known)
        except Exception as e:
            print(f"CROSSCHECK_FAILED {e}", file=sys.stderr)
    if "--dry-run" not in argv:
        json.dump({"seen": seen, "checked": __import__("datetime").datetime.now().isoformat(timespec="seconds")}, open(state_path, "w"), indent=1)
    if new or extra:
        print(f"NEW_POSTS {len(new) + len(extra)}")
        for lm, u, k in new: print(f"{lm}\t{u}\t({k})")
        for s in extra: print(f"?\thttps://x.ai/news/{s}\t(on index page, missing from sitemap)")
    else:
        print("NO_NEW_POSTS")
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
