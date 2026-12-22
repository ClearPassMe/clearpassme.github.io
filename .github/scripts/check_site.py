#!/usr/bin/env python3
"""Small PR check for the static links site (no build, no dependencies).

Fails when a page:
  1. references a local file that does not exist (href/src, og:image/og:url, srcset, CSS url()),
  2. is missing <html lang>, <title> or the viewport meta tag,
  3. loads a resource over plain http:// (blocked as mixed content on the https site).

Usage: python3 .github/scripts/check_site.py [site_root]
"""
import os
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

SITE_HOST = "links.clearpass.me"
SKIP_DIRS = {".git", ".github", ".idea", ".vscode", "node_modules"}
# Attributes that LOAD a resource (mixed content applies); <a href> only navigates.
LOADING = {("img", "src"), ("script", "src"), ("source", "src"), ("video", "src"),
           ("audio", "src"), ("iframe", "src"), ("video", "poster"), ("embed", "src"),
           ("track", "src"), ("object", "data"), ("input", "src")}
# Inline SVG: <image>, <feImage> and <use> fetch their href (SVG 2) or xlink:href (SVG 1.1).
# A "#id" reference to the same document is skipped by resolve(), so only real loads count.
LOADING |= {(tag, attr) for tag in ("image", "feimage", "use") for attr in ("href", "xlink:href")}
# <link href> loads something only for these rel values (not preconnect/canonical/alternate).
LOADING_LINK_RELS = {"stylesheet", "icon", "shortcut", "apple-touch-icon", "mask-icon",
                     "manifest", "preload", "modulepreload", "prefetch"}
def css_urls(css: str):
    """(line offset, url) for every resource reference in CSS text: url(...) and @import "...".

    A small quote-aware scanner, not a regex: it skips /* comments */ and ordinary strings
    (so `content: "url(/x.png)"` is just text), matches `url(` case-insensitively only as a whole
    function name, reads a quoted argument up to its closing quote (so `url("/photo(1).png")`
    is captured completely), and decodes CSS escapes (`\\ `, `\\28 `) the way a browser does."""
    found, i, n = [], 0, len(css)

    def read_escape(j):
        """css[j] is a backslash; return (decoded char, index after the escape)."""
        j += 1
        if j >= n:
            return "", j
        h = j
        while h < n and h - j < 6 and css[h] in "0123456789abcdefABCDEF":
            h += 1
        if h > j:                                    # hex escape, one optional trailing space
            code = int(css[j:h], 16)
            if h < n and css[h] in " \t\n":
                h += 1
            return (chr(code) if 0 < code <= 0x10FFFF else "\ufffd"), h
        if css[j] == "\n":                          # escaped newline: line continuation
            return "", j + 1
        return css[j], j + 1

    def read_string(j):
        """css[j] is a quote; return (decoded content, index after the closing quote)."""
        q, j, out = css[j], j + 1, []
        while j < n and css[j] != q:
            if css[j] == "\\":
                ch, j = read_escape(j)
                out.append(ch)
                continue
            if css[j] == "\n":                      # unterminated string ends at the newline
                break
            out.append(css[j])
            j += 1
        return "".join(out), j + 1

    def skip_blank(j):
        """Skip whitespace and /* comments */ (allowed between @import and its string)."""
        while j < n:
            if css[j].isspace():
                j += 1
            elif css.startswith("/*", j):
                end = css.find("*/", j + 2)
                j = n if end < 0 else end + 2
            else:
                break
        return j

    def word_start(j):
        return j == 0 or not (css[j - 1].isalnum() or css[j - 1] in "-_")

    while i < n:
        c = css[i]
        if css.startswith("/*", i):
            end = css.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c in "\"'":
            _, i = read_string(i)
        elif c == "\\":
            _, i = read_escape(i)
        elif css[i:i + 7].lower() == "@import":
            # @import "x.css" (a bare string, no url()) still loads a stylesheet.
            j = skip_blank(i + 7)
            if j < n and css[j] in "\"'":
                start = i
                url, i = read_string(j)
                if url.strip():
                    found.append((css.count("\n", 0, start), url.strip()))
            else:
                i = j                                # url(...) form is handled below
        elif css[i:i + 4].lower() == "url(" and word_start(i):
            start, j = i, i + 4
            while j < n and css[j].isspace():
                j += 1
            if j < n and css[j] in "\"'":
                url, j = read_string(j)
            else:                                    # unquoted: runs to ")", escapes decoded
                out = []
                while j < n and css[j] != ")":
                    if css[j] == "\\":
                        ch, j = read_escape(j)
                        out.append(ch)
                    else:
                        out.append(css[j])
                        j += 1
                url = "".join(out)
            while j < n and css[j] != ")":
                j += 1
            url = url.strip()
            if url:
                found.append((css.count("\n", 0, start), url))
            i = j + 1
        else:
            i += 1
    return found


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
        self.refs = []          # (line, tag, attr, value, loads): loads = fetched by the page
        self.base_href = None   # first <base href>: every relative URL on the page resolves against it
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
                self.refs.append((line, tag, prop, a["content"].strip(), False))
        link_loads = tag == "link" and bool(set((a.get("rel") or "").lower().split()) & LOADING_LINK_RELS)
        for attr in ("href", "xlink:href", "src", "poster", "data"):
            # <base href> sets the URL other links resolve against; it is not a file to fetch.
            # Only the first one counts (HTML spec).
            if tag == "base":
                if self.base_href is None and a.get("href"):
                    self.base_href = a["href"].strip()
                break
            if a.get(attr) and (attr != "data" or tag == "object"):
                loads = (tag, attr) in LOADING or (tag == "link" and attr == "href" and link_loads)
                self.refs.append((line, tag, attr, a[attr].strip(), loads))
        if a.get("srcset"):
            for url in srcset_urls(a["srcset"]):
                self.refs.append((line, tag, "srcset", url, True))
        if a.get("style"):
            for _, url in css_urls(a["style"]):
                self.refs.append((line, tag, "style", url, True))

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False

    def handle_data(self, data):
        if self.in_style:
            line = self.getpos()[0]
            for offset, url in css_urls(data):
                self.refs.append((line + offset, "style", "url()", url, True))


