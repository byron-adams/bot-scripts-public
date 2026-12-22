#!/usr/bin/env python3
"""PDF package freeze-and-check.

Stdlib + Poppler (pdfinfo, pdftotext, pdftoppm). Scan every top-level PDF in a
package directory for review-copy labels and optional banned phrases, optionally
render pages for visual QA, freeze a hash manifest after a clean check, or
verify files against a previously written manifest.

Exit codes:
  0  check passed (no hits) / verify matched
  1  check found hits / verify found a mismatch
  2  usage error, missing tool, or unreadable input
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_LABELS = [
    "DRAFT",
    "REVIEW COPY",
    "review only",
    "PROPOSED",
    "working version",
    "TODO",
    "TK",
    "XXX",
    "[ ",
    "lorem",
]

METADATA_FIELDS = ("Title", "Subject", "Keywords")

# Short alphanumeric tokens get word boundaries so "TK" / "XXX" do not match
# inside longer words. All other phrases are case-insensitive substring matches
# with flexible whitespace (so a line break between words still hits).
_SHORT_TOKEN = re.compile(r"^[A-Za-z0-9]{1,3}$")


def fail(message: str, code: int = 2) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


def which_poppler() -> str | None:
    missing = [n for n in ("pdfinfo", "pdftotext", "pdftoppm") if shutil.which(n) is None]
    if missing:
        return "missing Poppler tool(s): " + ", ".join(missing) + " (install poppler-utils)"
    return None


def load_phrases(path: Path | None, default: list[str] | None = None) -> list[str]:
    if path is None:
        return list(default or [])
    if not path.is_file():
        raise FileNotFoundError(f"phrase list not found: {path}")
    phrases: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        phrase = line.strip()
        # Preserve the default "[ " pattern if a list file writes "[" or "[ ".
        if phrase == "[":
            phrase = "[ "
        phrases.append(phrase)
    return phrases


def compile_phrase(phrase: str) -> re.Pattern[str]:
    if phrase == "[ " or (phrase.startswith("[") and phrase.endswith(" ")):
        return re.compile(r"\[\s", re.IGNORECASE)
    parts = re.split(r"\s+", phrase.strip())
    if not parts or parts == [""]:
        raise ValueError(f"empty phrase: {phrase!r}")
    pat = r"\s+".join(re.escape(p) for p in parts)
    if len(parts) == 1 and _SHORT_TOKEN.fullmatch(parts[0]):
        pat = r"\b" + pat + r"\b"
    elif parts[0][0].isalnum() or parts[0][0] == "$":
        # '$84' should not match '$840'; alphanumeric phrases use a trailing
        # boundary when they end in a word character. Leading '$' is left as-is.
        if parts[0][0].isalnum():
            pat = r"\b" + pat
        if parts[-1][-1].isalnum():
            pat = pat + r"\b"
    return re.compile(pat, re.IGNORECASE)


def list_pdfs(package_dir: Path) -> list[Path]:
    return sorted(
        p for p in package_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def pdfinfo_data(path: Path) -> dict:
    proc = run_cmd(["pdfinfo", str(path)])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "pdfinfo failed").strip()
        raise RuntimeError(f"pdfinfo failed for {path.name}: {err}")
    fields: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip()
    try:
        pages = int(fields["Pages"])
    except (KeyError, ValueError) as exc:
        raise RuntimeError(f"could not read page count from pdfinfo for {path.name}") from exc
    title = fields.get("Title", "")
    subject = fields.get("Subject", "")
    keywords = fields.get("Keywords", "")
    return {
        "pages": pages,
        "title": title,
        "subject": subject,
        "keywords": keywords,
        "metadata": {
            "Title": title,
            "Subject": subject,
            "Keywords": keywords,
        },
    }


def pdftotext_pages(path: Path, mode: str) -> list[str]:
    proc = run_cmd(["pdftotext", mode, str(path), "-"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "pdftotext failed").strip()
        raise RuntimeError(f"pdftotext {mode} failed for {path.name}: {err}")
    parts = proc.stdout.split("\f")
    if parts and parts[-1] == "":
        parts = parts[:-1]
    return parts


def page_texts(path: Path, pages: int) -> list[str]:
    """Return one searchable string per page (pdftotext -raw, reading order)."""
    parts = pdftotext_pages(path, "-raw")
    if len(parts) < pages:
        parts = parts + [""] * (pages - len(parts))
    return parts[:pages]


def snippet_for(text: str, match: re.Match[str], width: int = 88) -> str:
    start, end = match.span()
    # Prefer a single-line window around the hit.
    window_start = max(0, start - width // 3)
    window_end = min(len(text), end + width // 2)
    chunk = re.sub(r"\s+", " ", text[window_start:window_end]).strip()
    if window_start > 0:
        chunk = "…" + chunk
    if window_end < len(text):
        chunk = chunk + "…"
    return chunk


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def iter_hits(text: str, phrases: list[tuple[str, re.Pattern[str]]]) -> list[dict]:
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for phrase, pattern in phrases:
        for match in pattern.finditer(text):
            snip = snippet_for(text, match)
            # Collapse the same occurrence extracted from both raw and layout text.
            key = (phrase.lower(), _norm(snip))
            if key in seen:
                continue
            seen.add(key)
            found.append(
                {
                    "phrase": phrase,
                    "start": match.start(),
                    "end": match.end(),
                    "matched": match.group(0),
                    "snippet": snip,
                }
            )
    found.sort(key=lambda h: (h["start"], h["phrase"]))
    return found


def inspect_pdf(
    path: Path,
    label_patterns: list[tuple[str, re.Pattern[str]]],
    banned_patterns: list[tuple[str, re.Pattern[str]]],
) -> dict:
    info = pdfinfo_data(path)
    bytes_ = path.stat().st_size
    digest = sha256_file(path)
    pages_text = page_texts(path, info["pages"])
    label_hits: list[dict] = []
    banned_hits: list[dict] = []

    for idx, text in enumerate(pages_text, start=1):
        for hit in iter_hits(text, label_patterns):
            label_hits.append({**hit, "where": f"page {idx}"})
        for hit in iter_hits(text, banned_patterns):
            banned_hits.append({**hit, "where": f"page {idx}"})

    for field in METADATA_FIELDS:
        value = info["metadata"].get(field) or ""
        if not value.strip():
            continue
        for hit in iter_hits(value, label_patterns):
            label_hits.append({**hit, "where": f"metadata {field}"})
        for hit in iter_hits(value, banned_patterns):
            banned_hits.append({**hit, "where": f"metadata {field}"})

    return {
        "name": path.name,
        "path": path,
        "bytes": bytes_,
        "pages": info["pages"],
        "sha256": digest,
        "metadata": info["metadata"],
        "label_hits": label_hits,
        "banned_hits": banned_hits,
    }


def shorten(name: str, width: int) -> str:
    if len(name) <= width:
        return name
    if width <= 3:
        return name[:width]
    return name[: width - 1] + "…"


def print_check_table(package_dir: Path, results: list[dict], labels_src: str, banned_src: str) -> None:
    print(f"PDF package check: {package_dir}")
    print(f"Labels: {labels_src}  |  Banned: {banned_src}")
    print()
    name_w = max(24, min(56, max((len(r["name"]) for r in results), default=24)))
    header = f"{'File':<{name_w}}  {'Pages':>5}  {'Bytes':>9}  {'Label':>5}  {'Banned':>6}"
    rule = f"{'-' * name_w}  {'-' * 5}  {'-' * 9}  {'-' * 5}  {'-' * 6}"
    print(header)
    print(rule)
    total_pages = total_bytes = total_label = total_banned = 0
    for row in results:
        total_pages += row["pages"]
        total_bytes += row["bytes"]
        total_label += len(row["label_hits"])
        total_banned += len(row["banned_hits"])
        print(
            f"{shorten(row['name'], name_w):<{name_w}}  "
            f"{row['pages']:>5}  {row['bytes']:>9}  "
            f"{len(row['label_hits']):>5}  {len(row['banned_hits']):>6}"
        )
    if results:
        print(rule)
        print(
            f"{len(results)} PDF(s)".ljust(name_w)
            + f"  {total_pages:>5}  {total_bytes:>9}  {total_label:>5}  {total_banned:>6}"
        )
    else:
        print("(no top-level PDFs)")


def print_hits(results: list[dict]) -> None:
    any_hits = any(r["label_hits"] or r["banned_hits"] for r in results)
    if not any_hits:
        return
    print()
    print("Hits:")
    for row in results:
        for kind, hits in (("label", row["label_hits"]), ("banned", row["banned_hits"])):
            for hit in hits:
                print(
                    f"  [{kind:<6}] {row['name']}  {hit['where']}  {hit['phrase']!r}"
                )
                print(f"           {hit['snippet']}")


def render_pdfs(package_dir: Path, pdfs: list[Path]) -> int:
    out_dir = package_dir / "renders"
    out_dir.mkdir(parents=True, exist_ok=True)
    if not pdfs:
        print(f"render: no PDFs to render under {package_dir}")
        return 0
    written = 0
    for pdf in pdfs:
        prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", pdf.stem).strip("_") or "page"
        dest = out_dir / prefix
        proc = run_cmd(["pdftoppm", "-png", "-r", "100", str(pdf), str(dest)])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "pdftoppm failed").strip()
            return fail(f"pdftoppm failed for {pdf.name}: {err}")
        produced = sorted(out_dir.glob(prefix + "-*.png")) + sorted(out_dir.glob(prefix + ".png"))
        written += len(produced)
        print(f"render: {pdf.name} -> {len(produced)} PNG(s) at 100 dpi under {out_dir}/")
    print(f"render: wrote {written} PNG(s) to {out_dir}/")
    return 0


def write_manifest(path: Path, results: list[dict]) -> None:
    created = datetime.now().astimezone().isoformat(timespec="seconds")
    payload = {
        "created": created,
        "files": [
            {
                "name": row["name"],
                "bytes": row["bytes"],
                "pages": row["pages"],
                "sha256": row["sha256"],
            }
            for row in results
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_manifest(path: Path) -> tuple[dict, list[dict]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not read manifest {path}: {exc}") from exc
    if not isinstance(data, dict) or "files" not in data or not isinstance(data["files"], list):
        raise RuntimeError(f"manifest {path} is missing a top-level 'files' array")
    files = []
    for i, entry in enumerate(data["files"]):
        if not isinstance(entry, dict) or "name" not in entry or "sha256" not in entry:
            raise RuntimeError(f"manifest {path} file entry {i} needs at least name and sha256")
        files.append(entry)
    return data, files


def manifest_stamp(data: dict) -> str:
    if data.get("created"):
        return f"created={data['created']}"
    bits = ["schema=legacy"]
    if data.get("locked_date"):
        bits.append(f"locked_date={data['locked_date']}")
    if data.get("status"):
        bits.append(f"status={data['status']}")
    return "; ".join(bits)


def verify_package(package_dir: Path, manifest_path: Path) -> int:
    data, entries = load_manifest(manifest_path)
    pdfs = {p.name: p for p in list_pdfs(package_dir)}
    expected = {e["name"]: e for e in entries}
    if len(expected) != len(entries):
        return fail("manifest lists the same filename more than once")

    print(f"PDF package verify: {package_dir}")
    print(f"Manifest: {manifest_path}")
    print(f"Manifest info: {manifest_stamp(data)}")
    print()

    names = sorted(set(expected) | set(pdfs))
    name_w = max(24, min(56, max((len(n) for n in names), default=24)))
    header = f"{'File':<{name_w}}  {'Status':<8}  Detail"
    print(header)
    print(f"{'-' * name_w}  {'-' * 8}  {'-' * 40}")

    mismatches = 0
    for name in names:
        if name not in pdfs:
            print(f"{shorten(name, name_w):<{name_w}}  {'MISSING':<8}  listed in manifest, not in package dir")
            mismatches += 1
            continue
        if name not in expected:
            print(f"{shorten(name, name_w):<{name_w}}  {'EXTRA':<8}  top-level PDF not listed in manifest")
            mismatches += 1
            continue
        entry = expected[name]
        path = pdfs[name]
        try:
            info = pdfinfo_data(path)
        except RuntimeError as exc:
            print(f"{shorten(name, name_w):<{name_w}}  {'ERROR':<8}  {exc}")
            mismatches += 1
            continue
        disk_bytes = path.stat().st_size
        disk_pages = info["pages"]
        disk_hash = sha256_file(path)
        changes: list[str] = []
        man_hash = str(entry.get("sha256", "")).lower()
        if man_hash and man_hash != disk_hash.lower():
            changes.append(f"sha256 manifest={man_hash} disk={disk_hash}")
        if "bytes" in entry and entry["bytes"] is not None and int(entry["bytes"]) != disk_bytes:
            changes.append(f"bytes manifest={entry['bytes']} disk={disk_bytes}")
        if "pages" in entry and entry["pages"] is not None and int(entry["pages"]) != disk_pages:
            changes.append(f"pages manifest={entry['pages']} disk={disk_pages}")
        if changes:
            print(f"{shorten(name, name_w):<{name_w}}  {'CHANGED':<8}  {'; '.join(changes)}")
            mismatches += 1
        else:
            print(
                f"{shorten(name, name_w):<{name_w}}  {'OK':<8}  "
                f"{disk_bytes} bytes, {disk_pages} page(s), sha256 {disk_hash}"
            )

    print()
    if mismatches:
        print(f"FAIL: {mismatches} file(s) missing, extra, or changed")
        return 1
    print(f"PASS: {len(expected)} file(s) match the manifest")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="freeze_check.py",
        description=(
            "Check, render, freeze, or verify a directory of package PDFs. "
            "Check is the default. --freeze writes a manifest only if the check passes. "
            "--verify compares hashes to an existing manifest (including the Nov 9 "
            "legacy schema with locked_date/status/review_label_hits)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  freeze_check.py ./package --banned park-junction-banned.txt
  freeze_check.py ./package --banned example-banned.txt --labels labels.txt --render
  freeze_check.py ./package --banned phrases.txt --freeze --manifest PACKAGE-MANIFEST.json
  freeze_check.py ./package --verify PACKAGE-MANIFEST.json
""",
    )
    p.add_argument("package_dir", type=Path, help="directory of top-level PDFs (not scanned recursively)")
    p.add_argument(
        "--banned",
        type=Path,
        help="banned-phrase file (one phrase per line, # comments). Omit to skip banned checks.",
    )
    p.add_argument(
        "--labels",
        type=Path,
        help="review-label file (one phrase per line, # comments). Default is the built-in list.",
    )
    p.add_argument(
        "--render",
        action="store_true",
        help="write 100 dpi PNGs with pdftoppm into <package_dir>/renders/",
    )
    p.add_argument(
        "--freeze",
        action="store_true",
        help="write a hash manifest if (and only if) the check passes; requires --manifest",
    )
    p.add_argument(
        "--manifest",
        type=Path,
        help="manifest path for --freeze (relative paths are resolved from the package dir)",
    )
    p.add_argument(
        "--verify",
        metavar="MANIFEST.json",
        type=Path,
        help="recompute hashes and compare to this manifest; nonzero on mismatch",
    )
    return p


