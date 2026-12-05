"""Download the 100-document corpus listed in corpus/indian_banking_rag_100_documents.md.

Reads the "Category-Wise Master Download Catalog" (section 1 of the catalog; later sections repeat the same IDs
grouped by bank and are ignored), downloads every document and writes a manifest with SHA-256 and status.

Layout (as the catalog's setup notes ask):
    corpus/{category_slug}/{bank_slug}/{year}/{doc_id}.pdf     Direct PDF
    corpus/{category_slug}/{bank_slug}/{year}/{doc_id}.html    Official Page (+ {doc_id}.md, the page as Markdown)

Download rules from the catalog notes:
  * a standard browser User-Agent and `Accept: application/pdf` (NSE/BSE reject default python/curl agents);
  * polite rate limiting: a random 1-2 s pause before every request;
  * RBI "Official Page" links point at rbi.org.in pages (rbidocs.rbi.org.in PDFs need human verification),
    so the page HTML is saved and converted to Markdown for chunking.

Every file is checked before it is kept: a "PDF" must start with %PDF-, a page must not be a block/verification page.
Re-running skips files that are already present and valid, so an interrupted run resumes.

    python scripts/build_corpus.py --dry-run                 # print the plan, no network
    python scripts/build_corpus.py                           # download everything
    python scripts/build_corpus.py --only AR-01,RBI-03       # some IDs
    python scripts/build_corpus.py --category annual-reports --force

Standard library only (truststore or certifi are used for TLS if installed). Downloaded files are git-ignored.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import http.cookiejar
import random
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "corpus" / "indian_banking_rag_100_documents.md"
OUT = ROOT / "corpus"
MANIFEST_NAME = "rag100_manifest.csv"

CATEGORIES = {  # ID prefix -> category slug (folder name)
    "AR": "annual-reports",
    "IP": "investor-presentations",
    "RBI": "rbi-policy-documents",
    "FL": "financial-literacy",
}
DIRECT_PDF, OFFICIAL_PAGE = "Direct PDF", "Official Page"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
ACCEPT_PDF = "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8"
ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
# Exchange archives check the Referer, and NSE also wants the session cookies its home page sets.
REFERERS = {
    "nsearchives.nseindia.com": "https://www.nseindia.com/",
    "www.nseindia.com": "https://www.nseindia.com/",
    "www.bseindia.com": "https://www.bseindia.com/",
}
NSE_HOME = "https://www.nseindia.com/"
BLOCK_MARKERS = ("captcha", "verify you are human", "are you a robot", "request rejected", "access denied",
                 "attention required", "the requested url was rejected", "enable javascript and cookies")

MANIFEST_FIELDS = ["doc_id", "category", "institution", "year", "title", "type", "url", "local_path", "status",
                   "http_status", "content_type", "bytes", "sha256", "fetched_at", "error"]


# ---------------------------------------------------------------- catalog
@dataclass
class Doc:
    doc_id: str
    institution: str
    year: str
    title: str
    type: str
    url: str
    category: str = ""
    result: Dict[str, str] = field(default_factory=dict)

    @property
    def is_pdf(self) -> bool:
        return self.type == DIRECT_PDF

    def path(self, root: Path) -> Path:
        ext = ".pdf" if self.is_pdf else ".html"
        return root / self.category / slugify(self.institution) / slugify(self.year) / f"{self.doc_id}{ext}"


def slugify(text: str) -> str:
    s = text.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-") or "unknown"


_ROW = re.compile(r"^\|\s*`(?P<id>[A-Z]+-\d+)`\s*\|(?P<rest>.*)\|\s*$")


def parse_catalog(text: str) -> List[Doc]:
    """Rows of section 1 only, first occurrence of each ID. Raises if a row is malformed."""
    docs: Dict[str, Doc] = {}
    in_catalog = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("## "):
            in_catalog = line.startswith("## 1.")
            continue
        m = _ROW.match(line) if in_catalog else None
        if not m:
            continue
        cells = [c.strip() for c in m.group("rest").split("|")]
        if len(cells) != 5:
            raise ValueError(f"catalog line {n}: expected 6 columns, got {len(cells) + 1}")
        institution, year, title, kind, url = cells
        doc_id = m.group("id")
        prefix = doc_id.split("-")[0]
        if prefix not in CATEGORIES:
            raise ValueError(f"catalog line {n}: unknown ID prefix {prefix!r}")
        if kind not in (DIRECT_PDF, OFFICIAL_PAGE):
            raise ValueError(f"catalog line {n}: unknown type {kind!r}")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"catalog line {n}: not a URL: {url!r}")
        docs.setdefault(doc_id, Doc(doc_id, institution, year, html.unescape(title), kind, url, CATEGORIES[prefix]))
    return list(docs.values())


# ---------------------------------------------------------------- HTML -> Markdown
class _MarkdownParser(HTMLParser):
    # not "form": ASP.NET pages (rbi.org.in) wrap the whole body in one <form>
    SKIP = {"script", "style", "noscript", "head", "nav", "footer", "iframe", "svg", "button", "select"}
    BLOCK = {"p", "div", "section", "article", "main", "ul", "ol", "table", "blockquote", "center", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self.skip = 0
        self.row: Optional[List[str]] = None
        self.cell: Optional[List[str]] = None
        self.href: Optional[str] = None

    def _emit(self, s: str):
        (self.cell if self.cell is not None else self.out).append(s)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self._emit("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self._emit("\n- ")
        elif tag == "br":
            self._emit(" " if self.cell is not None else "\n")
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []
        elif tag == "a":
            self.href = dict(attrs).get("href")
        elif tag in self.BLOCK:
            self._emit("\n\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in ("td", "th") and self.cell is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip().replace("|", "\\|")
            if self.row is not None:
                self.row.append(text)
            else:
                self.out.append(text)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            cells = [c for c in self.row if c]
            if len(cells) == 1:  # layout table (RBI pages): plain text, not a one-column table
                self.out.append("\n\n" + cells[0].replace("\\|", "|") + "\n\n")
            elif cells:
                self.out.append("\n| " + " | ".join(self.row) + " |")
            self.row = None
        elif tag == "table":
            self.out.append("\n\n")
        elif tag == "a":
            self.href = None
        elif re.fullmatch(r"h[1-6]", tag) or tag in self.BLOCK:
            self._emit("\n\n")

    def handle_data(self, data):
        if self.skip:
            return
        if self.href and self.href.lower().split("?")[0].endswith(".pdf") and data.strip():
            self._emit(f"[{data.strip()}]({self.href})")
        else:
            self._emit(data)


def html_to_markdown(page: str) -> str:
    p = _MarkdownParser()
    p.feed(page)
    p.close()
    text = "".join(p.out)
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


# ---------------------------------------------------------------- validation
def looks_like_pdf(head: bytes) -> bool:
    return b"%PDF-" in head[:1024]


def page_problem(page: str) -> Optional[str]:
    """None if the HTML looks like a real document page, else the reason it was rejected."""
    lower = page.lower()
    visible = html_to_markdown(page)
    for marker in BLOCK_MARKERS:
        if marker in lower and len(visible) < 5000:
            return f"blocked or verification page ({marker!r})"
    if len(visible) < 500:
        return f"page has almost no text ({len(visible)} chars)"
    return None


def decode_html(body: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I) or \
        re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
    charset = m.group(1) if m else "utf-8"
    charset = charset.decode() if isinstance(charset, bytes) else charset
    try:
        return body.decode(charset, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def is_valid_existing(doc: Doc, path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    if doc.is_pdf:
        with path.open("rb") as f:
            return looks_like_pdf(f.read(1024))
    return page_problem(path.read_text(encoding="utf-8", errors="replace")) is None


# ---------------------------------------------------------------- HTTP
def _ssl_context() -> ssl.SSLContext:
    try:  # OS trust store: some Indian bank/RBI hosts serve incomplete certificate chains
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class Fetcher:
    def __init__(self, delay=(1.0, 2.0), timeout=120, retries=3, verbose=True):
        self.delay, self.timeout, self.retries, self.verbose = delay, timeout, retries, verbose
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                                  urllib.request.HTTPSHandler(context=_ssl_context()))
        self.nse_primed = False

    def _pause(self):
        time.sleep(random.uniform(*self.delay))

    def _headers(self, url: str, want_pdf: bool) -> Dict[str, str]:
        parts = urlsplit(url)
        return {
            "User-Agent": UA,
            "Accept": ACCEPT_PDF if want_pdf else ACCEPT_HTML,
            "Accept-Language": "en-IN,en;q=0.9",
            "Referer": REFERERS.get(parts.hostname or "", f"{parts.scheme}://{parts.netloc}/"),
        }

    def _prime_nse(self):
        """NSE archives often answer 401/403 until the client holds the cookies set by nseindia.com."""
        if self.nse_primed:
            return
        self.nse_primed = True
        self._pause()
        try:
            req = urllib.request.Request(NSE_HOME, headers=self._headers(NSE_HOME, False))
            with self.opener.open(req, timeout=30) as r:
                r.read(1 << 16)
        except Exception as e:  # priming is best-effort
            self.log(f"    NSE cookie priming failed: {e!r}"[:200])

    def log(self, msg: str):
        if self.verbose:
            print(msg, flush=True)

    def download(self, url: str, dest: Path, want_pdf: bool):
        """Stream url to dest.part. Returns (http_status, content_type, part_path). Raises on final failure."""
        part = dest.with_name(dest.name + ".part")
        last: Exception = RuntimeError("no attempt made")
        for attempt in range(1, self.retries + 1):
            self._pause()
            try:
                req = urllib.request.Request(url, headers=self._headers(url, want_pdf))
                with self.opener.open(req, timeout=self.timeout) as r:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with part.open("wb") as f:
                        while True:
                            block = r.read(1 << 20)
                            if not block:
                                break
                            f.write(block)
                    return r.status, r.headers.get("Content-Type", ""), part
            except urllib.error.HTTPError as e:
                last = e
                host = urlsplit(url).hostname or ""
                if e.code in (401, 403) and "nseindia.com" in host and not self.nse_primed:
                    self._prime_nse()
                    continue
                if e.code not in (403, 408, 425, 429, 500, 502, 503, 504):
                    break
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as e:
                last = e
                if isinstance(getattr(e, "reason", e), ssl.SSLError) and shutil.which("curl"):
                    # old TLS stacks (macOS system Python = LibreSSL 2.8) fail some handshakes that curl completes
                    self.log("    TLS handshake failed in Python, retrying with curl")
                    return self._curl(url, part, self._headers(url, want_pdf))
            if attempt < self.retries:
                wait = 2 ** attempt + random.uniform(0, 1)
                self.log(f"    retry {attempt}/{self.retries - 1} in {wait:.0f}s: {last!r}"[:200])
                time.sleep(wait)
        part.unlink(missing_ok=True)
        raise last

    def _curl(self, url: str, part: Path, headers: Dict[str, str]):
        part.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["curl", "-sS", "-L", "--fail", "--max-time", str(self.timeout), "-o", str(part),
               "-w", "%{http_code} %{content_type}"]
        for k, v in headers.items():
            cmd += ["-H", f"{k}: {v}"]
        p = subprocess.run(cmd + ["--", url], capture_output=True, text=True)
        if p.returncode:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"curl exit {p.returncode}: {p.stderr.strip()[:200]}")
        code, _, ctype = p.stdout.strip().partition(" ")
        return int(code or 0), ctype, part


# ---------------------------------------------------------------- build
def fetch_one(doc: Doc, root: Path, fetcher: Fetcher, force: bool, markdown: bool) -> Dict[str, str]:
    dest = doc.path(root)
    row = {"local_path": _rel(dest), "status": "", "http_status": "", "content_type": "", "bytes": "",
           "sha256": "", "fetched_at": "", "error": ""}
    if not force and is_valid_existing(doc, dest):
        if markdown and not doc.is_pdf and not dest.with_suffix(".md").exists():
            dest.with_suffix(".md").write_text(html_to_markdown(dest.read_text(encoding="utf-8")), encoding="utf-8")
        row.update(status="cached", bytes=str(dest.stat().st_size), sha256=sha256_of(dest))
        return row
    try:
        status, ctype, part = fetcher.download(doc.url, dest, doc.is_pdf)
    except Exception as e:
        code = getattr(e, "code", "")
        row.update(status="failed", http_status=str(code), error=repr(e)[:300])
        return row
    row.update(http_status=str(status), content_type=ctype, fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    with part.open("rb") as f:
        body_head = f.read(1024)
    if doc.is_pdf:
        if not looks_like_pdf(body_head):
            snippet = re.sub(r"\s+", " ", body_head[:120].decode("latin-1"))
            part.unlink(missing_ok=True)
            row.update(status="failed", error=f"not a PDF (Content-Type {ctype or '?'}): {snippet}")
            return row
    else:
        page = decode_html(part.read_bytes(), ctype)
        problem = page_problem(page)
        if problem:
            part.unlink(missing_ok=True)
            row.update(status="failed", error=problem)
            return row
        part.write_text(page, encoding="utf-8")  # store as UTF-8 regardless of the source charset
        if markdown:
            dest.with_suffix(".md").write_text(html_to_markdown(page), encoding="utf-8")
    part.replace(dest)  # a half-written download is never mistaken for a finished one
    row.update(status="downloaded", bytes=str(dest.stat().st_size), sha256=sha256_of(dest))
    return row


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


def write_manifest(docs: List[Doc], path: Path):
    """Merge into an existing manifest so a partial run (--only/--category) keeps the other rows."""
    rows: Dict[str, Dict[str, str]] = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            rows = {r["doc_id"]: r for r in csv.DictReader(f)}
    for d in docs:
        rows[d.doc_id] = {"doc_id": d.doc_id, "category": d.category, "institution": d.institution, "year": d.year,
                          "title": d.title, "type": d.type, "url": d.url, **d.result}
    order = {d: i for i, d in enumerate(rows)}
    key = lambda r: (list(CATEGORIES).index(r["doc_id"].split("-")[0]), int(r["doc_id"].split("-")[1]), order[r["doc_id"]])
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(rows.values(), key=key))
    tmp.replace(path)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--catalog", default=str(CATALOG))
    ap.add_argument("--out", default=str(OUT), help="root folder for the category/bank/year layout (default corpus/)")
    ap.add_argument("--manifest", default=None, help=f"default <out>/{MANIFEST_NAME}")
    ap.add_argument("--only", default="", help="comma-separated IDs, e.g. AR-01,RBI-03")
    ap.add_argument("--category", choices=list(CATEGORIES.values()), action="append")
    ap.add_argument("--force", action="store_true", help="download again even if a valid file exists")
    ap.add_argument("--dry-run", action="store_true", help="print the plan; no network, nothing written")
    ap.add_argument("--no-markdown", dest="markdown", action="store_false", help="do not write .md for Official Pages")
    ap.add_argument("--delay-min", type=float, default=1.0)
    ap.add_argument("--delay-max", type=float, default=2.0)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--retries", type=int, default=3)
    a = ap.parse_args(argv)

    docs = parse_catalog(Path(a.catalog).read_text(encoding="utf-8"))
    if a.only:
        wanted = {s.strip().upper() for s in a.only.split(",") if s.strip()}
        unknown = wanted - {d.doc_id for d in docs}
        if unknown:
            ap.error(f"IDs not in the catalog: {', '.join(sorted(unknown))}")
        docs = [d for d in docs if d.doc_id in wanted]
    if a.category:
        docs = [d for d in docs if d.category in a.category]
    root = Path(a.out)
    manifest = Path(a.manifest) if a.manifest else root / MANIFEST_NAME

    if a.dry_run:
        for d in docs:
            print(f"{d.doc_id:7} {d.type:13} {_rel(d.path(root))}")
        n_pdf = sum(d.is_pdf for d in docs)
        print(f"\n{len(docs)} documents: {n_pdf} Direct PDF, {len(docs) - n_pdf} Official Page -> {_rel(root)}")
        return 0

    fetcher = Fetcher((a.delay_min, a.delay_max), a.timeout, a.retries)
    t0 = time.perf_counter()
    for i, d in enumerate(docs, 1):
        d.result = fetch_one(d, root, fetcher, a.force, a.markdown)
        r = d.result
        size = f"{int(r['bytes']) / 1e6:.1f} MB" if r["bytes"] else ""
        print(f"[{i}/{len(docs)}] {d.doc_id:7} {r['status']:10} {size:>9}  "
              + (r["error"][:110] if r["error"] else r["local_path"]), flush=True)
        write_manifest([d], manifest)  # after every document, so an interrupted run keeps its record

    failed = [d for d in docs if d.result["status"] == "failed"]
    ok = len(docs) - len(failed)
    total = sum(int(d.result["bytes"] or 0) for d in docs)
    print(f"\n{ok}/{len(docs)} documents ok ({total / 1e6:.0f} MB) in {time.perf_counter() - t0:.0f}s. "
          f"Manifest: {_rel(manifest)}")
    if failed:
        print(f"{len(failed)} failed. Re-run to retry. If one keeps failing (e.g. a CDN that blocks scripts), "
              "download it in a browser, save it at the path shown and re-run: a valid file there counts as done.")
        for d in failed:
            print(f"  {d.doc_id:7} {d.url}\n          {d.result['error'][:200]}\n          save as: {d.result['local_path']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
