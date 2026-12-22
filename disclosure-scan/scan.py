#!/usr/bin/env python3
"""Read-only pre-publish disclosure scanner using a local private terms.yaml ruleset.

Scans files and live URLs for banned or cautionary terms. Never writes,
edits, publishes, or deploys anything it scans. The term list (terms.yaml)
is skipped automatically.

Exit codes:
  0  no FAIL hits (REVIEW and INFO may still be present)
  1  one or more FAIL hits
  2  usage, config, or fetch error
"""

from __future__ import annotations

import argparse
import html as htmlmod
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TERMS = SCRIPT_DIR / "terms.yaml"

TEXT_EXTENSIONS = {
    ".html", ".htm", ".md", ".txt", ".json", ".js", ".css",
    ".csv", ".yaml", ".yml", ".py",
}
DOC_EXTENSIONS = {".docx", ".pdf"}
SKIP_FILE_NAMES = {"terms.yaml", "terms.txt", "terms.yml"}

# ---------------------------------------------------------------------------
# Minimal YAML loader (stdlib only). Supports comments, indent, lists,
# dicts, | and > block scalars, single- and double-quoted strings.
# Double-quoted backslash sequences used in regex (\b \s \d \w etc.) are
# kept as literal backslash + letter, not YAML-C escapes.
# ---------------------------------------------------------------------------

_YAML_SIMPLE = re.compile(r"^(true|false|null|yes|no)$", re.I)


def _unquote(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] == "'" and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1].replace("''", "'")
    if raw[0] == '"' and raw.endswith('"') and len(raw) >= 2:
        body = raw[1:-1]
        out = []
        i = 0
        while i < len(body):
            if body[i] != "\\":
                out.append(body[i])
                i += 1
                continue
            if i + 1 >= len(body):
                out.append("\\")
                i += 1
                continue
            nxt = body[i + 1]
            if nxt == "n":
                out.append("\n"); i += 2
            elif nxt == "t":
                out.append("\t"); i += 2
            elif nxt == "r":
                out.append("\r"); i += 2
            elif nxt == "\\":
                out.append("\\"); i += 2
            elif nxt == '"':
                out.append('"'); i += 2
            elif nxt == "u" and i + 5 < len(body):
                hexv = body[i + 2:i + 6]
                if re.fullmatch(r"[0-9a-fA-F]{4}", hexv):
                    out.append(chr(int(hexv, 16)))
                    i += 6
                else:
                    out.append("\\"); out.append(nxt); i += 2
            else:
                # Keep regex escapes (\b, \s, \d, parentheses, etc.) intact.
                out.append("\\")
                out.append(nxt)
                i += 2
        return "".join(out)
    if _YAML_SIMPLE.match(raw):
        low = raw.lower()
        if low in ("true", "yes"):
            return True  # type: ignore[return-value]
        if low in ("false", "no"):
            return False  # type: ignore[return-value]
        return None  # type: ignore[return-value]
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)  # type: ignore[return-value]
    return raw



def _block_style(raw: str) -> str | None:
    raw = (raw or "").strip()
    if raw in (">", "|", ">-", ">+", "|-", "|+"):
        return raw[0]
    return None


