#!/usr/bin/env python3
"""Turn a Trail Life Connect roster CSV export into the troop roster/label sheet.

Usage:
  python3 connect_roster.py EXPORT.csv [-o roster.csv] [--xlsx roster.xlsx]
                            [--names-from previous_roster.csv]

Output columns: First Name, Last Name, Patrol Level, Roster ID, Label
- Youth only (Youth column = Yes/Y/True, or rows that have a Current Level).
- Patrol from "Current Level"; order Fox, Hawk, Mountain Lion, Navigator, Adventurer.
- Within a patrol, sort by last name then first name; IDs F-1.., H-1.., M-, N-, A-.
- First name = Nickname if set, else First Name (first letter capitalized).
- --names-from keeps the display names from an earlier roster, matched by last name
  + first initial, so boys keep the names the leaders already use.
Names and contacts stay in the files; the script prints only counts.
"""
import argparse, csv, sys
from collections import Counter

ORDER = [("Fox", "F"), ("Hawk", "H"), ("Mountain Lion", "M"), ("Navigator", "N"), ("Adventurer", "A")]
PREFIX = dict(ORDER)
HEAD = ["First Name", "Last Name", "Patrol Level", "Roster ID", "Label"]

def cap(s):
    s = (s or "").strip()
    return s[:1].upper() + s[1:] if s else s

def is_youth(r):
    y = (r.get("Youth") or "").strip().lower()
    if y:
        return y in ("yes", "y", "true", "1", "x")
    return bool((r.get("Current Level") or "").strip())

def load_prev(path):
    m = {}
    if not path:
        return m
    for r in csv.DictReader(open(path, newline="", encoding="utf-8-sig")):
        key = (r["Last Name"].strip().lower(), r["First Name"].strip()[:1].lower())
        m.setdefault(key, []).append(r["First Name"].strip())
    return m

def build(export, prev):
    rows, skipped = [], Counter()
    for r in csv.DictReader(open(export, newline="", encoding="utf-8-sig")):
        if not is_youth(r):
            skipped["adult"] += 1; continue
        lvl = (r.get("Current Level") or "").strip()
        lvl = lvl[:-1] if lvl.endswith("s") and lvl[:-1] in PREFIX else lvl
        if lvl not in PREFIX:
            skipped[f"level:{lvl or 'blank'}"] += 1; continue
        last = cap(r.get("Last Name"))
        first = cap(r.get("Nickname")) or cap(r.get("First Name"))
        cands = prev.get((last.lower(), cap(r.get("First Name"))[:1].lower()), [])
        if len(cands) == 1:
            first = cands[0]
        rows.append([first, last, lvl])
    out = []
    for lvl, p in ORDER:
        grp = sorted([x for x in rows if x[2] == lvl], key=lambda x: (x[1].lower(), x[0].lower()))
        for i, (f, l, lv) in enumerate(grp, 1):
            rid = f"{p}-{i}"
            out.append([f, l, lv, rid, f"{rid} {f}"])
    return out, skipped

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export"); ap.add_argument("-o", "--out", default="roster.csv")
    ap.add_argument("--xlsx"); ap.add_argument("--names-from")
    a = ap.parse_args()
    out, skipped = build(a.export, load_prev(a.names_from))
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(HEAD); w.writerows(out)
    if a.xlsx:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook(); ws = wb.active; ws.title = "Roster"
        ws.append(HEAD); [ws.append(r) for r in out]
        for c in ws[1]: c.font = Font(bold=True)
        for col, wdt in zip("ABCDE", (14, 16, 15, 10, 20)): ws.column_dimensions[col].width = wdt
        ws.freeze_panes = "A2"; wb.save(a.xlsx)
    c = Counter(r[2] for r in out)
    print(f"{len(out)} youth: " + ", ".join(f"{c[l]} {l}" for l, _ in ORDER))
    if skipped: print("skipped:", dict(skipped))
    print("wrote", a.out, a.xlsx or "")

if __name__ == "__main__":
    main()
