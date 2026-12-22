#!/usr/bin/env python3
"""Deploy a static site to a Cloudflare Pages PREVIEW branch and verify it.

Refuses to deploy to main, master, or production.
Never prints secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

FORBIDDEN_BRANCHES = frozenset({"main", "master", "production"})
USER_AGENT = "preview-deploy-verify/1.0"
TITLE_MAX = 60
FETCH_TIMEOUT = 30
PREVIEW_RETRIES = 8
PREVIEW_RETRY_SECS = 3
DEPLOY_TIMEOUT = 300

# Cloudflare email-protection tokens that rotate between requests.
RE_CF_EMAIL_HREF = re.compile(
    r"(/cdn-cgi/l/email-protection#)[0-9a-fA-F]+", re.I
)
RE_CF_EMAIL_ATTR = re.compile(
    r'(data-cfemail\s*=\s*["\'])[0-9a-fA-F]+(["\'])', re.I
)
RE_CF_EMAIL_SCRIPT_SRC = re.compile(
    r'<script[^>]*src=["\']/cdn-cgi/scripts/[^"\']*email-decode[^"\']*["\'][^>]*>\s*</script>',
    re.I,
)
RE_CF_EMAIL_SCRIPT_INLINE = re.compile(
    r"<script[^>]*>[^<]*(?:__cf_email__|__cf)[^<]*</script>",
    re.I | re.S,
)

# Redact likely secrets from subprocess output we may print on failure.
RE_SECRET = re.compile(
    r"(?i)(?:authorization\s*[:=]\s*\S+|bearer\s+\S+|"
    r"(?:api[_-]?token|api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*\S+|"
    r"(?:sk_live_|sk_test_|cf-|CLOUDFLARE_API_TOKEN|WRANGLER_)[^\s]+)"
)


def die(message: str, code: int = 2) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(code)


def sanitize(text: str) -> str:
    return RE_SECRET.sub("[redacted]", text)


def normalize_base(url: str) -> str:
    return url.rstrip("/")


def normalize_path(path: str) -> str:
    path = path.strip()
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return path


def preview_base(project: str, branch: str) -> str:
    return f"https://{branch}.{project}.pages.dev"


def page_url(base: str, path: str) -> str:
    base = normalize_base(base)
    if path == "/":
        return base + "/"
    return base + path


def discover_pages(site_dir: Path) -> list[str]:
    """Map top-level *.html files to paths. index.html -> /, x.html -> /x.

    404.html is the error document, not a route, so it is skipped. Pass
    --pages /404 to check it explicitly.
    """
    pages: list[str] = []
    for path in sorted(site_dir.glob("*.html")):
        name = path.name
        if name == "404.html":
            continue
        if name == "index.html":
            pages.append("/")
        else:
            pages.append("/" + name[:-5])
    if not pages:
        die(f"no HTML pages found in {site_dir}")
    # Keep "/" first, then alphabetical.
    return sorted(pages, key=lambda p: (p != "/", p))


def parse_pages_arg(raw: str) -> list[str]:
    pages = [normalize_path(p) for p in raw.split(",") if p.strip()]
    if not pages:
        die("--pages was empty")
    # Preserve order, drop duplicates.
    seen: set[str] = set()
    out: list[str] = []
    for p in pages:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def strip_cf_tokens(body: str) -> str:
    """Remove rotating Cloudflare email-protection tokens before hashing."""
    body = RE_CF_EMAIL_HREF.sub(r"\1", body)
    body = RE_CF_EMAIL_ATTR.sub(r"\1\2", body)
    body = RE_CF_EMAIL_SCRIPT_SRC.sub("", body)
    body = RE_CF_EMAIL_SCRIPT_INLINE.sub("", body)
    return body


def body_hash(body: str) -> str:
    return hashlib.sha256(strip_cf_tokens(body).encode("utf-8")).hexdigest()


def http_get(url: str, timeout: int = FETCH_TIMEOUT) -> tuple[int | None, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.getcode(), raw.decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp else b""
        return exc.code, raw.decode("utf-8", "replace")
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def http_get_retry(url: str, retries: int = PREVIEW_RETRIES) -> tuple[int | None, str]:
    last_status: int | None = None
    last_body = ""
    for attempt in range(retries):
        status, body = http_get(url)
        last_status, last_body = status, body
        if status == 200:
            return status, body
        if attempt < retries - 1:
            time.sleep(PREVIEW_RETRY_SECS)
    return last_status, last_body


class PageParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.in_title = False
        self.h1_count = 0
        self.robots: list[str] = []
        self.canonicals: list[str] = []
        self.og_urls: list[str] = []
        self.json_ld: list[str] = []
        self.in_ld = False
        self.ld_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {(k or "").lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.h1_count += 1
        elif tag == "meta":
            if ad.get("name", "").lower() == "robots":
                self.robots.append(ad.get("content", ""))
            if ad.get("property", "").lower() == "og:url":
                self.og_urls.append(ad.get("content", ""))
        elif tag == "link":
            rels = ad.get("rel", "").lower().split()
            if "canonical" in rels:
                self.canonicals.append(ad.get("href", ""))
        elif tag == "script":
            if ad.get("type", "").lower() == "application/ld+json":
                self.in_ld = True
                self.ld_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        elif tag == "script" and self.in_ld:
            self.json_ld.append("".join(self.ld_parts))
            self.in_ld = False
            self.ld_parts = []

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.in_ld:
            self.ld_parts.append(data)


def parse_page(body: str) -> PageParser:
    parser = PageParser()
    try:
        parser.feed(body)
        parser.close()
    except Exception:
        # Keep whatever was parsed; JSON-LD / structure checks will fail clearly.
        pass
    return parser


def json_ld_objects(blocks: list[str]) -> tuple[list[Any], list[str]]:
    """Return successfully parsed values and parse-error messages."""
    parsed: list[Any] = []
    errors: list[str] = []
    for i, raw in enumerate(blocks, start=1):
        text = raw.strip()
        if not text:
            errors.append(f"block {i} is empty")
            continue
        try:
            parsed.append(json.loads(text))
        except json.JSONDecodeError as exc:
            errors.append(f"block {i}: {exc.msg}")
    return parsed, errors


def walk_json(value: Any):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from walk_json(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk_json(v)


def type_names(obj: dict) -> list[str]:
    t = obj.get("@type")
    if t is None:
        return []
    if isinstance(t, list):
        return [str(x).lower() for x in t]
    return [str(t).lower()]


def collect_offers(parsed: list[Any]) -> list[dict]:
    offers: list[dict] = []
    for value in parsed:
        for obj in walk_json(value):
            if "offer" in type_names(obj):
                offers.append(obj)
    return offers


def offer_price_problems(offers: list[dict]) -> list[str]:
    problems: list[str] = []
    for i, offer in enumerate(offers, start=1):
        keys = [k for k in ("price", "priceSpecification") if k in offer]
        if keys:
            problems.append(f"Offer {i} has {', '.join(keys)}")
    return problems


def collect_faq_questions(parsed: list[Any], page: str) -> list[tuple[str, str]]:
    """Return (question_name, page) for every FAQ Question."""
    found: list[tuple[str, str]] = []
    for value in parsed:
        for obj in walk_json(value):
            types = type_names(obj)
            if "question" in types:
                name = obj.get("name")
                if isinstance(name, str) and name.strip():
                    found.append((name.strip(), page))
            elif "faqpage" in types:
                main = obj.get("mainEntity") or []
                if isinstance(main, dict):
                    main = [main]
                if isinstance(main, list):
                    for item in main:
                        if not isinstance(item, dict):
                            continue
                        # Prefer typed Question handling above when present;
                        # still catch untyped mainEntity names.
                        if "question" in type_names(item):
                            continue
                        name = item.get("name")
                        if isinstance(name, str) and name.strip():
                            found.append((name.strip(), page))
    return found


def check_url_field(value: str, field: str, canonical_base: str) -> tuple[bool, str]:
    if not value:
        return False, f"missing {field}"
    base = normalize_base(canonical_base)
    if "pages.dev" in value.lower():
        return False, f"{field} contains pages.dev"
    if not value.startswith(base):
        return False, f"{field} does not start with {base}"
    return True, value


class Check:
    def __init__(self, page: str, check: str, ok: bool, detail: str = "") -> None:
        self.page = page
        self.check = check
        self.ok = ok
        self.detail = detail

    @property
    def result(self) -> str:
        return "PASS" if self.ok else "FAIL"

    def as_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "check": self.check,
            "result": self.result,
            "detail": self.detail,
        }


def add(checks: list[Check], page: str, name: str, ok: bool, detail: str = "") -> None:
    checks.append(Check(page, name, ok, detail))


def snapshot_production(prod_url: str, pages: list[str]) -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    for path in pages:
        url = page_url(prod_url, path)
        status, body = http_get(url)
        snap[path] = {
            "url": url,
            "status": status,
            "hash": body_hash(body) if status is not None else None,
            "error": None if status is not None else body,
        }
    return snap


def compare_production(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> tuple[bool, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    unchanged = True
    for path in before:
        b, a = before[path], after.get(path, {})
        same = b.get("status") == a.get("status") and b.get("hash") == a.get("hash")
        if not same:
            unchanged = False
        rows.append(
            {
                "page": path,
                "unchanged": same,
                "before_status": b.get("status"),
                "after_status": a.get("status"),
                "before_hash": b.get("hash"),
                "after_hash": a.get("hash"),
            }
        )
    return unchanged, rows


def parse_deploy_output(text: str, project: str, branch: str) -> tuple[str | None, str | None]:
    """Return (unique_deployment_url, deployment_id)."""
    urls = re.findall(
        rf"https://[a-z0-9-]+\.{re.escape(project)}\.pages\.dev",
        text,
        re.I,
    )
    unique = None
    alias = preview_base(project, branch)
    for url in urls:
        host = url.split("//", 1)[1]
        subdomain = host.split(".")[0]
        if subdomain.lower() != branch.lower():
            unique = url
            break
    if unique is None and urls:
        unique = urls[-1]
    deploy_id = None
    uuids = re.findall(
        r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
        text,
        re.I,
    )
    mid = re.search(
        r"(?:deployment\s+id|id)\s*[:=]\s*"
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        text,
        re.I,
    )
    if mid:
        deploy_id = mid.group(1)
    elif unique and uuids:
        short = unique.split("//", 1)[1].split(".")[0].lower()
        for uid in uuids:
            if uid.lower().startswith(short):
                deploy_id = uid
                break
        if deploy_id is None:
            deploy_id = uuids[-1]
    elif unique:
        # Unique host is typically the first 8 chars of the deployment id.
        short = unique.split("//", 1)[1].split(".")[0]
        if re.fullmatch(r"[0-9a-f]{8}", short, re.I):
            deploy_id = short
    elif uuids:
        deploy_id = uuids[-1]
    return unique, deploy_id


def deploy(site_dir: Path, project: str, branch: str) -> tuple[str | None, str | None, str]:
    env = os.environ.copy()
    env["WRANGLER_CACHE_DIR"] = "/tmp/wcache"
    cmd = [
        "npx",
        "--yes",
        "wrangler",
        "pages",
        "deploy",
        str(site_dir),
        "--project-name",
        project,
        "--branch",
        branch,
    ]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            cwd="/tmp",
            capture_output=True,
            text=True,
            timeout=DEPLOY_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        die(f"wrangler deploy timed out after {DEPLOY_TIMEOUT}s")
    except FileNotFoundError:
        die("npx or wrangler is not available")

    output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if proc.returncode != 0:
        die(
            "wrangler pages deploy failed (exit "
            f"{proc.returncode}):\n{sanitize(output).strip() or '(no output)'}"
        )
    unique, deploy_id = parse_deploy_output(output, project, branch)
    return unique, deploy_id, output


def print_table(
    checks: list[Check],
    *,
    preview: str,
    deploy_line: str,
    prod_line: str,
    report_path: Path,
) -> None:
    print(f"Preview:    {preview}")
    print(f"Deploy:     {deploy_line}")
    print(f"Production: {prod_line}")
    print()
    page_w = max(10, max((len(c.page) for c in checks), default=10))
    check_w = max(16, max((len(c.check) for c in checks), default=16))
    header = f"{'PAGE':<{page_w}}  {'CHECK':<{check_w}}  {'RESULT':<6}  DETAIL"
    print(header)
    print("-" * min(120, len(header) + 40))
    for c in checks:
        detail = c.detail.replace("\n", " ")
        if len(detail) > 80:
            detail = detail[:77] + "..."
        print(f"{c.page:<{page_w}}  {c.check:<{check_w}}  {c.result:<6}  {detail}")
    n_pass = sum(1 for c in checks if c.ok)
    n_fail = sum(1 for c in checks if not c.ok)
    n_pages = len({c.page for c in checks if c.page.startswith("/")})
    print()
    print(f"{n_pages} pages  |  {n_pass} PASS  |  {n_fail} FAIL")
    print(f"Report: {report_path}")


def write_report(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Deploy a static site directory to a Cloudflare Pages PREVIEW "
            "branch and verify it. Refuses to deploy to main, master, or "
            "production."
        )
    )
    p.add_argument("--dir", required=True, help="Static site directory to deploy")
    p.add_argument("--project", required=True, help="Cloudflare Pages project name")
    p.add_argument("--branch", required=True, help="Preview branch name (not main/master/production)")
    p.add_argument(
        "--canonical-base",
        default="https://example.com",
        help="Required prefix for canonical and og:url (default: https://example.com)",
    )
    p.add_argument(
        "--prod-url",
        default="https://example.com",
        help="Production origin to snapshot and compare (default: https://example.com)",
    )
    p.add_argument(
        "--pages",
        default=None,
        help="Comma-separated paths to check (default: auto-discover *.html in --dir)",
    )
    p.add_argument(
        "--no-deploy",
        action="store_true",
        help="Skip wrangler deploy; verify the existing preview alias only",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    branch = args.branch.strip()
    if branch.lower() in FORBIDDEN_BRANCHES:
        die(
            f"refusing to deploy to branch {branch!r}. "
            "This script only deploys Cloudflare Pages PREVIEW branches "
            "(not main, master, or production)."
        )

    site_dir = Path(args.dir).expanduser().resolve()
    if not site_dir.is_dir():
        die(f"site directory does not exist: {site_dir}")

    project = args.project.strip()
    if not project:
        die("--project is required")

    canonical_base = args.canonical_base.strip()
    prod_url = args.prod_url.strip()
    if not canonical_base or not prod_url:
        die("--canonical-base and --prod-url must be non-empty")

    pages = parse_pages_arg(args.pages) if args.pages else discover_pages(site_dir)
    preview = preview_base(project, branch)
    report_path = Path(f"/tmp/preview_verify_{branch}.json")

    before = snapshot_production(prod_url, pages)

    deployment_url = None
    deployment_id = None
    if args.no_deploy:
        deploy_line = f"skipped (--no-deploy); alias {preview}"
    else:
        deployment_url, deployment_id, _output = deploy(site_dir, project, branch)
        parts = []
        if deployment_url:
            parts.append(deployment_url)
        if deployment_id:
            parts.append(f"id {deployment_id}")
        parts.append(f"alias {preview}")
        deploy_line = ", ".join(parts)
        # Check the unique deployment URL: the branch alias can serve a stale cached build for ~20s.
        if deployment_url:
            preview = deployment_url.rstrip("/")

    after = snapshot_production(prod_url, pages)
    prod_unchanged, prod_rows = compare_production(before, after)
    changed = [r["page"] for r in prod_rows if not r["unchanged"]]
    if prod_unchanged:
        prod_line = f"{normalize_base(prod_url)}  UNCHANGED"
    else:
        prod_line = f"{normalize_base(prod_url)}  CHANGED ({', '.join(changed)})"

    checks: list[Check] = []
    faq_names: list[tuple[str, str]] = []

    for path in pages:
        url = page_url(preview, path)
        # After a fresh deploy, wait for the alias to catch up. For --no-deploy
        # a single fetch is enough, but retrying is harmless if already 200.
        status, body = http_get_retry(url)
        add(
            checks,
            path,
            "HTTP 200",
            status == 200,
            str(status) if status is not None else body[:80],
        )
        if status is None:
            add(checks, path, "noindex", False, "fetch failed")
            add(checks, path, "exactly one H1", False, "fetch failed")
            add(checks, path, "title <= 60", False, "fetch failed")
            add(checks, path, "canonical", False, "fetch failed")
            add(checks, path, "og:url", False, "fetch failed")
            add(checks, path, "JSON-LD parses", False, "fetch failed")
            add(checks, path, "Offer has no price", False, "fetch failed")
            continue

        parsed_page = parse_page(body)
        robots_ok = any("noindex" in (r or "").lower() for r in parsed_page.robots)
        add(
            checks,
            path,
            "noindex",
            robots_ok,
            parsed_page.robots[0] if parsed_page.robots else "missing robots meta",
        )
        add(
            checks,
            path,
            "exactly one H1",
            parsed_page.h1_count == 1,
            f"{parsed_page.h1_count} H1",
        )
        title = "".join(parsed_page.title_parts).strip()
        title_ok = bool(title) and len(title) <= TITLE_MAX
        if not title:
            title_detail = "missing title"
        else:
            title_detail = f"{len(title)} chars"
            if not title_ok:
                title_detail += f": {title}"
        add(checks, path, "title <= 60", title_ok, title_detail)

        canon = parsed_page.canonicals[0] if parsed_page.canonicals else ""
        canon_ok, canon_detail = check_url_field(canon, "canonical", canonical_base)
        add(checks, path, "canonical", canon_ok, canon_detail)

        og = parsed_page.og_urls[0] if parsed_page.og_urls else ""
        og_ok, og_detail = check_url_field(og, "og:url", canonical_base)
        add(checks, path, "og:url", og_ok, og_detail)

        ld_values, ld_errors = json_ld_objects(parsed_page.json_ld)
        if parsed_page.json_ld:
            ld_ok = not ld_errors
            ld_detail = (
                f"{len(ld_values)} block(s)"
                if ld_ok
                else "; ".join(ld_errors)
            )
        else:
            ld_ok = True
            ld_detail = "no JSON-LD blocks"
        add(checks, path, "JSON-LD parses", ld_ok, ld_detail)

        offers = collect_offers(ld_values)
        price_problems = offer_price_problems(offers)
        add(
            checks,
            path,
            "Offer has no price",
            not price_problems,
            "; ".join(price_problems) if price_problems else f"{len(offers)} offer(s)",
        )
        faq_names.extend(collect_faq_questions(ld_values, path))

    # Count duplicates: the same question name appearing more than once site-wide,
    # including twice on one page.
    counts: dict[str, list[str]] = defaultdict(list)
    for name, path in faq_names:
        counts[name].append(path)
    dup_items = {name: paths for name, paths in counts.items() if len(paths) > 1}
    if dup_items:
        detail_parts = [
            f"{name!r} on {', '.join(paths)}" for name, paths in sorted(dup_items.items())
        ]
        add(
            checks,
            "site-wide",
            "FAQ Question uniqueness",
            False,
            "; ".join(detail_parts),
        )
    else:
        add(
            checks,
            "site-wide",
            "FAQ Question uniqueness",
            True,
            f"{len(counts)} unique question(s)",
        )

    add(
        checks,
        "production",
        "unchanged",
        prod_unchanged,
        "all pages match after stripping CF email tokens"
        if prod_unchanged
        else "changed: " + ", ".join(changed),
    )

    report = {
        "project": project,
        "branch": branch,
        "dir": str(site_dir),
        "canonical_base": canonical_base,
        "prod_url": prod_url,
        "preview_base": preview,
        "no_deploy": bool(args.no_deploy),
        "deployment_url": deployment_url,
        "deployment_id": deployment_id,
        "pages": pages,
        "production": {
            "unchanged": prod_unchanged,
            "pages": prod_rows,
        },
        "checks": [c.as_dict() for c in checks],
        "summary": {
            "pass": sum(1 for c in checks if c.ok),
            "fail": sum(1 for c in checks if not c.ok),
            "ok": all(c.ok for c in checks),
        },
    }
    write_report(report_path, report)
    print_table(
        checks,
        preview=preview,
        deploy_line=deploy_line,
        prod_line=prod_line,
        report_path=report_path,
    )
    return 0 if report["summary"]["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
