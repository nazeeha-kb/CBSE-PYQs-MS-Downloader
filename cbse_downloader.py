#!/usr/bin/env python3
"""
CBSE Previous-Year-Question-Paper & Marking-Scheme downloader.

Scrapes the two official CBSE listing pages, keeps only the subjects in
config.py, and files the PDFs under:

    CBSE Resources/Class <10|12>/<year>/<PYQs|Marking scheme>/<Subject> - <Exam type>.pdf

Run `python cbse_downloader.py --help` for options. See README.md.

Design notes (learned from inspecting the real pages):
  * Each section is introduced by a heading such as
    "Question Paper for Class XII (Compartment Examination 2026)" followed by a
    table of  SUBJECT NAME | DOWNLOAD.  Year/class/exam type come from that heading.
  * The URL path ALSO encodes year/class/exam type (e.g. /2026-COMPTT/XII/).
    Heading and URL are cross-checked; any disagreement goes to manual review
    instead of being silently trusted.
  * Most links are .zip archives, not .pdf. Archives are unpacked and only the
    PDFs inside are kept (original bytes, untouched).
  * Some archives are shared by several subjects (e.g. one Math.zip for both
    Class X Standard and Basic). Those are split by the file names inside the
    archive when that can be done unambiguously; otherwise the archive is parked
    in "_Needs review" and logged.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import sys
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

import config as cfg

try:  # optional
    from tqdm import tqdm
except ImportError:  # pragma: no cover
    tqdm = None

try:  # optional: lets the tool read a PDF's first page to settle conflicting labels
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
DOC_EXT = {".pdf", ".zip", ".rar"}
HTML_EXT = {".html", ".htm", ".php", ".aspx", ".asp"}
RESOURCE_PATH_RE = re.compile(r"/(question-paper|marking-scheme)/", re.I)
GENERIC_LINK_TEXT = {"download", "click here", "view", "pdf", "link", "open", "here", "download pdf"}
HEADER_WORDS = {"subject name", "download", "file type", "file size", "subject"}
SIZE_RE = re.compile(r"^\.?\d+(?:\.\d+)?\s*(?:[KMG]?B+)?(?:\s*[KMG]?B+)?$", re.I)
FILETYPE_RE = re.compile(r"^(pdf|zip|rar|file)$", re.I)
NO_RETRY_STATUS = {400, 401, 403, 404, 410}
FILE_DEADLINE_SECONDS = 600     # hard cap per file, even if bytes keep trickling in
ARCHIVE_EXT = {".zip", ".rar"}

DOWNLOADED, EXISTS, FAILED, REVIEW = "downloaded", "already_exists", "failed", "manual_review"
SKIPPED = "skipped_out_of_range"
REUSED, INVALID = "reused_migrated", "invalid_or_incomplete"
# Resolution outcomes for entries whose heading / URL / file name disagreed
RESOLVED_NOTE = "resolved"
RES_NAME = {"PYQ": "Question papers", "MS": "Marking schemes"}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def normalize(text: str, strip_code: bool = True) -> str:
    """Lower-case, '&'->'and', collapse punctuation/whitespace, drop trailing 3-digit code."""
    t = unicodedata.normalize("NFKC", str(text)).lower()
    t = re.sub(r"(?:/?td>)+\s*$", "", t)          # CBSE markup glitch: "FRENCH/td>"
    t = t.replace("&", " and ")
    t = re.sub(r"[\W_]+", " ", t).strip()
    if strip_code:
        t = re.sub(r"(?<=\s)\d{3}$", "", t).strip()   # "FRONT OFFICE OPERATION-810"
    return t


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    return name or "unnamed"


def canonical_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.netloc.lower()}{unquote(p.path).lower()}"


def url_ext(url: str) -> str:
    return PurePosixPath(unquote(urlparse(url).path)).suffix.lower()


def url_stem_tokens(url: str) -> set:
    stem = PurePosixPath(unquote(urlparse(url).path)).stem
    return set(normalize(stem, strip_code=False).split())


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pdf_status(path: Path) -> str:
    """'valid'   : PDF header + end-of-file marker present
       'suspect' : header present but no %%EOF near the end (possibly truncated)
       'invalid' : too small / not a PDF / unreadable"""
    try:
        size = path.stat().st_size
        if size < 100:
            return "invalid"
        with open(path, "rb") as f:
            head = f.read(1024)
            f.seek(max(0, size - 4096))
            tail = f.read()
        if b"%PDF-" not in head:
            return "invalid"
        return "valid" if b"%%EOF" in tail else "suspect"
    except OSError:
        return "invalid"


def is_valid_pdf(path: Path) -> bool:
    """Usable PDF (header present). 'suspect' files are handled separately by callers."""
    return pdf_status(path) in ("valid", "suspect")


def exam_label(folder: str) -> str:
    """Entry.exam already holds the normalised folder name; kept for readability."""
    return folder or ""


def exam_folder_from_text(text: str):
    """Look for exam-category words in free text (headings, URL paths, file names).

    Returns (original_label|None, folder|None, ambiguous: bool).
    ambiguous=True when SEVERAL different categories are named.
    """
    t = (text or "").lower()
    found = []
    for pat, orig, folder in cfg.EXAM_PATTERNS:
        if re.search(pat, t):
            found.append((orig, folder))
    folders = {f for _, f in found}
    if not found:
        return None, None, False
    if len(folders) > 1:
        return None, None, True
    return found[0][0], found[0][1], False


def say(msg: str = "") -> None:
    if tqdm is not None:
        tqdm.write(msg)
    else:
        print(msg)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class RawLink:
    resource: str                 # "PYQ" | "MS"  (which page it came from)
    page_url: str
    url: str
    link_text: str
    subject_candidates: list
    heading: str


@dataclass
class Match:
    status: str                   # "match" | "ambiguous" | "none"
    subjects: list = field(default_factory=list)
    note: str = ""
    combined: bool = False


@dataclass
class Entry:
    raw: RawLink
    label: str
    cls: object = None
    year: object = None
    exam: object = None           # NORMALISED folder: Regular | Compartment | Second Board
    exam_original: str = ""       # wording CBSE used (Compartment / Supplementary / COMPTT / Second Board / Regular)
    exam_inferred: bool = False   # True when no exam word was in the heading (assumed Regular)
    reasons_note: str = ""        # informational: how an inferred value was obtained
    url_exam: object = None       # folder suggested by the URL path (cross-check only)
    url_year: object = None
    heading_year: object = None
    issues: list = field(default_factory=list)      # could not classify
    conflicts: list = field(default_factory=list)   # heading/URL disagree etc.
    conflict_kinds: set = field(default_factory=set)  # year | class | exam | subject | source
    match: Match = field(default_factory=lambda: Match("none"))
    decision: str = "ignore"      # ignore | target | verify | review
    reasons: list = field(default_factory=list)
    canon: str = ""

    @property
    def resource(self) -> str:
        return self.raw.resource


@dataclass
class Target:
    entry: Entry
    subject: cfg.SubjectDef
    verify: bool = False            # conflicting info: file is examined before it is filed
    year_override: object = None    # set when content evidence settled a conflict
    exam_override: object = None
    exam_original_override: str = ""
    resolution: str = ""            # human-readable explanation of how a conflict was settled

    @property
    def year(self):
        return self.year_override or self.entry.year

    @property
    def exam(self):
        return self.exam_override or self.entry.exam

    @property
    def exam_original(self):
        return self.exam_original_override or self.entry.exam_original

    def dest_dir(self, root: Path) -> Path:
        e = self.entry
        return root / f"Class {e.cls}" / str(self.year) / cfg.RESOURCE_FOLDERS[e.resource] / self.exam

    def base_name(self) -> str:
        return sanitize_filename(f"{self.subject.name} - {self.exam}")


@dataclass
class Row:
    cls: object
    year: object
    subject: str
    resource: str
    exam: str            # normalised folder
    url: str
    path: str
    status: str
    error: str = ""
    note: str = ""
    exam_original: str = ""
    validation: str = ""   # valid | unverified-ending | invalid | n/a


# --------------------------------------------------------------------------
# Subject matching (conservative: exact aliases only)
# --------------------------------------------------------------------------
class SubjectMatcher:
    def __init__(self, subjects=None, combined=None):
        subjects = subjects if subjects is not None else cfg.SUBJECTS
        combined = combined if combined is not None else cfg.COMBINED_LABELS
        self.defs = subjects
        self.by_name = {c: {d.name: d for d in defs} for c, defs in subjects.items()}
        self.alias_map = {}
        for c, defs in subjects.items():
            m = {}
            for d in defs:
                for a in tuple(d.aliases) + (d.name,):
                    lst = m.setdefault(normalize(a), [])
                    if d not in lst:
                        lst.append(d)
            self.alias_map[c] = m
        self.combined = {
            c: {normalize(k): [self.by_name[c][n] for n in v] for k, v in combined.get(c, {}).items()}
            for c in subjects
        }

    def match(self, label: str, cls: int) -> Match:
        n = normalize(label)
        if not n:
            return Match("none", note="empty label")
        comb = self.combined.get(cls, {}).get(n)
        if comb:
            return Match("match", comb, "row covers several subjects in one file", combined=True)
        hits = self.alias_map.get(cls, {}).get(n)
        if hits:
            if len(hits) == 1:
                return Match("match", list(hits))
            return Match("ambiguous", list(hits), f"'{label}' maps to several configured subjects")
        # A label that is merely LESS specific than a configured alias
        # (e.g. just "HINDI" or "MATHEMATICS") is ambiguous: log, never download.
        lt = set(n.split())
        amb = []
        for alias, defs in self.alias_map.get(cls, {}).items():
            if lt < set(alias.split()):
                for d in defs:
                    if d not in amb:
                        amb.append(d)
        if amb:
            return Match("ambiguous", amb,
                         f"'{label}' is less specific than: " + ", ".join(d.name for d in amb))
        return Match("none")

    def match_any_class(self, label: str):
        """Used when the class could not be determined."""
        found = [(c, self.match(label, c)) for c in self.defs]
        return [(c, m) for c, m in found if m.status != "none"]


MATCHER = SubjectMatcher()


def match_subject(label: str, cls: int) -> Match:
    return MATCHER.match(label, cls)


def has_conflict(sd: cfg.SubjectDef, tokens: set) -> bool:
    """File name suggests a sibling subject (e.g. 'basic' under Standard)."""
    return bool(sd.reject & tokens) and not (sd.accept & tokens)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class FetchError(Exception):
    pass


class InvalidFile(FetchError):
    pass


class Throttle:
    def __init__(self, delay: float):
        self.delay, self.last = delay, 0.0

    def wait(self) -> None:
        gap = time.monotonic() - self.last
        if self.last and gap < self.delay:
            time.sleep(self.delay - gap)
        self.last = time.monotonic()


@dataclass
class Ctx:
    session: requests.Session
    throttle: Throttle
    retries: int
    root: Path
    work_dir: Path
    tmp_dir: Path
    state: dict
    include_conflicts: bool = False
    years: list = field(default_factory=list)
    reused: set = field(default_factory=set)       # paths carried over by the migration this run
    quarantine_cache: dict = field(default_factory=dict)


def make_session(insecure: bool = False) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": cfg.USER_AGENT, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.8"})
    if insecure:
        s.verify = False
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
    return s


def _backoff(attempt: int, response=None) -> float:
    """Exponential backoff with jitter; honours a numeric Retry-After header."""
    if response is not None:
        ra = response.headers.get("Retry-After", "")
        if ra.isdigit():
            return min(120.0, float(ra))
    return min(30.0, 2 ** attempt) + random.uniform(0, 1.0)


def fetch_page(ctx: Ctx, url: str) -> bytes:
    """GET an HTML page with retries/backoff. Returns raw bytes."""
    last = None
    for attempt in range(1, ctx.retries + 1):
        try:
            ctx.throttle.wait()
            r = ctx.session.get(url, timeout=(cfg.CONNECT_TIMEOUT, cfg.READ_TIMEOUT), allow_redirects=True)
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            last = e
            status = getattr(e.response, "status_code", None)
            if status in NO_RETRY_STATUS:
                break
            if attempt < ctx.retries:
                time.sleep(_backoff(attempt, getattr(e, "response", None)))
    raise FetchError(f"could not fetch {url}: {last}")


def sniff_kind(path: Path):
    with open(path, "rb") as f:
        head = f.read(1024)
    # Archive signatures first: a ZIP that stores a PDF uncompressed contains
    # "%PDF-" within its first bytes and must not be mistaken for a PDF.
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if head.startswith(b"Rar!"):
        return "rar"
    if b"%PDF-" in head[:1024]:
        return "pdf"
    return None


def download_resource(ctx: Ctx, url: str):
    """Download one file to a temp path; validate it is a real PDF/ZIP/RAR.

    Safety properties:
      * bytes go to '<tmp>/<hash>.part'; that name is never read as a finished file
      * the .part file is deleted on ANY failure, including Ctrl+C
      * Content-Length is compared with the bytes received
      * a hard per-file deadline stops a connection that only trickles data
    Returns (tmp_path, kind, size, sha256). Raises FetchError/InvalidFile.
    """
    ctx.tmp_dir.mkdir(parents=True, exist_ok=True)
    part = ctx.tmp_dir / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".part")
    last = None
    for attempt in range(1, ctx.retries + 1):
        finished = False
        try:
            ctx.throttle.wait()
            deadline = time.monotonic() + FILE_DEADLINE_SECONDS
            with ctx.session.get(url, stream=True, allow_redirects=True,
                                 timeout=(cfg.CONNECT_TIMEOUT, cfg.READ_TIMEOUT)) as r:
                r.raise_for_status()
                ctype = r.headers.get("Content-Type", "")
                expected = r.headers.get("Content-Length")
                encoded = r.headers.get("Content-Encoding")
                h, size = hashlib.sha256(), 0
                with open(part, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1 << 16):
                        if time.monotonic() > deadline:
                            raise FetchError(f"download exceeded {FILE_DEADLINE_SECONDS}s; giving up on this attempt")
                        if chunk:
                            f.write(chunk)
                            h.update(chunk)
                            size += len(chunk)
                    f.flush()
                    os.fsync(f.fileno())
            if expected and not encoded and expected.isdigit() and int(expected) != size:
                raise FetchError(f"incomplete download ({size} of {expected} bytes)")
            kind = sniff_kind(part)
            if kind is None:
                with open(part, "rb") as f:
                    head = f.read(300)
                hint = "server returned an HTML page (file probably missing)" if b"<html" in head.lower() \
                    else f"unrecognised content starting {head[:20]!r}"
                raise InvalidFile(f"not a PDF/ZIP/RAR: {hint}; Content-Type={ctype or 'n/a'}")
            if kind == "pdf" and pdf_status(part) == "invalid":
                raise InvalidFile("downloaded PDF is too small or unreadable")
            finished = True
            return part, kind, size, h.hexdigest()
        except InvalidFile:
            raise
        except (requests.RequestException, FetchError, OSError) as e:
            last = e
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in NO_RETRY_STATUS:
                break
            if attempt < ctx.retries:
                time.sleep(_backoff(attempt, getattr(e, "response", None)))
        finally:
            # Runs for success (kept), errors (removed) AND KeyboardInterrupt (removed).
            if not finished:
                part.unlink(missing_ok=True)
    raise FetchError(str(last))


# --------------------------------------------------------------------------
# Scraping
# --------------------------------------------------------------------------
def _is_heading_text(text: str) -> bool:
    if len(text) > 250:
        return False
    if re.match(r"^\s*(Question\s+Papers?|Marking\s+Schemes?)\b.{0,60}?\bClass[\s\-:]*(XII|XI|X|12|11|10)\b", text, re.I):
        return True
    return bool(re.search(r"\bClass[\s\-:]*(XII|XI|X)\b", text, re.I)
                and re.search(r"\b20\d{2}\b", text)
                and re.search(r"Examination|Exam|Paper|Scheme", text, re.I))


def _clean_subject_pieces(pieces: list) -> list:
    out = []
    for p in pieces:
        low = p.strip().lower()
        if not low or low in HEADER_WORDS or low == "download":
            continue
        if SIZE_RE.match(p.strip()) or FILETYPE_RE.match(p.strip()):
            continue
        out.append(p.strip())
    return out


def extract_links(html, base_url: str, resource: str) -> list:
    """Walk the page in document order, tracking the latest section heading and
    the text that precedes each link (the subject cell). Works for table rows,
    list items and loose text; does not depend on exact tag nesting, which is
    useful because the CBSE markup has glitches such as 'FRENCH/td>'.
    """
    soup = BeautifulSoup(html, "html.parser")
    heading, buffer, skip, out = "", [], set(), []
    for node in soup.descendants:
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            if id(node) in skip or (node.parent is not None and node.parent.name in ("script", "style")):
                continue
            text = " ".join(str(node).split())
            if not text:
                continue
            if _is_heading_text(text):
                heading, buffer = text, []
                continue
            buffer.append(text)
        elif isinstance(node, Tag):
            if node.name in ("tr", "li", "ul"):
                buffer = []
            elif node.name == "a" and node.get("href"):
                href = node["href"].strip()
                skip.update(id(d) for d in node.descendants)
                link_text = " ".join(node.get_text(" ").split())
                pieces = _clean_subject_pieces(buffer)
                buffer = []
                if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue
                url = urldefrag(urljoin(base_url, href))[0]
                ext, path = url_ext(url), unquote(urlparse(url).path)
                if not (ext in DOC_EXT or ext in HTML_EXT or RESOURCE_PATH_RE.search(path)):
                    continue
                if ext in HTML_EXT and not RESOURCE_PATH_RE.search(path):
                    continue
                cands = []
                if pieces:
                    cands.append(" ".join(pieces))
                    if len(pieces) > 1:
                        cands.append(pieces[-1])
                if link_text and link_text.lower() not in GENERIC_LINK_TEXT:
                    cands.append(link_text)
                out.append(RawLink(resource, base_url, url, link_text, cands, heading))
    return out


# --------------------------------------------------------------------------
# Identification (heading + URL cross-check)
# --------------------------------------------------------------------------
def identify_year(heading: str, url: str):
    """Returns (year|None, conflict_note|None)."""
    h = re.search(r"\b(20\d{2})\b", heading or "")
    u = re.search(r"/(20\d{2})(?:-[A-Za-z]+)?/", unquote(urlparse(url).path))
    hy, uy = (int(h.group(1)) if h else None), (int(u.group(1)) if u else None)
    if hy and uy and hy != uy:
        return hy, f"heading says {hy} but URL path says {uy}"
    return hy or uy, None


def identify_class(heading: str, url: str):
    """Returns (10|11|12|None, conflict_note|None)."""
    m = re.search(r"\bClass[\s\-:]*(XII|XI|X|12|11|10)\b", heading or "", re.I)
    hc = None
    if m:
        hc = {"XII": 12, "XI": 11, "X": 10}.get(m.group(1).upper()) or int(m.group(1))
    segs = [s.upper() for s in unquote(urlparse(url).path).split("/")]
    uc = 12 if "XII" in segs else 10 if ("X" in segs or any(s.startswith("SECOND_BOARD_X") for s in segs)) else None
    if hc and uc and hc != uc:
        return hc, f"heading says Class {hc} but URL path says Class {uc}"
    return hc or uc, None


def url_exam_folder(url: str):
    """Exam folder suggested by the URL path: (folder, original_wording)."""
    p = unquote(urlparse(url).path).lower()
    if "second_board" in p or "second board" in p or "second-board" in p:
        return cfg.FOLDER_SECOND_BOARD, "Second Board"
    if re.search(r"comptt|compartment|supplementary|supplimentary", p):
        m = re.search(r"comptt|compartment|supplementary|supplimentary", p)
        return cfg.FOLDER_COMPARTMENT, m.group(0).upper() if m.group(0) == "comptt" else m.group(0).capitalize()
    return cfg.FOLDER_REGULAR, "Regular"


def identify_exam_type(heading: str, url: str):
    """Returns (folder|None, original|None, inferred, conflict_note|None, issue|None).

    * Heading words win when explicit (Compartment / Supplementary / Second Board / Regular).
    * COMPTT, COMPT, COMPARTMENT and SUPPLEMENTARY all normalise to 'Compartment';
      'Second Board' is kept as its own category.
    * A heading with a year + 'Examination' but NO exam word is only assumed
      Regular ('inferred'). The URL then outranks that assumption if it
      explicitly says COMPTT / Second Board - the report records this.
    * An explicit heading that disagrees with the URL is a conflict (not guessed).
    """
    orig, folder, ambiguous = exam_folder_from_text(heading)
    u_folder, u_orig = url_exam_folder(url)
    if ambiguous:
        return None, None, False, None, "section heading names several examination categories"
    if folder is None:
        h = (heading or "").lower()
        if h and re.search(r"\b20\d{2}\b", h) and "examination" in h:
            if u_folder != cfg.FOLDER_REGULAR:
                return u_folder, u_orig, True, None, None     # URL is the only explicit evidence
            return cfg.FOLDER_REGULAR, "Regular", True, None, None
        return None, None, False, None, "examination type not found in section heading"
    ok = {
        cfg.FOLDER_REGULAR: u_folder == cfg.FOLDER_REGULAR,
        cfg.FOLDER_SECOND_BOARD: u_folder in (cfg.FOLDER_SECOND_BOARD, cfg.FOLDER_COMPARTMENT),
        cfg.FOLDER_COMPARTMENT: u_folder == cfg.FOLDER_COMPARTMENT,
    }[folder]
    note = None if ok else f"heading says '{orig}' ({folder}) but URL path looks like '{u_orig}' ({u_folder})"
    return folder, orig, False, note, None


def identify_subject(candidates: list, cls):
    """Returns (label, Match). Tries each candidate text; first real match wins."""
    best_amb = None
    for cand in candidates:
        m = match_subject(cand, cls)
        if m.status == "match":
            return cand, m
        if m.status == "ambiguous" and best_amb is None:
            best_amb = (cand, m)
    if best_amb:
        return best_amb
    return (candidates[0] if candidates else ""), Match("none")


def build_entry(raw: RawLink, matcher_classes) -> Entry:
    e = Entry(raw=raw, label=raw.subject_candidates[0] if raw.subject_candidates else "", canon=canonical_url(raw.url))
    e.year, c1 = identify_year(raw.heading, raw.url)
    hm = re.search(r"\b(20\d{2})\b", raw.heading or "")
    um = re.search(r"/(20\d{2})(?:-[A-Za-z]+)?/", unquote(urlparse(raw.url).path))
    e.heading_year, e.url_year = (int(hm.group(1)) if hm else None), (int(um.group(1)) if um else None)
    e.cls, c2 = identify_class(raw.heading, raw.url)
    e.exam, e.exam_original, e.exam_inferred, c3, exam_issue = identify_exam_type(raw.heading, raw.url)
    e.url_exam = url_exam_folder(raw.url)[0]
    for kind, note in (("year", c1), ("class", c2), ("exam", c3)):
        if note:
            e.conflicts.append(note)
            e.conflict_kinds.add(kind)
    # resource cross-check
    p = unquote(urlparse(raw.url).path).lower()
    url_res = "PYQ" if "/question-paper/" in p else "MS" if "/marking-scheme/" in p else None
    if url_res is None:
        e.conflicts.append("link is not under /question-paper/ or /marking-scheme/")
        e.conflict_kinds.add("source")
    elif url_res != raw.resource:
        e.conflicts.append(f"link found on the {RES_NAME[raw.resource]} page but its path is under {RES_NAME[url_res]}")
        e.conflict_kinds.add("source")
    if not urlparse(raw.url).netloc.lower().split(":")[0].endswith(tuple(cfg.ALLOWED_HOST_SUFFIXES)):
        e.conflicts.append(f"link points to another host ({urlparse(raw.url).netloc})")
        e.conflict_kinds.add("source")
    if raw.heading and re.match(r"\s*question", raw.heading, re.I) and raw.resource != "PYQ":
        e.conflicts.append("section heading is about question papers but link is on the marking-scheme page")
        e.conflict_kinds.add("source")
    if raw.heading and re.match(r"\s*marking", raw.heading, re.I) and raw.resource != "MS":
        e.conflicts.append("section heading is about marking schemes but link is on the question-paper page")
        e.conflict_kinds.add("source")
    # subject
    if e.cls in matcher_classes:
        e.label, e.match = identify_subject(raw.subject_candidates, e.cls)
    elif e.cls is None:
        # class unknown: relevant if the label matches in ANY configured class
        for cand in raw.subject_candidates:
            hits = MATCHER.match_any_class(cand)
            if hits:
                e.label = cand
                e.match = Match("ambiguous", [d for _, m in hits for d in m.subjects],
                                "class could not be determined")
                break
    if e.year is None:
        e.issues.append("year not found in heading or URL")
    if e.cls is None:
        e.issues.append("class not found in heading or URL")
    if e.exam is None:
        e.issues.append(exam_issue or "examination type not found in section heading")
    if e.exam_inferred and e.exam_original not in ("Regular",):
        e.reasons_note = f"exam type taken from URL path ({e.exam_original}); heading names none"
    return e


RESOLVABLE_KINDS = {"year", "exam", "subject"}


def decide(entries: list, years: list, classes: list, resources: set, include_conflicts: bool,
           content_check: bool = True) -> None:
    """Fill entry.decision/reasons.

    decision = ignore  : not wanted
               target  : classification is consistent; download and file it
               verify  : heading / URL / file name disagree on year, exam type or subject;
                         the file is fetched to a temp folder and examined; it is only
                         filed if its OWN content settles the disagreement
               review  : cannot be filed automatically (listed in the review report)
    """
    for e in entries:
        e.decision, e.reasons = "ignore", []
        if e.resource not in resources:
            continue
        if e.cls is not None and e.cls not in classes:
            continue
        cand_years = {y for y in (e.year, e.heading_year, e.url_year) if y}
        if cand_years and not (cand_years & set(years)):
            continue
        if e.match.status == "none":
            continue
        if e.issues:
            e.decision, e.reasons = "review", ["could not classify: " + "; ".join(e.issues)]
            continue
        if e.match.status == "ambiguous":
            e.decision = "review"
            e.reasons = ["ambiguous subject: " + (e.match.note or "several candidates")]
            continue
        # a clean subject match from here on
        # label vs file-name contradictions (e.g. label 'URDU A' -> file 'Urdu_Course_B.zip')
        tokens = url_stem_tokens(e.raw.url)
        if not e.match.combined:
            for sd in e.match.subjects:
                if has_conflict(sd, tokens):
                    e.conflicts.append(
                        f"label says '{e.label}' but file name '{PurePosixPath(unquote(urlparse(e.raw.url).path)).name}' "
                        f"looks like a different subject")
                    e.conflict_kinds.add("subject")
        if e.conflicts and not include_conflicts:
            reason = "conflicting information: " + "; ".join(e.conflicts)
            if (content_check and e.conflict_kinds <= RESOLVABLE_KINDS and not e.match.combined
                    and len(e.match.subjects) == 1):
                e.decision, e.reasons = "verify", [reason]
            else:
                e.decision, e.reasons = "review", [reason]
            continue
        e.decision = "target"


def scrape(ctx: Ctx, page_url: str, resource: str, local_file=None) -> list:
    if local_file:
        html = Path(local_file).read_bytes()
    else:
        html = fetch_page(ctx, page_url)
    return extract_links(html, page_url, resource)


# --------------------------------------------------------------------------
# Filesystem
# --------------------------------------------------------------------------
def create_directories(root: Path, classes: list, years: list) -> None:
    """Regular + Compartment folders for every class/year/resource. 'Second Board'
    folders are created only when a file belongs there."""
    for c in classes:
        for y in years:
            for folder in cfg.RESOURCE_FOLDERS.values():
                for exam in cfg.ALWAYS_CREATE_EXAM_FOLDERS:
                    (root / f"Class {c}" / str(y) / folder / exam).mkdir(parents=True, exist_ok=True)


def existing_output(dest_dir: Path, base: str):
    f = dest_dir / f"{base}.pdf"
    if f.is_file() and is_valid_pdf(f):
        return f
    d = dest_dir / base
    if d.is_dir():
        pdfs = [p for p in d.iterdir() if p.suffix.lower() == ".pdf" and is_valid_pdf(p)]
        if pdfs:
            return d
    return None


def unique_path(p: Path) -> Path:
    n = 2
    while True:
        cand = p.with_name(f"{p.stem} ({n}){p.suffix}")
        if not cand.exists():
            return cand
        n += 1


def atomic_copy(src: Path, final: Path) -> None:
    """Copy src -> final so that 'final' only ever appears complete.

    Writes '<final>.partial' beside the target, flushes it to disk, checks that
    its SHA-256 equals the source's, then atomically renames it into place.
    An interrupted run leaves at most a '.partial' file (never mistaken for a PDF).
    """
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.with_name(final.name + ".partial")
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
            fo.flush()
            os.fsync(fo.fileno())
        if file_sha256(tmp) != file_sha256(src):
            raise OSError(f"copy of '{src.name}' did not verify")
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def store_file(src: Path, final: Path):
    """Place src at final without ever overwriting a different existing file.
    src (a temp file) is removed only after the verified copy is in place."""
    final.parent.mkdir(parents=True, exist_ok=True)
    note = ""
    if final.exists():
        if file_sha256(final) == file_sha256(src):
            src.unlink(missing_ok=True)
            return EXISTS, final, "identical file already present"
        final = unique_path(final)
        note = f"a different file already had that name; saved as '{final.name}'"
    atomic_copy(src, final)
    src.unlink(missing_ok=True)
    return DOWNLOADED, final, note


def place_files(srcs: list, dest_dir: Path, base: str):
    """srcs = [(original_name, tmp_path)]. One PDF -> '<base>.pdf'.
    Several PDFs (e.g. multiple question-paper sets) -> folder '<base>/' keeping original names."""
    if len(srcs) == 1:
        st, p, note = store_file(srcs[0][1], dest_dir / f"{base}.pdf")
        return st, p, note
    folder = dest_dir / base
    statuses, used, notes = [], set(), []
    for name, tmp in srcs:
        fname = sanitize_filename(PurePosixPath(name.replace("\\", "/")).name)
        stem, suf, n = PurePosixPath(fname).stem, PurePosixPath(fname).suffix, 2
        while fname.lower() in used:
            fname, n = f"{stem} ({n}){suf}", n + 1
        used.add(fname.lower())
        st, _, note = store_file(tmp, folder / fname)
        statuses.append(st)
        if note:
            notes.append(note)
    status = EXISTS if all(s == EXISTS for s in statuses) else DOWNLOADED
    return status, folder, f"{len(srcs)} PDFs kept under original names" + ("; " + "; ".join(notes) if notes else "")


# --------------------------------------------------------------------------
# Archive helpers
# --------------------------------------------------------------------------
def pdf_members(zf: zipfile.ZipFile) -> list:
    return [i for i in zf.infolist()
            if not i.is_dir() and i.filename.lower().endswith(".pdf")
            and "__macosx" not in i.filename.lower()]


def _phrase_in(phrase: str, text: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


def score_member(stem_norm: str, sd: cfg.SubjectDef) -> int:
    tokens = set(stem_norm.split())
    if has_conflict(sd, tokens):
        return 0
    best = 0
    for a in tuple(sd.aliases) + (sd.name,):
        an = normalize(a)
        if an and _phrase_in(an, stem_norm):
            best = max(best, 10 * len(an.split()))
    for code in sd.codes:
        if code in tokens:
            best = max(best, 5)
    return best


def assign_members(members: list, cls: int) -> dict:
    """member filename -> subject name, only where unambiguous."""
    out = {}
    for m in members:
        stem = normalize(PurePosixPath(m.filename.replace("\\", "/")).stem, strip_code=False)
        scored = sorted(((score_member(stem, sd), sd.name) for sd in cfg.SUBJECTS[cls]), reverse=True)
        if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            out[m.filename] = scored[0][1]
    return out


def extract_members(zf: zipfile.ZipFile, members: list, tmp_dir: Path) -> list:
    """Extract chosen PDFs to temp files (never trusting archive paths). Returns [(name, path)]."""
    total = sum(m.file_size for m in members)
    if total > cfg.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise FetchError(f"archive too large when unpacked ({total} bytes)")
    out = []
    for i, m in enumerate(members):
        dest = tmp_dir / f"member_{hashlib.sha1(m.filename.encode('utf-8', 'ignore')).hexdigest()[:10]}_{i}.pdf"
        with zf.open(m) as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
        if not is_valid_pdf(dest):
            dest.unlink(missing_ok=True)
            raise FetchError(f"archive member '{m.filename}' is not a valid PDF")
        out.append((m.filename, dest))
    return out


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------
def build_groups(entries: list):
    """Group wanted entries by canonical URL (download once, use for every target).

    Returns (groups: {canon: [Target]}, shared: {canon: bool}).
    shared = the same file is listed under several labels or covers several subjects,
    so its contents must be split by inner file names.
    """
    labels_by_url = {}
    for e in entries:
        labels_by_url.setdefault(e.canon, set()).add(normalize(e.label))
    groups, shared = {}, {}
    for e in entries:
        if e.decision == "verify":
            key = e.canon + "#verify"
            groups.setdefault(key, []).append(Target(e, e.match.subjects[0], verify=True))
            shared[key] = False
            continue
        if e.decision != "target":
            continue
        for sd in e.match.subjects:
            groups.setdefault(e.canon, []).append(Target(e, sd))
            shared[e.canon] = shared.get(e.canon, False) or len(labels_by_url[e.canon]) > 1 or e.match.combined
    return groups, shared


# --------------------------------------------------------------------------
# Processing
# --------------------------------------------------------------------------
def _validation_of(status: str, path) -> str:
    if status in (DOWNLOADED, EXISTS, REUSED) and path:
        p = Path(path)
        files = [p] if p.is_file() else sorted(p.glob("*.pdf")) if p.is_dir() else []
        if not files:
            return "n/a"
        states = {pdf_status(f) for f in files}
        return "valid" if states == {"valid"} else "invalid" if "invalid" in states else "unverified-ending"
    return "n/a"


def _row(t: Target, status: str, path="", error="", note="") -> Row:
    e = t.entry
    if t.resolution:
        note = " | ".join(x for x in (note, t.resolution) if x)
    return Row(e.cls, t.year, t.subject.name, cfg.RESOURCE_LABELS[e.resource], t.exam or "",
               e.raw.url, str(path), status, error, note, t.exam_original, _validation_of(status, path))


def quarantine_archive(ctx: Ctx, tmp: Path, t: Target, url: str):
    """Park an archive we cannot split automatically, unmodified, for manual review."""
    e = t.entry
    key = (e.canon, e.cls, e.year, e.exam)
    if key in ctx.quarantine_cache:
        return ctx.quarantine_cache[key]
    d = ctx.root / cfg.REVIEW_DIR_NAME / f"Class {e.cls}" / str(e.year) / cfg.RESOURCE_FOLDERS[e.resource]
    name = sanitize_filename(f"{exam_label(e.exam)} - {PurePosixPath(unquote(urlparse(url).path)).name}")
    final = d / name
    d.mkdir(parents=True, exist_ok=True)
    if not final.exists():
        atomic_copy(Path(tmp), final)
    ctx.quarantine_cache[key] = final
    return final


def resolve_landing_page(ctx: Ctx, url: str):
    """If a link points at an HTML page, look for exactly one PDF/ZIP on it."""
    html = fetch_page(ctx, url)
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for a in soup.find_all("a", href=True):
        u = urldefrag(urljoin(url, a["href"].strip()))[0]
        if url_ext(u) in (".pdf", ".zip"):
            found.append(u)
    found = list(dict.fromkeys(found))
    return found[0] if len(found) == 1 else None, len(found)


# --------------------------------------------------------------------------
# Content-based settlement of conflicting labels
# --------------------------------------------------------------------------
HEAD_CHARS = 800      # only the header area of a paper's first page is used as evidence


def _pdf_head_text(data: bytes, pages: int = 1) -> str:
    """Header text of a PDF's first page (needs the optional pypdf package)."""
    if PdfReader is None:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        if getattr(reader, "is_encrypted", False):
            return ""
        txt = " ".join((reader.pages[i].extract_text() or "") for i in range(min(pages, len(reader.pages))))
        return " ".join(txt.split())[:HEAD_CHARS]
    except Exception:
        return ""


