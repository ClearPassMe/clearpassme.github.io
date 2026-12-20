#!/usr/bin/env python3
"""Small PR check for the static links site (no build, no dependencies).

Fails when a page:
  1. references a local file that does not exist (href/src, og:image/og:url, srcset, CSS url()),
  2. is missing <html lang>, <title> or the viewport meta tag,
  3. loads a resource over plain http:// (blocked as mixed content on the https site).

Usage: python3 .github/scripts/check_site.py [site_root]
"""
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

SITE_HOST = "links.clearpass.me"
SKIP_DIRS = {".git", ".github", ".idea", ".vscode", "node_modules"}
# Attributes that LOAD a resource (mixed content applies); <a href> only navigates.
LOADING = {("img", "src"), ("script", "src"), ("link", "href"), ("source", "src"),
           ("video", "src"), ("audio", "src"), ("iframe", "src"), ("video", "poster")}
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)")


def srcset_urls(value: str):
    """URLs in a srcset, parsed like the HTML spec: a candidate's URL is a run of non-whitespace
    (so commas inside it, e.g. in data: URLs, are kept), and only a comma after the descriptors
    ends the candidate."""
    urls, i, n = [], 0, len(value)
    while i < n:
        while i < n and (value[i].isspace() or value[i] == ","):
            i += 1
        start = i
        while i < n and not value[i].isspace():
            i += 1
        url = value[start:i]
        if url.endswith(","):
            url = url.rstrip(",")       # "a.png," -> candidate ends right here
        else:
            depth = 0                   # skip descriptors up to the next top-level comma
            while i < n:
                c = value[i]
                i += 1
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth = max(0, depth - 1)
                elif c == "," and depth == 0:
                    break
        if url:
            urls.append(url)
    return urls


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.refs = []          # (line, tag, attr, value)
        self.lang = None
        self.has_title = False
        self.has_viewport = False
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        line = self.getpos()[0]
        if tag == "html":
            self.lang = (a.get("lang") or "").strip()
        elif tag == "title":
            self.has_title = True
        elif tag == "style":
            self.in_style = True
        elif tag == "meta":
            if (a.get("name") or "").lower() == "viewport":
                self.has_viewport = True
            prop = (a.get("property") or a.get("name") or "").lower()
            if prop in ("og:image", "og:url", "twitter:image") and a.get("content"):
                self.refs.append((line, tag, prop, a["content"].strip()))
        for attr in ("href", "src", "poster"):
            if a.get(attr):
                self.refs.append((line, tag, attr, a[attr].strip()))
        if a.get("srcset"):
            for url in srcset_urls(a["srcset"]):
                self.refs.append((line, tag, "srcset", url))
        if a.get("style"):
            for m in CSS_URL.finditer(a["style"]):
                self.refs.append((line, tag, "style", m.group(1).strip()))

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False

    def handle_data(self, data):
        if self.in_style:
            line = self.getpos()[0]
            for m in CSS_URL.finditer(data):
                self.refs.append((line, "style", "url()", m.group(1).strip()))


def local_target(root: Path, page: Path, value: str):
    """Return the file a reference points to inside the site, or None if it is external/not a file."""
    if value.startswith(("#", "mailto:", "tel:", "data:", "javascript:", "sms:", "whatsapp:")):
        return None
    parts = urlsplit(value)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return None
    if parts.netloc:
        # Absolute (https://host/...) or protocol-relative (//host/...): only this site's own
        # host maps to a file in the repo; any other host is external.
        if parts.hostname != SITE_HOST:
            return None
        path = parts.path or "/"
    else:
        path = parts.path
        if not path:
            return None
    path = unquote(path)
    target = (root / path.lstrip("/")) if path.startswith("/") else (page.parent / path)
    if path.endswith("/") or target.is_dir():
        target = target / "index.html"
    return target


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    pages = sorted(p for p in root.rglob("*.html") if not SKIP_DIRS & set(p.relative_to(root).parts))
    errors = []
    for page in pages:
        rel = page.relative_to(root)
        parser = Page()
        parser.feed(page.read_text(encoding="utf-8"))
        if not parser.lang:
            errors.append(f"{rel}: <html> has no lang attribute")
        if not parser.has_title:
            errors.append(f"{rel}: missing <title>")
        if not parser.has_viewport:
            errors.append(f"{rel}: missing <meta name=\"viewport\">")
        for line, tag, attr, value in parser.refs:
            if value.lower().startswith("http://") and ((tag, attr) in LOADING or attr in ("url()", "style", "srcset")):
                errors.append(f"{rel}:{line}: <{tag} {attr}> loads over insecure http: {value}")
                continue
            target = local_target(root, page, value)
            if target is None:
                continue
            try:
                target.resolve().relative_to(root)
            except ValueError:
                errors.append(f"{rel}:{line}: <{tag} {attr}> points outside the site: {value}")
                continue
            if not target.is_file():
                errors.append(f"{rel}:{line}: <{tag} {attr}> -> missing file: {value}")
    for e in errors:
        # GitHub Actions annotation, plus a readable line locally.
        print(f"::error::{e}" if "GITHUB_ACTIONS" in __import__("os").environ else f"ERROR {e}")
    print(f"Checked {len(pages)} page(s): {len(errors)} error(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