def resolve_under(package_dir: Path, path: Path | None) -> Path | None:
    if path is None:
        return None
    return path if path.is_absolute() else (package_dir / path)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.freeze and args.verify:
        return fail("--freeze and --verify cannot be used together")
    if args.freeze and not args.manifest:
        return fail("--freeze requires --manifest NAME.json")
    if args.manifest and not args.freeze:
        return fail("--manifest is only used with --freeze")
    if args.verify and (args.banned or args.labels or args.render):
        return fail("--verify is a standalone mode; run check/render separately")

    package_dir = args.package_dir.expanduser()
    if not package_dir.is_dir():
        return fail(f"package directory not found: {package_dir}")

    missing = which_poppler()
    if missing:
        return fail(missing)

    if args.verify:
        manifest_path = args.verify.expanduser()
        if not manifest_path.is_absolute():
            candidate = package_dir / manifest_path
            manifest_path = candidate if candidate.is_file() else Path.cwd() / manifest_path
        if not manifest_path.is_file():
            return fail(f"manifest not found: {args.verify}")
        try:
            return verify_package(package_dir, manifest_path)
        except RuntimeError as exc:
            return fail(str(exc))

    try:
        labels = load_phrases(args.labels, DEFAULT_LABELS)
        banned = load_phrases(args.banned, [])
    except FileNotFoundError as exc:
        return fail(str(exc))

    if args.labels:
        labels_src = f"{args.labels} ({len(labels)})"
    else:
        labels_src = f"default ({len(labels)})"
    banned_src = f"{args.banned} ({len(banned)})" if args.banned else "none"

    label_patterns = [(ph, compile_phrase(ph)) for ph in labels]
    banned_patterns = [(ph, compile_phrase(ph)) for ph in banned]

    pdfs = list_pdfs(package_dir)
    try:
        results = [inspect_pdf(pdf, label_patterns, banned_patterns) for pdf in pdfs]
    except RuntimeError as exc:
        return fail(str(exc))

    print_check_table(package_dir, results, labels_src, banned_src)
    print_hits(results)

    label_count = sum(len(r["label_hits"]) for r in results)
    banned_count = sum(len(r["banned_hits"]) for r in results)
    failed = label_count + banned_count > 0

    print()
    if not pdfs:
        print("FAIL: no top-level PDFs found" if args.freeze else "PASS: no top-level PDFs found")
        # A freeze of an empty folder is more likely a mistake than a useful lock.
        check_rc = 1 if args.freeze else 0
    elif failed:
        print(f"FAIL: {label_count} review-label hit(s), {banned_count} banned-phrase hit(s)")
        check_rc = 1
    else:
        print("PASS: no review-label or banned-phrase hits")
        check_rc = 0

    render_rc = 0
    if args.render:
        render_rc = render_pdfs(package_dir, pdfs)

    if args.freeze:
        if check_rc != 0:
            print("freeze: skipped (check did not pass)")
            return 1 if check_rc else render_rc
        manifest_path = resolve_under(package_dir, args.manifest.expanduser())
        assert manifest_path is not None
        write_manifest(manifest_path, results)
        print(f"freeze: wrote {manifest_path} ({len(results)} file(s))")

    if render_rc:
        return render_rc
    return check_rc


if __name__ == "__main__":
    sys.exit(main())