def gather_evidence(path: Path, kind: str):
    """Evidence found INSIDE the downloaded file (never the link's own name):
    member file names of an archive + header text of up to 3 PDFs.
    Returns (member_names, head_text)."""
    names, heads = [], []
    try:
        if kind == "zip":
            with zipfile.ZipFile(path) as zf:
                members = pdf_members(zf)
                names = [m.filename for m in members]
                for m in members[:3]:
                    if m.file_size <= 40 * 1024 ** 2:
                        heads.append(_pdf_head_text(zf.read(m)))
        elif kind == "pdf":
            if Path(path).stat().st_size <= 40 * 1024 ** 2:
                heads.append(_pdf_head_text(Path(path).read_bytes()))
    except (zipfile.BadZipFile, OSError, RuntimeError):
        pass
    return names, " ".join(h for h in heads if h)


def evidence_score(sd: cfg.SubjectDef, blob: str) -> int:
    """Phrase / subject-code evidence for one subject inside normalised text."""
    tokens, best = set(blob.split()), 0
    for a in tuple(sd.aliases) + (sd.name,):
        an = normalize(a)
        if an and _phrase_in(an, blob):
            best = max(best, 10 * len(an.split()))
    for code in sd.codes:
        if code in tokens:
            best = max(best, 5)
    return best