def _strip_comment(line: str) -> str:
    in_s = in_d = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and in_d:
            i += 2
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def load_simple_yaml(text: str) -> dict:
    raw_lines = text.splitlines()
    # Drop comments and trailing blanks, but keep indent of real tokens.
    tokens = []  # (indent, content, is_list, key, value_str, is_block)
    for line in raw_lines:
        if not line.strip():
            continue
        # Preserve indent before comment strip so "  # foo" is skipped
        if line.lstrip().startswith("#"):
            continue
        stripped = _strip_comment(line)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped.strip()
        tokens.append((indent, content))

    def parse_block(idx: int, min_indent: int):
        # Returns (value, next_idx)
        if idx >= len(tokens):
            return None, idx
        # Sequence?
        items = []
        mapping = {}
        mode = None  # "list" | "dict"
        i = idx
        while i < len(tokens):
            indent, content = tokens[i]
            if indent < min_indent:
                break
            if indent > min_indent and mode is not None:
                # Nested content should have been consumed by the previous key.
                raise ValueError(f"Unexpected indent at: {content}")
            if indent != min_indent:
                # First call may start at this indent.
                if mode is None:
                    min_indent = indent
                else:
                    break

            if content.startswith("- ") or content == "-":
                if mode == "dict":
                    break
                mode = "list"
                rest = "" if content == "-" else content[2:].strip()
                i += 1
                if not rest:
                    val, i = parse_block(i, min_indent + 1)
                    items.append(val)
                    continue
                if ":" in rest and not (rest.startswith("'") or rest.startswith('"')):
                    # list item is a mapping starting on this line
                    key, _, raw = rest.partition(":")
                    key = key.strip()
                    raw = raw.strip()
                    item = {}
                    style = _block_style(raw)
                    if style:
                        block, i = _read_block_scalar(tokens, i, min_indent + 2, style)
                        item[key] = block
                    elif raw:
                        item[key] = _unquote(raw)
                    else:
                        val, i = parse_block(i, min_indent + 2)
                        item[key] = val
                    # further keys of this list item
                    while i < len(tokens):
                        ni, nc = tokens[i]
                        if ni < min_indent + 2:
                            break
                        if nc.startswith("- ") or nc == "-":
                            break
                        if ":" not in nc:
                            break
                        k, _, rv = nc.partition(":")
                        k, rv = k.strip(), rv.strip()
                        i += 1
                        style = _block_style(rv)
                        if style:
                            block, i = _read_block_scalar(tokens, i, ni + 2, style)
                            item[k] = block
                        elif rv:
                            item[k] = _unquote(rv)
                        else:
                            val, i = parse_block(i, ni + 2)
                            item[k] = val
                    items.append(item)
                else:
                    items.append(_unquote(rest))
            else:
                if mode == "list":
                    break
                mode = "dict"
                if ":" not in content:
                    raise ValueError(f"Expected 'key: value' at: {content}")
                key, _, raw = content.partition(":")
                key, raw = key.strip(), raw.strip()
                i += 1
                style = _block_style(raw)
                if style:
                    block, i = _read_block_scalar(tokens, i, indent + 2, style)
                    mapping[key] = block
                elif raw:
                    mapping[key] = _unquote(raw)
                else:
                    # nested
                    if i < len(tokens) and tokens[i][0] > indent:
                        val, i = parse_block(i, indent + 1)
                        mapping[key] = val
                    else:
                        mapping[key] = None
        if mode == "list":
            return items, i
        return mapping, i

    def _read_block_scalar(toks, i, min_indent, style):
        parts = []
        while i < len(toks):
            indent, content = toks[i]
            if indent < min_indent and not content.startswith("- "):
                # a continuation must be indented past the key
                if indent < min_indent:
                    break
            # reconstruct using original indent relative to min_indent
            parts.append(content)
            i += 1
            # stop if next token is a sibling key or list item at less indent
            if i < len(toks) and toks[i][0] < min_indent:
                break
        if style == ">":
            return " ".join(parts), i
        return "\n".join(parts), i

    if not tokens:
        return {}
    value, next_i = parse_block(0, tokens[0][0])
    if next_i != len(tokens):
        raise ValueError(f"Unparsed YAML starting at: {tokens[next_i][1]}")
    if not isinstance(value, dict):
        raise ValueError("terms file must be a mapping at the top level")
    return value


# ---------------------------------------------------------------------------
# File readers (all read-only)
# ---------------------------------------------------------------------------

def is_supported(path: Path) -> bool:
    name = path.name.lower()
    suf = path.suffix.lower()
    if suf in TEXT_EXTENSIONS or suf in DOC_EXTENSIONS:
        return True
    # Stale backups are often named foo.md.bak or foo.md.pre-....bak,
    # and sometimes the original extension is dropped (foo.pre-change.bak).
    if suf == ".bak":
        return True
    return False


def should_skip_dir(name: str, prefixes: list[str], names: set[str]) -> bool:
    if name in names:
        return True
    return any(name.startswith(p) for p in prefixes)


