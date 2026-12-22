#!/usr/bin/env python3
"""Extract normalized main text from a grok.com/guides/bot HTML page and SHA-256 it.

Hash input is the first <article>'s visible main text only:
- keeps title, date, deck, body, and byline
- drops nav ("Back to guides"), header CTAs ("Download Grok Bot", "Contact Sales"),
  script/style/svg/noscript, and video-player chrome (e.g. "0:00 / 0:00")
- normalizes by decoding entities, inserting newlines at block boundaries,
  collapsing internal whitespace, stripping, and joining paragraphs with a
  single newline. UTF-8, no trailing newline before the digest.

Used by grok_guides_state.json so a twice-monthly routine can diff stably.
"""
from __future__ import annotations

import hashlib
import html as htmlmod
import re
from html.parser import HTMLParser
from pathlib import Path

BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dt",
    "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li",
    "p", "pre", "section", "tr", "ul", "ol", "header", "footer",
}
SKIP_TAGS = {"script", "style", "noscript", "svg", "path", "g", "circle", "line"}
DROP_LINK_TEXT = {"back to guides", "download grok bot", "contact sales"}
CTA_GLUE_RE = re.compile(
    r"^(?:download grok bot|contact sales)(?:\s*(?:download grok bot|contact sales))*\s*$",
    re.I,
)
TIMESTAMP_RE = re.compile(r"^\d+:\d{2}(?:\s*/\s*\d+:\d{2})?$")


class GuideTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.article_depth = 0
        self.started = False
        self.ended = False
        self.skip = 0
        self.ignore_link = 0
        self.parts: list[str] = []
        self._href = None

    def handle_starttag(self, tag, attrs):
        attrs_d = dict(attrs)
        if tag == "article":
            self.article_depth += 1
            if self.article_depth == 1 and not self.started:
                self.started = True
            if self.started and not self.ended:
                self.parts.append("\n")
            return
        if not self.started or self.ended or self.article_depth < 1:
            return
        if tag in SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "a":
            href = (attrs_d.get("href") or "")
            # Drop the back-link and header CTAs; keep in-body links' text.
            text_hint = href.lower()
            # We drop by link text in handle_data via a flag set when the
            # next data matches, but these CTAs are identifiable by track or
            # by being the back link. Safer: mark all <a> and filter in data
            # based on collected text... easier to drop after join.
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS and self.skip:
            self.skip -= 1
        if tag == "article" and self.article_depth:
            self.article_depth -= 1
            if self.started and self.article_depth == 0:
                self.ended = True
            return
        if self.started and not self.ended and not self.skip and tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.started and not self.ended and self.article_depth >= 1 and self.skip == 0:
            self.parts.append(data)


def normalize_main_text(html: str) -> str:
    parser = GuideTextExtractor()
    parser.feed(html)
    parser.close()
    raw = "".join(parser.parts)
    raw = htmlmod.unescape(raw)
    lines = []
    for line in raw.splitlines():
        line = re.sub(r"[ \t\f\v\r]+", " ", line).strip()
        if not line:
            continue
        if line.lower() in DROP_LINK_TEXT or CTA_GLUE_RE.match(line):
            continue
        # Code-block UI chrome ("Copy"/"Copied"/"text") and "CopyCopied" glued to a heading
        line = re.sub(r"CopyCopied$", "", line).strip()
        if not line or line in {"Copy", "Copied", "text"}:
            continue
        if TIMESTAMP_RE.match(line):
            continue
        # video chrome sometimes glues as "0:00 / 0:00Caption"
        line = re.sub(r"^\d+:\d{2}\s*/\s*\d+:\d{2}\s*", "", line).strip()
        if not line:
            continue
        lines.append(line)
    return "\n".join(lines)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_meta(html: str) -> dict:
    title = None
    m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    if m:
        title = htmlmod.unescape(m.group(1))
        title = re.sub(r"\s*[·•|].*$", "", title).strip()
        title = re.sub(r"\s*[·]\s*Grok Bot Guides\s*$", "", title).strip()
    if not title:
        t = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        if t:
            title = htmlmod.unescape(re.sub(r"<[^>]+>", "", t.group(1)))
            title = re.sub(r"\s*[·•|].*$", "", title).strip()
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
    if h1:
        title = htmlmod.unescape(re.sub(r"<[^>]+>", "", h1.group(1))).strip()
    pub = re.search(r'article:published_time" content="([^"]+)"', html)
    mod = re.search(r'article:modified_time" content="([^"]+)"', html)
    visible = re.search(r'<time[^>]*dateTime="([^"]+)"', html, re.I)
    last = None
    if mod:
        last = mod.group(1)[:10]
    elif visible:
        last = visible.group(1)[:10]
    elif pub:
        last = pub.group(1)[:10]
    return {"title": title, "last_updated": last}


if __name__ == "__main__":
    import json, sys
    if len(sys.argv) < 2:
        sys.exit("usage: grok_guides_hash.py <html-file> [...]")
    for path in sys.argv[1:]:
        html = Path(path).read_text(encoding="utf-8", errors="replace")
        text = normalize_main_text(html)
        meta = extract_meta(html)
        print(json.dumps({
            "file": path,
            "title": meta["title"],
            "last_updated": meta["last_updated"],
            "sha256": sha256_text(text),
            "chars": len(text),
            "preview_start": text[:120],
            "preview_end": text[-120:],
        }, ensure_ascii=False))