def sibling_subjects(sd: cfg.SubjectDef, cls: int, url_tokens: set) -> list:
    """The label's subject plus same-family subjects (Urdu A/B, Maths Standard/Basic...)
    that the file name does not rule out."""
    first = sd.name.split()[0].lower()
    out = [sd]
    for o in cfg.SUBJECTS[cls]:
        if o is not sd and o.name.split()[0].lower() == first and not has_conflict(o, url_tokens):
            out.append(o)
    return out


def resolve_conflicts(t: Target, member_names: list, head_text: str):
    """Try to settle every recorded conflict from the file's own content.

    Returns (True, note) only if EVERY conflict is settled by evidence that clearly
    favours exactly one option. Otherwise (False, reason): nothing is guessed.
    """
    e = t.entry
    blob = normalize(" ".join(member_names) + " " + head_text, strip_code=False)
    if not blob:
        return False, "file has no readable names or text to check against (install 'pypdf' to read PDF headers)"
    notes = []
    if "subject" in e.conflict_kinds:
        cands = sibling_subjects(t.subject, e.cls, url_stem_tokens(e.raw.url))
        scored = sorted(((evidence_score(sd, blob), -i, sd) for i, sd in enumerate(cands)), reverse=True)
        top = scored[0][0]
        if top <= 0 or (len(scored) > 1 and scored[1][0] == top):
            return False, "subject: file content does not single out one subject"
        winner = scored[0][2]
        if winner is not t.subject:
            notes.append(f"subject: label said '{t.subject.name}', file content says '{winner.name}'")
            t.subject = winner
        else:
            notes.append(f"subject: file content confirms '{winner.name}'")
    if "year" in e.conflict_kinds:
        cands = sorted({y for y in (e.heading_year, e.url_year) if y})
        hits = [y for y in cands if re.search(rf"(?<!\d){y}(?!\d)", blob)]
        if len(hits) != 1:
            return False, f"year: file content does not single out one of {cands}"
        t.year_override = hits[0]
        notes.append(f"year: heading said {e.heading_year}, URL said {e.url_year}; file content says {hits[0]}")
    if "exam" in e.conflict_kinds:
        orig, folder, amb = exam_folder_from_text(blob)
        if amb or folder not in {e.exam, e.url_exam}:
            return False, f"exam type: file content does not single out one of {sorted({e.exam, e.url_exam})}"
        t.exam_override, t.exam_original_override = folder, orig
        notes.append(f"exam type: heading said {e.exam}, URL said {e.url_exam}; file content says {orig}")
    t.resolution = "resolved from file content (" + "; ".join(notes) + ")"
    return True, t.resolution


