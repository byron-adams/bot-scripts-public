import os
#!/usr/bin/env python3
"""Generic leads reply checker. Reads only local files; sends nothing.
  config <sheet_read_file>   rebuild watch list from Leads tab read (ranges A1:B60 and J1:K60)
  query                      print the Gmail search query
  filter <gmail_result_file> [--seed]   print NEW messages as JSON (and record them as seen)
"""
import json, re, sys, csv, io, os
D = os.path.dirname(os.path.abspath(__file__))
CFG, STATE = os.path.join(D, "config.json"), os.path.join(D, "state.json")
FREEMAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com"}
SKIP_STATUS = ("paused", "disqualified")

def load_json(path):
    t = open(path).read(); i = t.find("{")
    return json.loads(t[i:t.rfind("}") + 1], strict=False)

def cmd_config(path):
    d = load_json(path)
    a = list(csv.reader(io.StringIO(d["ranges"][0]["content"])))
    b = list(csv.reader(io.StringIO(d["ranges"][1]["content"])))
    watch = {}
    for n, (x, y) in enumerate(zip(a, b), start=1):
        if n == 1 or not x or not y: continue
        status = (y[1] if len(y) > 1 else "").lower()
        if status.startswith(SKIP_STATUS): continue
        for e in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", y[0]):
            e = e.lower(); dom = e.split("@")[1]
            key = e if dom in FREEMAIL else dom
            watch[key] = {"lead": x[0], "company": x[1], "row": n}
    form_email = os.environ.get("WATCH_FORM_EMAIL", "leads@example.com")
    watch[form_email] = {"lead": "FORM", "company": f"{form_email} form", "row": None}
    json.dump({"watch": watch}, open(CFG, "w"), indent=1)
    print(f"{len(watch)} watched senders written to {CFG}")

def cmd_query():
    w = json.load(open(CFG))["watch"]
    print("newer_than:4d -from:me -in:sent -in:drafts {" + " ".join(f"from:{k}" for k in sorted(w)) + "}")

def cmd_filter(path, seed=False):
    w = json.load(open(CFG))["watch"]
    st = json.load(open(STATE)) if os.path.exists(STATE) else {"seen": []}
    seen = set(st["seen"]); new = []
    for m in load_json(path).get("messages", []):
        mid = m.get("id") or m.get("messageId")
        if not mid or mid in seen: continue
        frm = str(m.get("from", "")).lower()
        addr = (re.findall(r"[\w.+-]+@[\w.-]+", frm) or [""])[0]
        hit = w.get(addr) or w.get(addr.split("@")[-1])
        new.append({"id": mid, "threadId": m.get("threadId"), "from": m.get("from"), "date": m.get("date"),
                    "subject": m.get("subject"), "lead": hit})
        seen.add(mid)
    st["seen"] = sorted(seen)[-500:]
    json.dump(st, open(STATE, "w"), indent=1)
    print(json.dumps({"seeded" if seed else "new": new}, indent=1))

if __name__ == "__main__":
    c = sys.argv[1]
    if c == "config": cmd_config(sys.argv[2])
    elif c == "query": cmd_query()
    elif c == "filter": cmd_filter(sys.argv[2], "--seed" in sys.argv)