def iter_files(roots: list[Path], skip_dir_names: set[str], skip_dir_prefixes: list[str],
               skip_files: list[Path]):
    skip_resolved = set()
    for s in skip_files:
        try:
            skip_resolved.add(s.resolve())
        except OSError:
            skip_resolved.add(s)
    for root in roots:
        if not root.exists():
            print(f"warning: path does not exist, skipping: {root}", file=sys.stderr)
            continue
        if root.is_file():
            if root.resolve() in skip_resolved:
                continue
            if is_supported(root):
                yield root
            else:
                print(f"warning: unsupported file type, skipped: {root}", file=sys.stderr)
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [
                d for d in dirnames
                if not should_skip_dir(d, skip_dir_prefixes, skip_dir_names)
                and not d.startswith(".")
            ]
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    resolved = p.resolve()
                except OSError:
                    resolved = p
                if resolved in skip_resolved:
                    continue
                if fn in SKIP_FILE_NAMES:
                    continue
                if is_supported(p):
                    yield p


def read_docx(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8", "replace")
    text = re.sub(r"</w:p>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", text)
    text = htmlmod.unescape(text)
    return text


def read_pdf(path: Path) -> str | None:
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", str(path), "-"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        print(f"warning: pdftotext not found; skipping PDF: {path}", file=sys.stderr)
        return None
    except subprocess.TimeoutExpired:
        print(f"warning: pdftotext timed out; skipping PDF: {path}", file=sys.stderr)
        return None
    if result.returncode != 0:
        print(f"warning: pdftotext failed ({result.returncode}); skipping PDF: {path}", file=sys.stderr)
        return None
    return result.stdout


def read_text_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def visible_text_from_html(src: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", src)
    cleaned = re.sub(r"(?is)<!--.*?-->", " ", cleaned)
    cleaned = re.sub(r"(?is)<[^>]+>", " ", cleaned)
    cleaned = htmlmod.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def fetch_url(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "disclosure-scan/1.0 (read-only; +https://example.com/)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        charset = "utf-8"
        ctype = resp.headers.get("Content-Type", "")
        m = re.search(r"charset=([\w-]+)", ctype, re.I)
        if m:
            charset = m.group(1)
        return data.decode(charset, "replace")


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

class Term:
    def __init__(self, raw: dict):
        self.id = str(raw.get("id") or raw.get("category") or "term")
        self.category = str(raw.get("category") or self.id)
        self.pattern = str(raw.get("pattern") or "")
        self.type = str(raw.get("type") or "literal").lower()
        self.severity = str(raw.get("severity") or "FAIL").upper()
        self.reason = str(raw.get("reason") or "").strip()
        self.mask = raw.get("mask")
        self.allow = [str(a) for a in (raw.get("allow") or [])]
        self.nearby = raw.get("nearby")
        self.require_nearby = raw.get("require_nearby_or_flag")
        self.nearby_window = int(raw.get("nearby_window") or 120)
        if not self.pattern:
            raise ValueError(f"term {self.id} is missing a pattern")
        flags = re.IGNORECASE | re.UNICODE
        if self.type == "regex":
            self.rx = re.compile(self.pattern, flags)
        else:
            self.rx = re.compile(re.escape(self.pattern), flags)
        self.allow_rx = [re.compile(re.escape(a), flags) for a in self.allow]
        self.nearby_rx = re.compile(str(self.nearby), flags) if self.nearby else None
        self.require_rx = (
            re.compile(str(self.require_nearby), flags) if self.require_nearby else None
        )


class Hit:
    def __init__(self, source, line, category, severity, snippet, term_id, reason, span):
        self.source = source
        self.line = line
        self.category = category
        self.severity = severity
        self.snippet = snippet
        self.term_id = term_id
        self.reason = reason
        self.span = span

    def as_dict(self):
        return {
            "source": self.source,
            "line": self.line,
            "category": self.category,
            "severity": self.severity,
            "snippet": self.snippet,
            "term_id": self.term_id,
            "reason": self.reason,
        }


def line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def line_start_end(text: str, index: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, index) + 1
    end = text.find("\n", index)
    if end < 0:
        end = len(text)
    return start, end


def snippet_for(text: str, start: int, end: int, width: int = 140) -> str:
    ls, le = line_start_end(text, start)
    line = text[ls:le]
    # If the line is huge (minified HTML/CSS), tighten to a window around the match.
    if len(line) > width:
        local_s = start - ls
        local_e = end - ls
        pad = max(20, (width - (local_e - local_s)) // 2)
        a = max(0, local_s - pad)
        b = min(len(line), local_e + pad)
        chunk = line[a:b]
        if a > 0:
            chunk = "…" + chunk
        if b < len(line):
            chunk = chunk + "…"
        return re.sub(r"\s+", " ", chunk).strip()
    return re.sub(r"\s+", " ", line).strip()


def _flex_allow_rx(phrase: str) -> re.Pattern:
    """Allow optional quotes or commas between words so 'no family-owned'
    also matches no "family-owned," in an internal rules checklist."""
    parts = [p for p in re.split(r"\s+", phrase.strip()) if p]
    gap = r"[\s\"“”'«,;:.-]*"
    pat = gap.join(re.escape(p) for p in parts)
    return re.compile(pat, re.IGNORECASE | re.UNICODE)


def allowed_here(term: Term, text: str, start: int, end: int) -> bool:
    if not term.allow_rx:
        return False
    # A slightly wider window so "school district" covers a match on "district".
    a = max(0, start - 80)
    b = min(len(text), end + 80)
    window = text[a:b]
    if any(rx.search(window) for rx in term.allow_rx):
        return True
    return any(_flex_allow_rx(phrase).search(window) for phrase in term.allow)

def nearby_ok(rx: re.Pattern, text: str, start: int, end: int, window: int) -> bool:
    a = max(0, start - window)
    b = min(len(text), end + window)
    return bool(rx.search(text[a:b]))


def apply_masks(snippet: str, maskers: list[tuple[re.Pattern, str]]) -> str:
    # Apply longer masks first so a full name is masked before a shorter variant.
    for rx, repl in maskers:
        snippet = rx.sub(repl, snippet)
    return snippet


def scan_text(source: str, text: str, terms: list[Term], maskers: list[tuple[re.Pattern, str]],
              force_severity: str | None = None) -> list[Hit]:
    hits: list[Hit] = []
    for term in terms:
        for m in term.rx.finditer(text):
            start, end = m.start(), m.end()
            if allowed_here(term, text, start, end):
                continue
            if term.nearby_rx and not nearby_ok(term.nearby_rx, text, start, end, term.nearby_window):
                continue
            if term.require_rx and nearby_ok(term.require_rx, text, start, end, term.nearby_window):
                # Caveat is present; do not flag.
                continue
            sev = force_severity or term.severity
            snip = snippet_for(text, start, end)
            # Mask this match, then any other sensitive patterns in the snippet.
            if term.mask:
                try:
                    rel = snip.lower().find(m.group(0).lower())
                    if rel >= 0:
                        snip = snip[:rel] + term.mask + snip[rel + len(m.group(0)):]
                except Exception:
                    pass
            snip = apply_masks(snip, maskers)
            hits.append(Hit(
                source=source,
                line=line_of(text, start),
                category=term.category,
                severity=sev,
                snippet=snip,
                term_id=term.id,
                reason=term.reason,
                span=(start, end),
            ))
    return dedupe(hits)


def _filename_ish(hit: Hit) -> bool:
    # Prefer "Distilling" over a hit that is only an image/path token.
    snip = hit.snippet.lower()
    return bool(re.search(r"\.(?:jpg|jpeg|png|gif|webp|svg|css|js)\b", snip))


def dedupe(hits: list[Hit]) -> list[Hit]:
    """Keep one hit per source/line/category, preferring longer, non-filename matches."""
    def key(h: Hit):
        return (
            h.source,
            h.line,
            h.category,
            _filename_ish(h),                 # False (preferred) first
            -(h.span[1] - h.span[0]),
            h.span[0],
        )
    hits = sorted(hits, key=key)
    kept: list[Hit] = []
    seen = set()
    for h in hits:
        ident = (h.source, h.line, h.category)
        if ident in seen:
            continue
        seen.add(ident)
        kept.append(h)
    kept.sort(key=lambda h: (h.source, h.line, 0 if h.severity == "FAIL" else 1 if h.severity == "REVIEW" else 2, h.category))
    return kept


def is_post_nda(path: Path, post_nda: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in post_nda:
        try:
            r = root.resolve()
        except OSError:
            r = root
        if not r.exists():
            # still treat as prefix match
            if str(resolved).startswith(str(r)):
                return True
            continue
        try:
            resolved.relative_to(r)
            return True
        except ValueError:
            continue
    return False


def default_existing(paths: list[str]) -> list[Path]:
    found = []
    missing = []
    for p in paths:
        path = Path(p)
        if path.exists():
            found.append(path)
        else:
            missing.append(p)
    for m in missing:
        print(f"warning: default target does not exist, skipped: {m}", file=sys.stderr)
    return found


def compile_maskers(terms: list[Term]) -> list[tuple[re.Pattern, str]]:
    items = []
    for t in terms:
        if t.mask:
            items.append((t.rx, t.mask))
    items.sort(key=lambda kv: -len(kv[0].pattern))
    return items


def looks_like_allowed_phone(text: str, start: int, end: int, allow_rx: list[re.Pattern]) -> bool:
    a = max(0, start - 6)
    b = min(len(text), end + 16)
    window = text[a:b]
    return any(rx.search(window) for rx in allow_rx)


def phone_allow_regexes(phones: list[str]) -> list[re.Pattern]:
    out = []
    for p in phones:
        digits = re.sub(r"\D", "", p)
        if digits.startswith("1") and len(digits) == 11:
            digits = digits[1:]
        if len(digits) != 10:
            continue
        a, b, c = digits[:3], digits[3:6], digits[6:]
        pat = rf"(?:\+?1[\s.-]*)?\(?{a}\)?[\s.-]*{b}[\s.-]*{c}"
        out.append(re.compile(pat))
        # also the exchange form, so a partial cell rule doesn't trip the business line
        out.append(re.compile(rf"\(?{a}\)?[\s.-]*{b}"))
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Read-only pre-publish disclosure scanner. Never edits or publishes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python3 scan.py
  python3 scan.py ./site/src
  python3 scan.py --url https://example.com
  python3 scan.py --public-only --url https://example.com ./site/src
""",
    )
    p.add_argument("paths", nargs="*", help="Files or directories to scan (defaults from terms.yaml)")
    p.add_argument("--terms", default=str(DEFAULT_TERMS), help="Path to the term list (default: ./terms.yaml)")
    p.add_argument("--url", action="append", default=[], dest="urls", help="Fetch and scan a live URL (repeatable)")
    p.add_argument("--json", action="store_true", help="Print JSON instead of a text report")
    p.add_argument(
        "--public-only",
        action="store_true",
        help="Skip known post-NDA paths (packet / HOLD inquiry packets). Those files are expected to contain the date and terms.",
    )
    p.add_argument(
        "--include-backups",
        action="store_true",
        help="Also walk backup-before-* directories (skipped by default).",
    )
    return p.parse_args(argv)


def load_config(path: Path) -> tuple[dict, list[Term]]:
    if not path.exists():
        raise FileNotFoundError(f"terms file not found: {path}")
    data = load_simple_yaml(path.read_text(encoding="utf-8", errors="replace"))
    config = data.get("config") or {}
    raw_terms = data.get("terms") or []
    if not raw_terms:
        raise ValueError(f"no terms found in {path}")
    terms = [Term(t) for t in raw_terms]
    return config, terms


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    terms_path = Path(args.terms).expanduser()
    try:
        config, terms = load_config(terms_path)
    except Exception as exc:
        print(f"error: could not load terms: {exc}", file=sys.stderr)
        return 2

    skip_dir_names = set(config.get("skip_dir_names") or [])
    skip_dir_prefixes = list(config.get("skip_dir_prefixes") or [])
    if args.include_backups:
        skip_dir_prefixes = [p for p in skip_dir_prefixes if p != "backup-before-"]
    post_nda = [Path(p) for p in (config.get("post_nda") or [])]
    allow_phones = phone_allow_regexes([str(x) for x in (config.get("allow_phones") or [])])
    maskers = compile_maskers(terms)

    # The cell-phone term must not fire on the allowed business line.
    original_cell_terms = [t for t in terms if t.category == "cell_phone"]

    roots: list[Path] = []
    if args.paths:
        roots = [Path(p).expanduser() for p in args.paths]
    elif not args.urls:
        defaults = config.get("default_targets") or []
        roots = default_existing([str(p) for p in defaults])
        if not roots and not args.urls:
            print("error: no default targets exist and no paths were given", file=sys.stderr)
            return 2

    if args.public_only:
        filtered = []
        for r in roots:
            if is_post_nda(r, post_nda):
                print(f"note: skipping post-NDA path (--public-only): {r}", file=sys.stderr)
                continue
            filtered.append(r)
        roots = filtered

    hits: list[Hit] = []
    scanned_files = 0

    skip_files = [terms_path, SCRIPT_DIR / "terms.yaml", SCRIPT_DIR / "scan.py"]
    for path in iter_files(roots, skip_dir_names, skip_dir_prefixes, skip_files):
        if args.public_only and is_post_nda(path, post_nda):
            continue
        try:
            if path.suffix.lower() == ".docx" or path.name.lower().endswith(".docx.bak"):
                text = read_docx(path)
            elif path.suffix.lower() == ".pdf" or path.name.lower().endswith(".pdf.bak"):
                text = read_pdf(path)
                if text is None:
                    continue
            else:
                # Skip obviously huge binaries that slipped through
                if path.stat().st_size > 30 * 1024 * 1024:
                    print(f"warning: skipping large file: {path}", file=sys.stderr)
                    continue
                text = read_text_file(path)
        except Exception as exc:
            print(f"warning: could not read {path}: {exc}", file=sys.stderr)
            continue
        scanned_files += 1
        force = "INFO" if is_post_nda(path, post_nda) else None
        file_hits = scan_text(str(path), text, terms, maskers, force_severity=force)
        if allow_phones:
            file_hits = [
                h for h in file_hits
                if not (h.category == "cell_phone" and looks_like_allowed_phone(text, h.span[0], h.span[1], allow_phones))
            ]
        hits.extend(file_hits)

    for url in args.urls:
        try:
            html = fetch_url(url)
        except Exception as exc:
            print(f"error: failed to fetch {url}: {exc}", file=sys.stderr)
            return 2
        scanned_files += 1
        html_hits = scan_text(url, html, terms, maskers)
        visible = visible_text_from_html(html)
        vis_hits = scan_text(f"{url} [visible text]", visible, terms, maskers)
        # Prefer HTML line numbers; drop visible-text hits that duplicate a
        # category+snippet already found in the HTML source.
        # Visible text is a second pass over the same page. Keep it only when
        # it reveals a category the HTML pass did not already report.
        seen_cats = {h.category for h in html_hits}
        extra = [h for h in vis_hits if h.category not in seen_cats]
        url_hits = html_hits + extra
        if allow_phones:
            url_hits = [
                h for h in url_hits
                if not (h.category == "cell_phone" and looks_like_allowed_phone(html, h.span[0], h.span[1], allow_phones))
            ]
        hits.extend(url_hits)

    hits = dedupe(hits)
    counts = Counter(h.severity for h in hits)
    fail_n = counts.get("FAIL", 0)
    review_n = counts.get("REVIEW", 0)
    info_n = counts.get("INFO", 0)

    if args.json:
        print(json.dumps({
            "ok": fail_n == 0,
            "scanned": scanned_files,
            "counts": {"FAIL": fail_n, "REVIEW": review_n, "INFO": info_n},
            "hits": [h.as_dict() for h in hits],
        }, indent=2, ensure_ascii=False))
    else:
        if not hits:
            print(f"No disclosure hits. Scanned {scanned_files} source(s).")
        else:
            width_sev = 6
            for h in hits:
                loc = f"{h.source}:{h.line}"
                print(f"{h.severity:<{width_sev}} {loc}  [{h.category}]  {h.snippet}")
            print()
            print(
                f"Summary: {fail_n} FAIL, {review_n} REVIEW, {info_n} INFO  "
                f"(scanned {scanned_files} source(s))"
            )
            print("This scanner is read-only; no files were modified.")
    return 1 if fail_n else 0


if __name__ == "__main__":
    sys.exit(main())