def apply_saved_resolution(state: dict, t: Target) -> bool:
    """Re-apply the outcome of an earlier content check (kept in state.json) so that a
    file that was already settled and stored is not fetched again."""
    saved = (state or {}).get("resolved", {}).get(t.entry.canon)
    if not saved:
        return False
    names = {sd.name: sd for sd in cfg.SUBJECTS.get(t.entry.cls, [])}
    if saved.get("subject") not in names:
        return False
    t.subject = names[saved["subject"]]
    t.year_override, t.exam_override = saved.get("year"), saved.get("exam")
    t.exam_original_override, t.resolution = saved.get("orig", ""), saved.get("note", "")
    return True


def _remember_resolution(ctx: Ctx, t: Target) -> None:
    ctx.state.setdefault("resolved", {})[t.entry.canon] = {
        "subject": t.subject.name, "year": t.year, "exam": t.exam,
        "orig": t.exam_original, "note": t.resolution}


def process_verify(ctx: Ctx, canon: str, targets: list) -> list:
    """Fetch a file whose heading / URL / file name disagree and file it ONLY if
    its own content settles the disagreement; otherwise park it for review."""
    t, rows, url = targets[0], [], targets[0].entry.raw.url
    if apply_saved_resolution(ctx.state, t):
        pre = existing_output(t.dest_dir(ctx.root), t.base_name())
        if pre:
            return [_row(t, REUSED if str(pre) in ctx.reused else EXISTS, pre, note="found on disk; no download needed")]
    if url_ext(url) in HTML_EXT or url_ext(url) == ".rar":
        return [_row(t, REVIEW, error="; ".join(t.entry.reasons) + " | cannot be content-checked (web page / RAR link)")]
    tmp = None
    try:
        tmp, kind, size, sha = download_resource(ctx, url)
        ctx.state.setdefault("hashes", {}).setdefault(sha, [])
        if canon not in ctx.state["hashes"][sha]:
            ctx.state["hashes"][sha].append(canon)
        reasons = "; ".join(t.entry.reasons)
        if kind == "rar":
            q = quarantine_archive(ctx, tmp, t, url)
            return [_row(t, REVIEW, q, reasons + " | RAR archive saved unopened")]
        names, head = gather_evidence(tmp, kind)
        ok, why = resolve_conflicts(t, names, head)
        if not ok:
            q = quarantine_archive(ctx, tmp, t, url)
            return [_row(t, REVIEW, q, reasons + " | unresolved: " + why)]
        if t.year not in ctx.years:
            return [_row(t, SKIPPED, note=f"content shows year {t.year}, outside the requested years")]
        pre = existing_output(t.dest_dir(ctx.root), t.base_name())
        if pre:
            return [_row(t, EXISTS, pre, note="found on disk; no download needed")]
        if kind == "pdf":
            src = ctx.tmp_dir / f"copy_{hashlib.sha1(canon.encode()).hexdigest()[:10]}.pdf"
            atomic_copy(tmp, src)
            st, p, note = place_files([(PurePosixPath(urlparse(url).path).name, src)], t.dest_dir(ctx.root), t.base_name())
            _remember_resolution(ctx, t)
            return [_row(t, st, p, note=note)]
        with zipfile.ZipFile(tmp) as zf:
            bad = zf.testzip()
            if bad:
                return [_row(t, FAILED, error=f"corrupt archive member '{bad}'")]
            members = pdf_members(zf)
            if not members:
                q = quarantine_archive(ctx, tmp, t, url)
                return [_row(t, REVIEW, q, reasons + " | archive contains no PDF files")]
            srcs = extract_members(zf, members, ctx.tmp_dir)
        st, p, note = place_files(srcs, t.dest_dir(ctx.root), t.base_name())
        _remember_resolution(ctx, t)
        return [_row(t, st, p, note=note)]
    except zipfile.BadZipFile as e:
        return [_row(t, FAILED, error=f"corrupt ZIP: {e}")]
    except (FetchError, OSError) as e:      # InvalidFile is a FetchError
        return [_row(t, FAILED, error=str(e))]
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)
        for leftover in ctx.tmp_dir.glob("copy_*.pdf"):
            leftover.unlink(missing_ok=True)


