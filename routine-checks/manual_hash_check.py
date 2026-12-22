#!/usr/bin/env python3
"""Monday manual hash check (scheduled routine). Deterministic replacement for the LLM re-hashing step.

Verifies MANIFEST.sha256 against manuals/*.md and, on mismatch, reports whether manuals/approved/<file>
still matches the manifest hash (so it is a safe restore source).
  manual_hash_check.py [MANUALS_DIR]            read-only; exit 0 = all match, 1 = mismatch/missing/unlisted
  manual_hash_check.py [MANUALS_DIR] --restore  copy approved/<file> over a mismatched manual ONLY when the approved copy matches the manifest
Default MANUALS_DIR: /cursor/stores/store-24244f33-599c-4328-8eb1-a0fb51bc1a25/chief-of-staff/manuals
Output (one line per file) then a summary line: 'MANUALS OK n/n' or 'MANUALS MISMATCH ...' -- the routine only needs to speak up on MISMATCH.
"""
import hashlib, os, shutil, sys

DEFAULT = "/cursor/stores/store-24244f33-599c-4328-8eb1-a0fb51bc1a25/chief-of-staff/manuals"

def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(65536), b""): h.update(b)
    return h.hexdigest()

def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    d = args[0] if args else DEFAULT
    man = {}
    for line in open(os.path.join(d, "MANIFEST.sha256")):
        line = line.strip()
        if line:
            h, name = line.split(None, 1); man[name.strip().lstrip("*")] = h
    bad, n = [], len(man)
    for name, want in sorted(man.items()):
        p = os.path.join(d, name)
        if not os.path.exists(p):
            print(f"MISSING   {name}"); bad.append(name); continue
        got = sha(p)
        if got == want: print(f"ok        {name}"); continue
        ap = os.path.join(d, "approved", name)
        approved_ok = os.path.exists(ap) and sha(ap) == want
        note = "approved copy matches manifest (restorable)" if approved_ok else "NO matching approved copy"
        print(f"MISMATCH  {name}  ({note})"); bad.append(name)
        if "--restore" in argv and approved_ok:
            shutil.copy2(ap, p); print(f"RESTORED  {name} from approved/")
    unlisted = sorted(f for f in os.listdir(d) if f.endswith(".md") and f not in man)
    for f in unlisted: print(f"UNLISTED  {f} (not in manifest)")
    if bad or unlisted:
        print(f"MANUALS MISMATCH bad={bad} unlisted={unlisted}"); return 1
    print(f"MANUALS OK {n}/{n}"); return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