def resolve(base_url: str, value: str):
    """The absolute URL a reference loads, resolved exactly as a browser does: against the page's
    base URL, with RFC 3986 dot-segment removal ("../" above the root stays at the root, "a/../b"
    is "b" even when "a" does not exist). None for non-web references (#frag, mailto:, data:, ...)."""
    if value.startswith(("#", "mailto:", "tel:", "data:", "javascript:", "sms:", "whatsapp:")):
        return None
    scheme = urlsplit(value).scheme
    if scheme and scheme not in ("http", "https"):
        return None
    url = urlsplit(urljoin(base_url, value))
    # urljoin() leaves an ABSOLUTE reference untouched, so ".." in https://host/a/../b would
    # survive; a browser removes dot segments there too, so normalise the path the same way.
    return urlunsplit((url.scheme, url.netloc, remove_dot_segments(url.path),
                       url.query, url.fragment))


def remove_dot_segments(path: str) -> str:
    """RFC 3986 dot-segment removal for an absolute URL path ("/a/./b/../c" -> "/a/c"),
    clamped at the root like a browser. Empty segments ("//") are kept as they are."""
    out, segs = [], (path or "/").split("/")[1:]
    for seg in segs:
        if seg == "..":
            if out:
                out.pop()
        elif seg != ".":
            out.append(seg)
    if segs and segs[-1] in (".", ".."):
        out.append("")                    # "/a/.." is the directory "/", not a file
    return "/" + "/".join(out)


def local_target(root: Path, url: str):
    """The file in the repo a resolved URL points to, or None if it is on another host."""
    parts = urlsplit(url)
    if parts.hostname != SITE_HOST:
        return None
    path = unquote(parts.path) or "/"
    target = root / path.lstrip("/")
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
        # The page's own URL on the site; a <base href> (itself relative to the page) replaces it
        # as the URL every reference resolves against, which can change both the file a
        # reference points to and whether it loads over http.
        base_url = f"https://{SITE_HOST}/{rel.as_posix()}"
        if parser.base_href:
            base_url = urljoin(base_url, parser.base_href)
        for line, tag, attr, value, loads in parser.refs:
            url = resolve(base_url, value)
            if url is None:
                continue
            if loads and url.lower().startswith("http://"):
                shown = value if url == value else f"{value} (resolves to {url})"
                errors.append(f"{rel}:{line}: <{tag} {attr}> loads over insecure http: {shown}")
                continue
            target = local_target(root, url)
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
        print(f"::error::{e}" if "GITHUB_ACTIONS" in os.environ else f"ERROR {e}")
    print(f"Checked {len(pages)} page(s): {len(errors)} error(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