def process_group(ctx: Ctx, canon: str, targets: list, shared: bool) -> list:
    if any(t.verify for t in targets):
        return process_verify(ctx, canon, targets)
    rows, url = [], targets[0].entry.raw.url
    pre = {id(t): existing_output(t.dest_dir(ctx.root), t.base_name()) for t in targets}
    pending = []
    for t in targets:
        if pre[id(t)]:
            was_reused = str(pre[id(t)]) in ctx.reused
            rows.append(_row(t, REUSED if was_reused else EXISTS, pre[id(t)],
                             note="carried over from the earlier run; no download needed" if was_reused
                             else "found on disk; no download needed"))
        else:
            pending.append(t)
    if not pending:
        return rows

    if url_ext(url) == ".rar":
        for t in pending:
            rows.append(_row(t, REVIEW, error="RAR archives are not supported; download and unpack manually"))
        return rows

    tmp = None
    try:
        if url_ext(url) in HTML_EXT:
            real, n = resolve_landing_page(ctx, url)
            if not real:
                for t in pending:
                    rows.append(_row(t, REVIEW, error=f"link is a web page with {n} document links; cannot choose automatically"))
                return rows
            url = real
        tmp, kind, size, sha = download_resource(ctx, url)
        earlier = [u for u in ctx.state.setdefault("hashes", {}).get(sha, []) if u != canon]
        ctx.state["hashes"].setdefault(sha, [])
        if canon not in ctx.state["hashes"][sha]:
            ctx.state["hashes"][sha].append(canon)
        dup_note = f"identical content to {earlier[0]}" if earlier else ""

        if kind == "rar":
            for t in pending:
                q = quarantine_archive(ctx, tmp, t, url)
                rows.append(_row(t, REVIEW, q, "RAR archive saved unopened; unpack manually", dup_note))
            return rows

        if kind == "pdf":
            for t in pending:
                src = ctx.tmp_dir / f"copy_{hashlib.sha1((canon + t.base_name()).encode()).hexdigest()[:10]}.pdf"
                atomic_copy(tmp, src)
                st, p, note = place_files([(PurePosixPath(urlparse(url).path).name, src)], t.dest_dir(ctx.root), t.base_name())
                rows.append(_row(t, st, p, note=" | ".join(x for x in (note, dup_note, "shared file" if shared else "") if x)))
            return rows

        # ---- ZIP ----
        try:
            zf = zipfile.ZipFile(tmp)
        except zipfile.BadZipFile as e:
            for t in pending:
                rows.append(_row(t, FAILED, error=f"corrupt ZIP: {e}"))
            return rows
        with zf:
            bad = zf.testzip()
            if bad:
                for t in pending:
                    rows.append(_row(t, FAILED, error=f"corrupt archive member '{bad}'"))
                return rows
            members = pdf_members(zf)
            others = [i.filename for i in zf.infolist() if not i.is_dir() and i not in members]
            if not members:
                for t in pending:
                    q = quarantine_archive(ctx, tmp, t, url)
                    rows.append(_row(t, REVIEW, q, "archive contains no PDF files "
                                     f"(members: {', '.join(others[:5]) or 'none'}); saved unopened"))
                return rows
            assignment = None
            for t in pending:
                note_bits = [dup_note, f"ignored {len(others)} non-PDF file(s) in archive" if others else ""]
                if shared:
                    assignment = assignment or {}
                    cls = t.entry.cls
                    if cls not in assignment:
                        assignment[cls] = assign_members(members, cls)
                    chosen = [m for m in members if assignment[cls].get(m.filename) == t.subject.name]
                    if not chosen:
                        q = quarantine_archive(ctx, tmp, t, url)
                        rows.append(_row(t, REVIEW, q,
                                         "shared archive could not be split by file name for this subject; "
                                         "archive saved unopened", " | ".join(x for x in note_bits if x)))
                        continue
                    note_bits.append(f"picked {len(chosen)} of {len(members)} PDFs from a shared archive by file name")
                else:
                    chosen = members
                try:
                    srcs = extract_members(zf, chosen, ctx.tmp_dir)
                except (FetchError, zipfile.BadZipFile, OSError, RuntimeError) as e:
                    rows.append(_row(t, FAILED, error=str(e)))
                    continue
                st, p, note = place_files(srcs, t.dest_dir(ctx.root), t.base_name())
                if len(srcs) == 1:
                    note_bits.append(f"extracted from archive member '{srcs[0][0]}'")
                rows.append(_row(t, st, p, note=" | ".join(x for x in note_bits + [note] if x)))
        return rows
    except InvalidFile as e:
        for t in pending:
            rows.append(_row(t, FAILED, error=str(e)))
    except (FetchError, OSError) as e:
        for t in pending:
            rows.append(_row(t, FAILED, error=str(e)))
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)
        for leftover in ctx.tmp_dir.glob("copy_*.pdf"):
            leftover.unlink(missing_ok=True)
    return rows


# --------------------------------------------------------------------------
# Recovery / migration of an earlier run's output
# --------------------------------------------------------------------------
OLD_NAME_RE = re.compile(
    r"^(?P<subj>.+?) - (?P<exam>Regular|Compartment|Supplementary|Second Board|Comptt|Compt)(?: \((?P<n>\d+)\))?$",
    re.I)
EXAM_FOLDERS_ALL = (cfg.FOLDER_REGULAR, cfg.FOLDER_COMPARTMENT, cfg.FOLDER_SECOND_BOARD)
INVALID_DIR = "_Invalid or incomplete"
DUP_DIR = "_Duplicates"
RES_BY_FOLDER = {v: k for k, v in cfg.RESOURCE_FOLDERS.items()}


@dataclass
class MigItem:
    src: Path
    action: str = "pending"  # pending | move | in_place | already_migrated | invalid | duplicate | review
    dst: object = None       # Path | None
    cls: object = None
    year: object = None
    subject: str = ""
    resource: str = ""       # PYQ | MS
    exam_original: str = ""
    exam_folder: str = ""
    validation: str = ""
    reason: str = ""
    url: str = ""            # from an earlier report, if one lists this file
    sha: str = ""


def _exam_from_old_name(word: str):
    orig, folder, _ = exam_folder_from_text(word)
    return (orig or word), folder


