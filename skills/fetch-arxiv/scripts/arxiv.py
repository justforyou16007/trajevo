"""arXiv for material collection: search papers, get metadata, save the full text (HTML
version converted to plain text) or the PDF.

    python arxiv.py search "long-horizon terminal agents" [--limit 10] [--sort relevance|submittedDate]
    python arxiv.py get 2610.02826
    python arxiv.py text 2610.02826 DEST.txt
    python arxiv.py pdf 2610.02826 DEST.pdf

Prints JSON. HTTPS_PROXY is honoured; ARXIV_API_URL / ARXIV_URL override the endpoints.
Be polite: the API asks for at most one request every three seconds.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

API = os.environ.get("ARXIV_API_URL", "https://export.arxiv.org/api/query")
WEB = os.environ.get("ARXIV_URL", "https://arxiv.org").rstrip("/")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_BYTES = 50 * 1024 * 1024


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "trajevo-fetch-arxiv"})
    with urllib.request.urlopen(request, timeout=120) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SystemExit(f"{url} is larger than {MAX_BYTES} bytes")
    return data


def _entries(xml_text: bytes) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    out = []
    for entry in root.findall(f"{ATOM}entry"):
        def text(tag: str) -> str:
            node = entry.find(f"{ATOM}{tag}")
            return re.sub(r"\s+", " ", node.text or "").strip() if node is not None else ""

        arxiv_id = text("id").rsplit("/abs/", 1)[-1]
        pdf = next((link.get("href") for link in entry.findall(f"{ATOM}link") if link.get("title") == "pdf"), None)
        out.append({"id": arxiv_id, "title": text("title"), "published": text("published"),
                    "authors": [re.sub(r"\s+", " ", a.findtext(f"{ATOM}name") or "").strip()
                                for a in entry.findall(f"{ATOM}author")],
                    "summary": text("summary"), "pdf": pdf, "html": f"{WEB}/html/{arxiv_id}"})
    return out


def search(query: str, limit: int, sort: str) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"search_query": f"all:{query}", "start": "0", "max_results": str(limit),
                                     "sortBy": sort, "sortOrder": "descending"})
    return _entries(_get(f"{API}?{params}"))


def get(arxiv_id: str) -> dict[str, Any]:
    entries = _entries(_get(f"{API}?{urllib.parse.urlencode({'id_list': arxiv_id})}"))
    if not entries:
        raise SystemExit(f"no paper {arxiv_id}")
    return entries[0]


class _Text(HTMLParser):
    """HTML -> readable text: drops scripts, styles, MathML and navigation; keeps paragraphs."""

    SKIP = {"script", "style", "math", "nav", "header", "footer", "button"}
    BLOCK = {"p", "div", "section", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "figcaption", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        if tag in ("h1", "h2", "h3", "h4"):
            self.parts.append("#" * int(tag[1]) + " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    text = re.sub(r"[ \t]+", " ", "".join(parser.parts))
    return re.sub(r"\n\s*\n+", "\n\n", text).strip() + "\n"


def save_text(arxiv_id: str, dest: Path) -> dict[str, Any]:
    url = f"{WEB}/html/{arxiv_id}"
    text = html_to_text(_get(url).decode("utf-8", errors="replace"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return {"url": url, "dest": str(dest), "chars": len(text)}


def save_pdf(arxiv_id: str, dest: Path) -> dict[str, Any]:
    url = f"{WEB}/pdf/{arxiv_id}"
    data = _get(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return {"url": url, "dest": str(dest), "bytes": len(data)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--sort", default="relevance", choices=["relevance", "submittedDate", "lastUpdatedDate"])
    sub.add_parser("get").add_argument("id")
    for name in ("text", "pdf"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("dest", type=Path)
    args = parser.parse_args(argv)
    if args.cmd == "search":
        out: Any = search(args.query, args.limit, args.sort)
    elif args.cmd == "get":
        out = get(args.id)
    elif args.cmd == "text":
        out = save_text(args.id, args.dest)
    else:
        out = save_pdf(args.id, args.dest)
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