def load_old_report_urls(work_dir: Path) -> dict:
    """path -> URL from earlier report_*.csv files (best effort, reference only)."""
    out = {}
    for f in sorted(work_dir.glob("report_*.csv")):
        try:
            with open(f, newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    p, u = r.get("Local file path"), r.get("Original URL")
                    if p and u:
                        out[os.path.normcase(os.path.normpath(p))] = u
        except (OSError, csv.Error):
            continue
    return out


def _classify_old_file(path: Path, cls: int, year: int, res_key: str, res_dir: Path, folder_hint=None) -> MigItem:
    """Classify one file from the earlier layout 'Class N/<year>/<resource>/<Subject> - <Exam>.pdf'."""
    it = MigItem(src=path, cls=cls, year=year, resource=res_key)
    if path.suffix.lower() != ".pdf":
        it.action = "review"
        it.reason = f"not a PDF ({path.suffix or 'no extension'}); left untouched"
        return it
    it.validation = pdf_status(path)
    stem = path.stem if folder_hint is None else folder_hint
    m = OLD_NAME_RE.match(stem)
    if not m:
        it.action = "review"
        it.reason = "file name does not follow the '<Subject> - <Exam type>' pattern; left untouched"
        return it
    subj = {sd.name.lower(): sd.name for sd in cfg.SUBJECTS.get(cls, [])}.get(m.group("subj").strip().lower())
    if not subj:
        it.action = "review"
        it.reason = f"subject '{m.group('subj')}' is not in the configured Class {cls} list; left untouched"
        return it
    it.subject = subj
    it.exam_original, it.exam_folder = _exam_from_old_name(m.group("exam"))
    if m.group("n"):
        it.action = "review"
        it.reason = (f"numbered variant '({m.group('n')})': an earlier run found two DIFFERENT files with the "
                     "same name; check which one is right. Left untouched")
        return it
    base = sanitize_filename(f"{subj} - {it.exam_folder}")
    it.dst = res_dir / it.exam_folder / (f"{base}.pdf" if folder_hint is None else Path(base) / path.name)
    return it


def scan_existing(root: Path, old_urls=None) -> list:
    """Inspect everything under root and decide, for each file, what should happen. Touches nothing."""
    old_urls = old_urls or {}
    items = []
    if not root.is_dir():
        return items
    review_root = root / cfg.REVIEW_DIR_NAME
    for class_dir in sorted(p for p in root.iterdir() if p.is_dir() and re.fullmatch(r"Class \d+", p.name)):
        cls = int(class_dir.name.split()[1])
        for year_dir in sorted(p for p in class_dir.iterdir() if p.is_dir() and re.fullmatch(r"\d{4}", p.name)):
            year = int(year_dir.name)
            for res_dir in sorted(p for p in year_dir.iterdir() if p.is_dir() and p.name in RES_BY_FOLDER):
                res_key = RES_BY_FOLDER[res_dir.name]
                for child in sorted(res_dir.iterdir()):
                    if child.is_dir() and child.name in EXAM_FOLDERS_ALL:
                        # already in the new layout: just validate what is inside
                        for f in sorted(x for x in child.rglob("*") if x.is_file()):
                            it = MigItem(src=f, cls=cls, year=year, resource=res_key, exam_folder=child.name,
                                         action="in_place", dst=f, validation=pdf_status(f) if f.suffix.lower() == ".pdf" else "n/a")
                            mm = OLD_NAME_RE.match(f.stem)
                            it.subject = mm.group("subj") if mm else f.stem
                            if f.suffix.lower() != ".pdf":
                                it.action, it.reason = "review", "unexpected non-PDF file; left untouched"
                            items.append(it)
                    elif child.is_dir():
                        for f in sorted(x for x in child.rglob("*") if x.is_file()):
                            items.append(_classify_old_file(f, cls, year, res_key, res_dir, folder_hint=child.name))
                    elif child.is_file():
                        items.append(_classify_old_file(child, cls, year, res_key, res_dir))
            for stray in year_dir.iterdir():
                if not (stray.is_dir() and stray.name in cfg.RESOURCE_FOLDERS.values()):
                    for f in ([stray] if stray.is_file() else [x for x in stray.rglob("*") if x.is_file()]):
                        items.append(MigItem(src=f, cls=cls, year=year, action="review", reason="unexpected location; left untouched"))
    if review_root.is_dir():
        for f in sorted(x for x in review_root.rglob("*") if x.is_file()):
            if INVALID_DIR in f.parts or DUP_DIR in f.parts:
                continue
            items.append(MigItem(src=f, action="review", validation="n/a",
                                 reason="parked earlier for manual review (archive that could not be split / classified); left untouched"))
    # leftover temp files anywhere under the root
    by_src = {i.src: i for i in items}
    for f in sorted(x for x in root.rglob("*") if x.is_file() and x.suffix.lower() in (".part", ".partial")):
        if review_root in f.parents:
            continue
        it = by_src.get(f) or MigItem(src=f)
        if it.src not in by_src:
            items.append(it)
        it.action, it.validation = "invalid", "invalid"
        it.reason = "leftover temporary file from an interrupted download"

    # --- decisions that need file content ---------------------------------
    seen_dst = {}
    for it in items:
        it.url = old_urls.get(os.path.normcase(os.path.normpath(str(it.src))), "")
        if it.action == "invalid":
            continue
        if it.src.suffix.lower() == ".pdf" and it.validation in ("invalid", "suspect"):
            it.action = "invalid"
            it.reason = ("not a readable PDF" if it.validation == "invalid"
                         else "PDF has no end-of-file marker - possibly truncated") + "; kept in review folder and re-downloaded"
            continue
        if it.action == "review" or it.action == "in_place":
            if it.action == "in_place":
                it.sha = file_sha256(it.src)
            continue
        if it.dst is None:
            continue
        it.sha = file_sha256(it.src)
        key = os.path.normcase(str(it.dst))
        if Path(it.dst).exists():
            if file_sha256(Path(it.dst)) == it.sha:
                it.action, it.reason = "already_migrated", "identical file already at the new location"
            else:
                it.action, it.reason = "review", "a DIFFERENT file already exists at the new location; left untouched"
            continue
        if key in seen_dst:
            first = seen_dst[key]
            if first.sha == it.sha:
                it.action, it.reason = "duplicate", f"identical to '{first.src.name}' (same destination)"
            else:
                it.action, it.reason = "review", f"different content than '{first.src.name}' but same destination name; left untouched"
            continue
        seen_dst[key] = it
        it.action = "move"
    return items


def crosscheck_with_pages(items: list, entries: list) -> None:
    """If an earlier report recorded a file's source URL and the CURRENT CBSE page
    classifies that URL differently, hold the file back instead of trusting its name."""
    by_url = {}
    for e in entries:
        by_url.setdefault(e.canon, []).append(e)
    for it in items:
        if it.action != "move" or not it.url:
            continue
        es = [e for e in by_url.get(canonical_url(it.url), []) if e.decision in ("target", "verify") and not e.conflicts]
        if not es:
            continue
        agree = any((e.cls == it.cls and e.year == it.year and e.exam == it.exam_folder
                     and any(sd.name == it.subject for sd in e.match.subjects))
                    for e in es)
        if not agree:
            e = es[0]
            it.action = "review"
            it.reason = (f"earlier file is named Class {it.cls} {it.year} {it.exam_folder} '{it.subject}', but the CBSE page "
                         f"now lists its source URL as Class {e.cls} {e.year} {e.exam} '{e.label}'; left untouched")


def apply_migration(root: Path, items: list, say_fn=None) -> dict:
    """Execute the plan. For every file: copy -> verify SHA-256 -> only then remove the original."""
    done = {"moved": 0, "removed_verified_dupes": 0, "quarantined": 0, "errors": 0}
    review_root = root / cfg.REVIEW_DIR_NAME

    def safe_move(src: Path, dst: Path) -> None:
        sha = file_sha256(src)
        if dst.exists() and file_sha256(dst) == sha:
            pass                                  # an identical verified copy is already there
        else:
            atomic_copy(src, dst)
            if file_sha256(dst) != sha:
                dst.unlink(missing_ok=True)
                raise OSError("verification after copy failed")
        src.unlink()                              # only reached once dst is verified

    for it in items:
        try:
            if it.action in ("move", "already_migrated"):
                safe_move(it.src, Path(it.dst))
                done["moved" if it.action == "move" else "removed_verified_dupes"] += 1
            elif it.action in ("invalid", "duplicate"):
                sub = INVALID_DIR if it.action == "invalid" else DUP_DIR
                rel = it.src.relative_to(root)
                dst = review_root / sub / rel
                if dst.exists():
                    dst = unique_path(dst)
                safe_move(it.src, dst)
                it.dst = dst
                done["quarantined"] += 1
        except OSError as e:
            it.action, it.reason = "review", f"could not be moved safely ({e}); original left in place"
            done["errors"] += 1
    # remove old per-subject folders that are now empty (rmdir never deletes content)
    for d in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if d.name not in EXAM_FOLDERS_ALL and d.parent.name in cfg.RESOURCE_FOLDERS.values():
            try:
                d.rmdir()
            except OSError:
                pass
    return done


def print_migration_plan(items: list, root: Path) -> None:
    count = lambda a: sum(1 for i in items if i.action == a)
    say("Existing files found under: " + str(root))
    say(f"  - valid, will be reorganised into the new structure : {count('move')}")
    say(f"  - already in the new structure                      : {count('in_place') + count('already_migrated')}")
    say(f"  - invalid / incomplete (kept in '{cfg.REVIEW_DIR_NAME}/{INVALID_DIR}', then re-downloaded): {count('invalid')}")
    say(f"  - exact duplicates (kept in '{cfg.REVIEW_DIR_NAME}/{DUP_DIR}')    : {count('duplicate')}")
    say(f"  - need manual review (left untouched)               : {count('review')}")
    shown = [i for i in items if i.action in ("move", "invalid", "duplicate", "review")]
    for i in shown[:60]:
        tgt = f" -> {Path(i.dst).relative_to(root)}" if i.dst and i.action in ("move",) else ""
        say(f"    [{i.action:9}] {i.src.relative_to(root)}{tgt}" + (f"   ({i.reason})" if i.reason else ""))
    if len(shown) > 60:
        say(f"    ... and {len(shown) - 60} more (see the migration report)")
    say()


def write_migration_report(work_dir: Path, items: list, stamp: str) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    p = work_dir / f"migration_{stamp}.csv"
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Action", "Class", "Year", "Subject", "Document type", "Original examination terminology",
                    "Normalized examination folder", "Source URL (from earlier report)", "Old path", "New path",
                    "Validation status", "Reason"])
        for i in items:
            w.writerow([i.action, i.cls, i.year, i.subject, cfg.RESOURCE_LABELS.get(i.resource, ""), i.exam_original,
                        i.exam_folder, i.url, i.src, i.dst or "", i.validation, i.reason])
    return p


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------
def compute_missing(entries: list, years: list, classes: list, resources: set):
    """Combinations the CBSE pages do not list (informational - never an error)."""
    sections, found, held = set(), set(), set()
    for e in entries:
        if e.cls and e.year and e.exam:
            sections.add((e.cls, e.year, e.resource, e.exam))
            for sd in e.match.subjects:
                (found if e.decision in ("target", "ignore") else held).add((e.cls, e.year, e.resource, e.exam, sd.name))
    no_section, no_subject = [], []
    for c in classes:
        for y in years:
            for r in sorted(resources):
                folders = list(cfg.ALWAYS_CREATE_EXAM_FOLDERS) + [
                    f for f in cfg.ON_DEMAND_EXAM_FOLDERS if (c, y, r, f) in sections]
                for g in folders:
                    if (c, y, r, g) not in sections:
                        no_section.append(f"Class {c} | {y} | {RES_NAME[r]} | {g}: no section found on the CBSE page")
                        continue
                    for sd in cfg.SUBJECTS[c]:
                        k = (c, y, r, g, sd.name)
                        if k not in found and k not in held:
                            no_subject.append(f"Class {c} | {y} | {RES_NAME[r]} | {g} | {sd.name}")
    return no_section, no_subject


def generate_report(work_dir: Path, rows: list, entries: list, missing, stamp: str):
    """Writes: report CSV, manual-review CSV, review text, audit CSV."""
    work_dir.mkdir(parents=True, exist_ok=True)
    report = work_dir / f"report_{stamp}.csv"
    with open(report, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Class", "Year", "Subject", "Document type", "Original examination terminology",
                    "Normalized examination folder", "Source URL", "Local file path", "Download status",
                    "Validation status", "Error details", "Notes"])
        for r in sorted(rows, key=lambda r: (r.cls or 0, -(r.year or 0), r.resource, r.exam or "", r.subject)):
            w.writerow([r.cls, r.year, r.subject, r.resource, r.exam_original, r.exam, r.url, r.path,
                        r.status, r.validation, r.error, r.note])

    audit = work_dir / f"audit_all_links_{stamp}.csv"
    with open(audit, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Page", "Section heading", "Class", "Year", "Exam folder", "Original exam wording",
                    "Subject label as shown", "Matched subject(s)", "Decision", "Reasons", "URL"])
        for e in entries:
            w.writerow([RES_NAME[e.resource], e.raw.heading, e.cls, e.year, e.exam, e.exam_original, e.label,
                        "; ".join(d.name for d in e.match.subjects) if e.match.status == "match" else e.match.status,
                        e.decision, " | ".join(e.reasons + e.conflicts + ([e.reasons_note] if e.reasons_note else [])), e.raw.url])

    manual = work_dir / f"manual_review_{stamp}.csv"
    with open(manual, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Category", "Class", "Year", "Subject / label", "Document type", "Examination", "Reason", "Source URL", "Local path"])
        for r in rows:
            if r.status == REVIEW:
                w.writerow(["held for review", r.cls, r.year, r.subject, r.resource, r.exam, r.error or r.note, r.url, r.path])
            elif r.status == INVALID:
                w.writerow(["invalid or incomplete file", r.cls, r.year, r.subject, r.resource, r.exam, r.error or r.note, r.url, r.path])
            elif r.status == FAILED:
                w.writerow(["failed download", r.cls, r.year, r.subject, r.resource, r.exam, r.error, r.url, ""])

    no_section, no_subject = missing
    review = work_dir / f"review_{stamp}.txt"
    L = []

    def block(title, lines, empty="(none)"):
        L.append(f"== {title} ({len(lines)}) ==")
        L.extend(lines or [empty])
        L.append("")

    block("Years/classes with NO matching section on the CBSE pages (page may not list them)", no_section)
    block("Subjects for which CBSE lists no document (informational, not an error)", no_subject)
    unclassified = [f"{RES_NAME[e.resource]} | '{e.label}' | {'; '.join(e.reasons)} | {e.raw.url}"
                    for e in entries if e.decision == "review" and any(x.startswith("could not classify") for x in e.reasons)]
    block("Links that could not be classified", unclassified)
    conflicts = [f"{RES_NAME[e.resource]} | Class {e.cls} {e.year} {e.exam} | '{e.label}' | {'; '.join(e.reasons)} | {e.raw.url}"
                 for e in entries if e.decision == "review" and any(x.startswith("conflicting") for x in e.reasons)]
    block("Links with conflicting information that could not be settled (NOT filed)", conflicts)
    settled = [f"Class {r.cls} {r.year} {r.exam} | {r.subject} | {r.note}" for r in rows if "resolved from file content" in (r.note or "")]
    block("Conflicts settled automatically from the file's own content (please spot-check)", settled)
    amb = [f"{RES_NAME[e.resource]} | Class {e.cls} {e.year} {e.exam} | '{e.label}' | {'; '.join(e.reasons)} | {e.raw.url}"
           for e in entries if e.decision == "review" and any(x.startswith("ambiguous") for x in e.reasons)]
    block("Ambiguous subject matches (NOT downloaded)", amb)
    block("Failed downloads", [f"Class {r.cls} {r.year} {r.resource} {r.exam} | {r.subject} | {r.error} | {r.url}"
                               for r in rows if r.status == FAILED])
    block("Archives / files needing manual attention", [f"Class {r.cls} {r.year} {r.resource} {r.exam} | {r.subject} | {r.error or r.note} | {r.path or r.url}"
                                                        for r in rows if r.status == REVIEW])
    review.write_text("\n".join(L), encoding="utf-8")
    return report, review, audit, manual


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
def parse_years(s: str) -> list:
    out = []
    for part in s.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(b), int(a) - 1, -1)) if int(a) > int(b) else list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return sorted(set(out), reverse=True)


def print_selection(years, classes, resources):
    say("CBSE Downloader\n")
    say(f"Years: {min(years)}-{max(years)}  ({', '.join(map(str, years))})")
    say(f"Classes: {', '.join(map(str, classes))}")
    say("Examination folders: Regular | Compartment (COMPTT/COMPT/Supplementary) | Second Board (kept separate)")
    say("Resources: " + " + ".join(RES_NAME[r] for r in sorted(resources, reverse=True)))
    for c in classes:
        say(f"\nClass {c} subjects:")
        seen = []
        for sd in cfg.SUBJECTS[c]:
            if sd.school_entry not in seen:
                seen.append(sd.school_entry)
        for s in seen:
            cbse = [sd.name for sd in cfg.SUBJECTS[c] if sd.school_entry == s]
            extra = f"   -> {', '.join(cbse)}" if cbse != [s] else ""
            say(f"  - {s}{extra}")
    say()


def print_coverage(entries, years, classes):
    counts = {}
    for e in entries:
        counts[(e.resource, e.year, e.cls, e.exam)] = counts.get((e.resource, e.year, e.cls, e.exam), 0) + 1
    say("Sections found on the CBSE pages (links per section):")
    for (res, y, c, ex), n in sorted(counts.items(), key=lambda kv: (kv[0][0] != "PYQ", -(kv[0][1] or 0), kv[0][2] or 0, str(kv[0][3]))):
        flag = "" if (y in years and c in classes) else "   (outside requested range)"
        say(f"  {RES_NAME[res]:16} {y or '?'}  Class {c or '?'}  {ex or '?':14} {n:3d}{flag}")
    say()


def group_pending(ctx_root: Path, targets: list, planned: set, state: dict = None) -> bool:
    """True if at least one target of this download still needs fetching
    (not on disk, and not about to arrive via the migration)."""
    for t in targets:
        if t.verify:
            if state and apply_saved_resolution(state, t) and existing_output(t.dest_dir(ctx_root), t.base_name()):
                continue
            return True
        dest = t.dest_dir(ctx_root) / f"{t.base_name()}.pdf"
        if existing_output(t.dest_dir(ctx_root), t.base_name()):
            continue
        if os.path.normcase(str(dest)) in planned or os.path.normcase(str(t.dest_dir(ctx_root) / t.base_name())) in planned:
            continue
        return True
    return False


def print_preview(groups, entries, root: Path = None, planned: set = None, state: dict = None):
    planned = planned or set()
    targets = [t for ts in groups.values() for t in ts]
    say("Matching items found:")
    for c in sorted({t.entry.cls for t in targets}):
        n = sum(1 for t in targets if t.entry.cls == c)
        say(f"  - Class {c}: {n}")
    say(f"  - Total: {len(targets)}   (unique files to fetch if nothing existed: {len(groups)})")
    qp = sum(1 for t in targets if t.entry.resource == "PYQ")
    say(f"    of which question papers: {qp}, marking schemes: {len(targets) - qp}")
    if root is not None:
        pend = sum(1 for ts in groups.values() if group_pending(root, ts, planned, state))
        say(f"  - Already on disk or arriving via the reorganisation: {len(groups) - pend} file(s)")
        say(f"  - Still to download: {pend}")
    ver = [e for e in entries if e.decision == "verify"]
    rev = [e for e in entries if e.decision == "review"]
    if ver:
        say(f"  - Conflicting labels that will be checked against the file's own content: {len(ver)}")
    say(f"  - Held back for manual review (will NOT be filed): {len(rev)}\n")
    say("Preview:")
    for t in sorted(targets, key=lambda t: (t.entry.cls, -(t.entry.year or 0), t.entry.resource != "PYQ", t.entry.exam or "", t.subject.name)):
        e = t.entry
        mark = "  (content check)" if t.verify else ""
        say(f"  Class {e.cls} | {e.year} | {cfg.RESOURCE_LABELS[e.resource]:13} | {e.exam or '?':13} | {t.subject.name}{mark}")
    if rev:
        say("\nHeld back for review (details in the manual-review report after the run):")
        for e in rev[:40]:
            say(f"  ? {RES_NAME[e.resource]} | '{e.label}' | {e.reasons[0][:110]}")
        if len(rev) > 40:
            say(f"  ... and {len(rev) - 40} more")
    say()


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1), encoding="utf-8")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Download CBSE PYQs and marking schemes for the school's subjects.")
    ap.add_argument("--out", default=".", help="folder in which 'CBSE Resources' is created (default: current folder)")
    ap.add_argument("--years", default=",".join(map(str, cfg.YEARS)), help="e.g. 2022-2026 or 2024,2025")
    ap.add_argument("--classes", default=",".join(map(str, cfg.CLASSES)), help="e.g. 10,12")
    ap.add_argument("--types", default="pyq,ms", help="pyq, ms or pyq,ms")
    ap.add_argument("--yes", "-y", action="store_true", help="skip the confirmation questions")
    ap.add_argument("--dry-run", action="store_true",
                    help="preview only: scrape, inspect existing files, show what WOULD be moved/downloaded; changes nothing")
    ap.add_argument("--migrate-only", action="store_true",
                    help="only inspect/reorganise files from the earlier run; no scraping, no downloading")
    ap.add_argument("--skip-migrate", action="store_true", help="do not inspect/reorganise earlier files")
    ap.add_argument("--no-content-check", action="store_true",
                    help="do not open files whose labels conflict; hold them for manual review instead")
    ap.add_argument("--delay", type=float, default=cfg.REQUEST_DELAY_SECONDS, help="seconds between requests")
    ap.add_argument("--retries", type=int, default=cfg.MAX_RETRIES)
    ap.add_argument("--include-conflicts", action="store_true",
                    help="also file links whose heading/URL/file name disagree WITHOUT checking content (they stay flagged)")
    ap.add_argument("--qp-html", help="parse a saved copy of the question-paper page instead of fetching it")
    ap.add_argument("--ms-html", help="parse a saved copy of the marking-scheme page instead of fetching it")
    ap.add_argument("--insecure", action="store_true", help="skip TLS certificate verification (only if you get SSL errors)")
    return ap.parse_args(argv)


def _ask(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def _migration_rows(items: list) -> list:
    """Rows for files from the earlier run that need attention (shown in the main report)."""
    rows = []
    for i in items:
        if i.action == "invalid":
            rows.append(Row(i.cls, i.year, i.subject, cfg.RESOURCE_LABELS.get(i.resource, ""), i.exam_folder, i.url,
                            str(i.dst or i.src), INVALID, i.reason, "", i.exam_original, i.validation or "invalid"))
        elif i.action == "review":
            rows.append(Row(i.cls, i.year, i.subject, cfg.RESOURCE_LABELS.get(i.resource, ""), i.exam_folder, i.url,
                            str(i.src), REVIEW, i.reason, "", i.exam_original, i.validation or "n/a"))
    return rows


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = parse_args(argv)
    years = parse_years(args.years)
    classes = sorted({int(c) for c in args.classes.split(",") if c.strip()})
    bad = [c for c in classes if c not in cfg.SUBJECTS]
    if bad:
        print(f"No subject list configured for class {bad}; edit config.py first.")
        return 2
    resources = set()
    for t in args.types.lower().split(","):
        t = t.strip()
        if t == "pyq":
            resources.add("PYQ")
        elif t in ("ms", "marking", "marking-scheme"):
            resources.add("MS")
    if not resources:
        print("--types must include pyq and/or ms")
        return 2

    out = Path(args.out).resolve()
    root = out / cfg.ROOT_DIR_NAME
    work = out / "cbse_reports"
    ctx = Ctx(session=make_session(args.insecure), throttle=Throttle(args.delay), retries=max(1, args.retries),
              root=root, work_dir=work, tmp_dir=work / "tmp", state={}, include_conflicts=args.include_conflicts,
              years=years)
    ctx.state = load_state(work / "state.json")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    rows, entries, items = [], [], []
    interrupted = False
    mig_done = {"moved": 0, "removed_verified_dupes": 0, "quarantined": 0, "errors": 0}

    try:
        print_selection(years, classes, resources)

        # ---- 1. scrape (skipped for --migrate-only) ------------------------------
        if not args.migrate_only:
            say("Scraping CBSE pages...")
            raws = []
            pages = [("PYQ", cfg.QUESTION_PAPER_URL, args.qp_html), ("MS", cfg.MARKING_SCHEME_URL, args.ms_html)]
            for res, url, local in pages:
                if res not in resources:
                    continue
                try:
                    got = scrape(ctx, url, res, local)
                except (FetchError, OSError) as e:
                    say(f"  ERROR: {e}")
                    say("  Tip: open the page in your browser, save it as HTML, and run with --qp-html / --ms-html.")
                    say("  (You can still reorganise earlier downloads offline with --migrate-only.)")
                    return 1
                say(f"  {RES_NAME[res]}: {len(got)} download links found")
                if not got:
                    say("  WARNING: no links parsed. The page layout may have changed or the page did not load fully.")
                raws += got
            entries = [build_entry(r, set(cfg.SUBJECTS)) for r in raws]
            decide(entries, years, classes, resources, args.include_conflicts, not args.no_content_check)
            say()
            print_coverage(entries, years, classes)

        # ---- 2. inspect earlier output ------------------------------------------
        planned = set()
        if not args.skip_migrate:
            say("Inspecting existing files (nothing is changed yet)...")
            items = scan_existing(root, load_old_report_urls(work))
            if entries:
                crosscheck_with_pages(items, entries)
            print_migration_plan(items, root)
            planned = {os.path.normcase(str(i.dst)) for i in items if i.action == "move" and i.dst}
            mig_csv = write_migration_report(work, items, stamp)
            say(f"Migration plan saved: {mig_csv}\n")
        if args.migrate_only and args.dry_run:
            say("Dry run only. Nothing was moved.")
            return 0

        # ---- 3. dry-run preview of downloads ---------------------------------------
        groups, shared = build_groups(entries)
        missing = compute_missing(entries, years, classes, resources) if entries else ([], [])
        if not args.migrate_only:
            print_preview(groups, entries, root, planned, ctx.state)
        if args.dry_run:
            rows = _migration_rows(items)
            report, review, audit, manual = generate_report(work, rows, entries, missing, stamp)
            say(f"Dry run only. Nothing was moved or downloaded.\nReview list: {review}\nManual-review CSV: {manual}\nAudit of every link seen: {audit}")
            return 0

        # ---- 4. apply the reorganisation ---------------------------------------------
        actionable = [i for i in items if i.action in ("move", "already_migrated", "invalid", "duplicate")]
        if actionable:
            say("TIP: copy the whole 'CBSE Resources' folder somewhere as a backup before the first reorganisation.")
            if _ask(f"Reorganise {len(actionable)} existing file(s) now? Originals are removed only after "
                    "each copy is verified.", args.yes):
                mig_done = apply_migration(root, items)
                say(f"Reorganised: moved {mig_done['moved']}, verified-duplicate removals {mig_done['removed_verified_dupes']}, "
                    f"parked for review {mig_done['quarantined']}, errors {mig_done['errors']}\n")
                write_migration_report(work, items, stamp)
            else:
                say("Reorganisation skipped. Existing files in the old layout will not be recognised, so they may be downloaded again.\n")
                planned = set()
        moved = [i for i in items if i.action in ("move", "already_migrated") and i.dst]
        ctx.reused = {str(i.dst) for i in moved} | {str(Path(i.dst).parent) for i in moved
                                                     if Path(i.dst).parent.name != i.exam_folder}
        rows += _migration_rows(items)
        if args.migrate_only:
            report, review, audit, manual = generate_report(work, rows, entries, missing, stamp)
            say(f"Done. Report: {report}")
            return 0

        # ---- 5. download -----------------------------------------------------------------
        if not groups:
            report, review, audit, manual = generate_report(work, rows, entries, missing, stamp)
            say(f"Nothing to download. See {review}")
            return 0
        create_directories(root, classes, years)
        state_path = work / "state.json"
        ctx.state = load_state(state_path)
        pending = [(k, ts) for k, ts in groups.items() if group_pending(root, ts, set(), ctx.state)]
        done_already = [(k, ts) for k, ts in groups.items() if not group_pending(root, ts, set(), ctx.state)]
        say(f"{len(done_already)} file(s) already present and valid; {len(pending)} still to download.")
        if pending and not _ask(f"Download {len(pending)} file(s) into '{root}'?", args.yes):
            say("Cancelled.")
            pending = []
        shutil.rmtree(ctx.tmp_dir, ignore_errors=True)      # stale .part files are never reused
        for k, ts in done_already:
            rows += process_group(ctx, k, ts, shared[k])
        if pending:
            say("\nDownloading... (Ctrl+C is safe: finished files are kept; run again to resume)")
        bar = tqdm(total=len(pending), unit="file") if (tqdm and pending) else None
        try:
            for i, (canon, targets) in enumerate(pending, 1):
                t0 = targets[0]
                label = f"{t0.subject.name} {t0.entry.year} C{t0.entry.cls}"
                if bar is not None:
                    bar.set_description(label[:34])
                else:
                    print(f"[{i}/{len(pending)}] {label}")
                try:
                    rows += process_group(ctx, canon, targets, shared[canon])
                except KeyboardInterrupt:
                    raise
                except Exception as e:  # never let one bad file stop the run
                    rows += [_row(t, FAILED, error=f"unexpected error: {e!r}") for t in targets]
                save_state(state_path, ctx.state)
                if bar is not None:
                    bar.update(1)
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if bar is not None:
                bar.close()
            shutil.rmtree(ctx.tmp_dir, ignore_errors=True)
    except KeyboardInterrupt:
        interrupted = True
        say("\nInterrupted. Files already stored are intact (copies are verified before they appear); run the script again to resume.")

    for e in entries:   # held-back entries also appear in the CSV as manual review
        if e.decision == "review":
            for sd in (e.match.subjects or [None]):
                rows.append(Row(e.cls, e.year, sd.name if sd else e.label, cfg.RESOURCE_LABELS[e.resource], e.exam or "",
                                e.raw.url, "", REVIEW, "; ".join(e.reasons), "", e.exam_original, "n/a"))
    missing = compute_missing(entries, years, classes, resources) if entries else ([], [])
    report, review, audit, manual = generate_report(work, rows, entries, missing, stamp)

    count = lambda s_: sum(1 for r in rows if r.status == s_)
    reused = mig_done["moved"] + mig_done["removed_verified_dupes"]
    say("\n" + ("Interrupted - partial summary:" if interrupted else "Completed:"))
    say(f"- Successfully downloaded: {count(DOWNLOADED)}")
    say(f"- Existing files reused (validated and reorganised from the earlier run): {reused}")
    say(f"- Skipped because they already exist in the new structure: {count(EXISTS)}")
    say(f"- Failed downloads: {count(FAILED)}")
    say(f"- Invalid or incomplete files (kept for review, re-downloaded where possible): {count(INVALID)}")
    say(f"- Requires manual review: {count(REVIEW)}")
    say(f"- Combinations CBSE does not list (informational): {len(missing[0]) + len(missing[1])}")
    if interrupted:
        say("- NOT YET PROCESSED: the run was stopped early; run again to continue.")
    say(f"\nFiles:         {root}")
    say(f"CSV report:    {report}")
    say(f"Manual review: {manual}")
    say(f"Review/missing:{review}")
    say(f"Audit:         {audit}")
    return 130 if interrupted else 0


if __name__ == "__main__":
    sys.exit(main())
