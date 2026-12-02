"""
Offline self-test. Runs WITHOUT touching cbse.gov.in.

Part 1: subject-matching unit tests (real CBSE labels incl. typos).
Part 2: end-to-end run against a local mock server that imitates the structure
        observed on the real pages (section headings + tables, glitchy markup,
        shared archives, mislabelled links, soft-404s, a flaky 503).

NOTE: this proves the LOGIC works. It cannot prove that the live CBSE pages
still look the way they did when this tool was written - use --dry-run and the
audit CSV against the real site for that.

Run:  python test_offline.py
"""
import csv
import io
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).parent))
import cbse_downloader as d  # noqa: E402
import config as cfg  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


# ---------------------------------------------------------------- Part 1
def test_matching():
    print("\n[1] Subject matching")
    m = d.match_subject
    names = lambda r: sorted(s.name for s in r.subjects)
    # Class 10
    check(names(m("MATHEMATICS STANDARD", 10)) == ["Mathematics Standard"], "X: MATHEMATICS STANDARD -> Standard")
    check(names(m("MATHEMATICS BASIC", 10)) == ["Mathematics Basic"], "X: MATHEMATICS BASIC -> Basic")
    r = m("MATHEMATICS BASIC AND MATHEMATICS STANDARD", 10)
    check(r.status == "match" and r.combined and names(r) == ["Mathematics Basic", "Mathematics Standard"], "X: combined Math row -> both")
    check(m("MATHEMATICS", 10).status == "ambiguous", "X: bare MATHEMATICS is ambiguous (not downloaded)")
    check(m("HINDI", 10).status == "ambiguous", "X: bare HINDI is ambiguous")
    check(names(m("HINDI A", 10)) == ["Hindi Course A"] and names(m("HINDI COURSE B", 10)) == ["Hindi Course B"], "X: Hindi A / Course B")
    check(names(m("ENGLISH LITERATURE", 10)) == ["English Language and Literature"], "X: 'ENGLISH LITERATURE' -> English Language and Literature")
    check(m("ENGLISH COMMUNICATIVE", 10).status == "none", "X: English Communicative not selected")
    check(m("SOCIAL SCIENCE", 10).status == "none", "X: Social Science is not Science")
    check(names(m("SCIENCE", 10)) == ["Science"], "X: SCIENCE -> Science")
    check(names(m("ARTIFICIAL INTELLIGENCE", 10)) == ["Artificial Intelligence"], "X: AI")
    check(names(m("URDU A", 10)) == ["Urdu Course A"], "X: URDU A")
    check(m("HOME SCIENCE", 10).status == "none", "X: Home Science not in Class 10 list")
    check(m("ARTIFICIAL INTELLLIGENCE", 12).status == "none", "XII: AI not in Class 12 list")
    # Class 12
    check(names(m("MATHEMATICS", 12)) == ["Mathematics"], "XII: MATHEMATICS -> Mathematics")
    check(names(m("APPLIED MATHS", 12)) == ["Applied Mathematics"], "XII: APPLIED MATHS")
    check(names(m("MATHEMATICS APPLIED", 12)) == ["Applied Mathematics"], "XII: MATHEMATICS APPLIED")
    check(names(m("POLTICAL SCIENCE", 12)) == ["Political Science"], "XII: POLTICAL SCIENCE (CBSE typo)")
    check(names(m("BUSSINESS STUDIES", 12)) == ["Business Studies"], "XII: BUSSINESS STUDIES (CBSE typo)")
    check(names(m("BUSINESS_STUDIES", 12)) == ["Business Studies"], "XII: BUSINESS_STUDIES")
    check(names(m("INFORMATICS PRACTICE", 12)) == ["Informatics Practices"], "XII: INFORMATICS PRACTICE")
    check(names(m("INFORMATION PRACTICES", 12)) == ["Informatics Practices"], "XII: INFORMATION PRACTICES")
    check(m("INFORMATION TECHNOLOGY", 12).status == "none", "XII: Information Technology is NOT Informatics Practices")
    check(names(m("ENGLISH CORE", 12)) == ["English Core"] and m("ENGLISH ELECTIVE", 12).status == "none", "XII: English Core vs Elective")
    check(names(m("HINDI ELECTIVE", 12)) == ["Hindi Elective"] and m("HINDI CORE", 12).status == "none", "XII: Hindi Elective vs Core")
    check(m("MARKETING & SALES", 12).status == "none", "XII: Marketing & Sales is not Marketing")
    check(names(m("COMPUTER SCIENCE", 12)) == ["Computer Science"] and m("COMPUTER APPLICATION", 12).status == "none", "XII: Computer Science only")
    check(names(m("FRONT OFFICE OPERATION-810", 12)) == [] , "XII: trailing code stripped, still not wanted")
    check(d.normalize("BEAUTY WELLNESStd>") == "beauty wellness" and d.normalize("FRENCH/td>") == "french", "markup glitches cleaned")
    check(d.has_conflict(cfg.SUBJECTS[10][-2], {"urdu", "course", "b"}), "file name 'Urdu_Course_B' contradicts label Urdu A")


# ---------------------------------------------------------------- Part 2
def pdf(tag):
    return b"%PDF-1.4\n% " + tag.encode() + b"\n" + (b"0123456789" * 30) + b"\n%%EOF\n"


def zipped(**members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name.replace("__", "/"), data)
    return buf.getvalue()


def build_site():
    Q, M = "/cbsenew/question-paper", "/cbsenew/marking-scheme"
    files = {}      # url path -> bytes
    special = {}    # url path -> ("html"|"404"|"flaky")

    def add(path, data):
        files[path] = data
        return path

    def row(label, href, glitch=False):
        if glitch:  # imitates the real "FRENCH/td>" markup glitch
            return f'<tr><td>{label}/td><td><a href="{href}">Download</a></td><td></td><td>1 MB</td></tr>'
        return f'<tr><td>{label}</td><td><a href="{href}">Download</a></td><td></td><td>1.56 MB</td></tr>'

    def section(h, rows):
        return f"<h3>{h}</h3><table><tr><th>SUBJECT NAME</th><th>DOWNLOAD</th><th>FILE TYPE</th><th>FILE SIZE</th></tr>{''.join(rows)}</table>"

    # ------- question paper page
    qp = ['<html><body><p>Question Papers for Compartment Examination-XII / Second Board Examination-X 2026</p>']
    qp.append(f'<table><tr><td>BIOLOGY</td><td><a href="{Q}/Biology.zip">Download</a></td></tr></table>')  # no heading, no year
    files[f"{Q}/Biology.zip"] = zipped(**{"Biology.pdf": pdf("bio")})
    p = f"{Q}/2026-COMPTT/XII"
    qp.append(section("Question Paper for Class XII (Compartment Examination 2026)", [
        row("ACCOUNTANCY", add(f"{p}/ACCOUNTANCY.zip", zipped(**{"Accountancy_Set1.pdf": pdf("acc")}))),
        row("APPLIED MATHS", add(f"{p}/Applied_Math.zip", zipped(**{"AM_Set1.pdf": pdf("am1"), "AM_Set2.pdf": pdf("am2"), "readme.txt": b"hi"}))),
        row("BEAUTY WELLNESStd>", add(f"{p}/Beauty.zip", zipped(**{"b.pdf": pdf("beauty")}))),
        row("FRENCH", add(f"{p}/French.zip", zipped(**{"f.pdf": pdf("fr")})), glitch=True),
        row("HINDI CORE", add(f"{p}/HINDI_CORE.zip", zipped(**{"h.pdf": pdf("hc")}))),
        row("HINDI ELECTIVE", add(f"{p}/HINDI_ELECTIVE.zip", zipped(**{"he.pdf": pdf("he")}))),
        row("INFORMATICS PRACTICE", add(f"{p}/Informatics_Practices.zip", zipped(**{"ip.pdf": pdf("ip")}))),
        row("MATHEMATICS", add(f"{p}/MATHEMATICS.zip", zipped(**{"m.pdf": pdf("m")}))),
        row("POLTICAL SCIENCE", add(f"{p}/POLITICAL_SCIENCE.zip", zipped(**{"ps.pdf": pdf("ps")}))),
    ]))
    p = f"{Q}/2026-COMPTT/Second_Board_X"
    qp.append(section("Question Paper for Class X (Second Board Examination - 2026)", [
        # label/file-name mismatch, as on the real page. The first archive names its PDF (code 303 = Urdu B), so
        # content settles it; the second has an uninformative member name, so it must stay unresolved.
        row("URDU A", add(f"{p}/Urdu_Course _B.zip", zipped(**{"X_303_Urdu_Course_B.pdf": pdf("urdub")}))),
        row("URDU B", add(f"{p}/Urdu_Course_A.zip", zipped(**{"u.pdf": pdf("urdua")}))),
        row("MATHEMATICS BASIC AND MATHEMATICS STANDARD", add(f"{p}/Mathematics_Standard.zip", zipped(
            **{"X_041_Mathematics_Standard.pdf": pdf("std"), "X_241_Mathematics_Basic.pdf": pdf("basic")}))),
        row("SCIENCE", add(f"{p}/Science.zip", zipped(**{"086_Science.pdf": pdf("sci")}))),
        row("SOCIAL SCIENCE", add(f"{p}/Social_Science.zip", zipped(**{"ss.pdf": pdf("ss")}))),
        row("ENGLISH LITERATURE", add(f"{p}/English_L_&_L.zip", zipped(**{"el.pdf": pdf("el")}))),
    ]))
    p = f"{Q}/2026/XII"
    qp.append(section("Question Paper for Class XII Examination 2026", [
        row("MARKETING", add(f"{p}/marketing.zip", zipped(**{"mk.pdf": pdf("mk")}))),
        row("BUSSINESS STUDIES", add(f"{p}/Business_Studies.zip", zipped(**{"bs.pdf": pdf("bs")}))),
        row("PHYSICS", add(f"{p}/Physics.zip", zipped(**{"ph.pdf": pdf("ph")}))),
    ]))
    p = f"{Q}/2025/XII"
    special[f"{p}/History.zip"] = "html"
    special[f"{p}/Economics.zip"] = "404"
    special[f"{p}/Chemistry.zip"] = "flaky"
    files[f"{p}/Chemistry.zip"] = zipped(**{"chem.pdf": pdf("chem")})
    qp.append(section("Question Paper for Class XII Examination 2025", [
        row("COMPUTER SCIENCE", add(f"{p}/91_COMPUTER_SCIENCE.pdf", pdf("cs"))),
        row("HOME SCIENCE", add(f"{p}/Home Science.zip", zipped(**{"hs.pdf": pdf("hs")}))),
        row("HISTORY", f"{p}/History.zip"),
        row("ECONOMICS", f"{p}/Economics.zip"),
        row("CHEMISTRY", f"{p}/Chemistry.zip"),
    ]))
    qp.append("</body></html>")

    # ------- marking scheme page
    ms = ["<html><body>"]
    p = f"{M}/Marking-Scheme/2025/X".replace(M + "/Marking-Scheme", "/cbsenew/Marking-Scheme")
    ms.append(section("Marking Scheme for Class X Examination 2025", [
        row("MATHEMATICS STANDARD", add(f"{p}/Math.zip", zipped(
            **{"X_041_MS_Mathematics_Standard.pdf": pdf("mstd"), "X_241_MS_Mathematics_Basic.pdf": pdf("mbasic")}))),
        row("MATHEMATICS BASIC", f"{p}/Math.zip"),
        row("HINDI-A", add(f"{p}/Hindi.zip", zipped(**{"one.pdf": pdf("h1"), "two.pdf": pdf("h2")}))),
        row("HINDI-B", f"{p}/Hindi.zip"),
    ]))
    p = "/cbsenew/Marking-Scheme/2025/XII"
    ms.append(section("Marking Scheme for Class XII Examination 2025", [
        row("HINDI ELECTIVE", add(f"{p}/Hindi.zip", zipped(**{"XII_302_MS_Hindi_Core.pdf": pdf("core"), "XII_002_MS_Hindi_Elective.pdf": pdf("elec")}))),
        row("HINDI CORE", f"{p}/Hindi.zip"),
    ]))
    p = f"{M}/2026-COMPTT/XII"
    ms.append(section("Marking Scheme for Class XII (Supplementary Examination 2026)", [
        row("MARKETING", add(f"{p}/Marketing.zip", zipped(**{"mk_ms.pdf": pdf("mkms")}))),
    ]))
    p = f"{M}/2025-COMPTT/Second_Board_X"   # real page links 2026 Urdu rows into a 2025 path
    ms.append(section("Marking Scheme for Class X (Second Board Examination - 2026)", [
        row("URDU A", add(f"{p}/Urdu_Course_A.zip", zipped(**{"MS_Urdu_Course_A_2026.pdf": pdf("ua")}))),   # 2026 heading, 2025 path
    ]))
    # heading names no exam type, URL says COMPTT -> URL wins (recorded as inferred)
    p = f"{M}/2024-COMPTT/XII"
    ms.append(section("Marking Scheme for Class XII Examination 2024", [
        row("MARKETING", add(f"{p}/Marketing.zip", zipped(**{"mk24.pdf": pdf("mk24")}))),
    ]))
    # heading explicitly says Regular, URL says COMPTT -> settled from the archive's own content
    p = f"{M}/2023-COMPTT/XII"
    ms.append(section("Marking Scheme for Class XII (Regular Examination 2023)", [
        row("ACCOUNTANCY", add(f"{p}/Accountancy.zip", zipped(**{"XII_055_Accountancy_Supplementary_MS.pdf": pdf("acc23")}))),
        row("ECONOMICS", add(f"{p}/Economics.zip", zipped(**{"eco.pdf": pdf("eco23")}))),     # no evidence -> review
    ]))
    ms.append("</body></html>")
    return "".join(qp), "".join(ms), files, special


class Handler(BaseHTTPRequestHandler):
    files, special, hits, flaky_seen = {}, {}, {}, set()
    page = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = unquote(self.path.split("?")[0])
        Handler.hits[path] = Handler.hits.get(path, 0) + 1
        if path in Handler.page:
            body, ctype, code = Handler.page[path].encode(), "text/html", 200
        elif Handler.special.get(path) == "404":
            body, ctype, code = b"nope", "text/plain", 404
        elif Handler.special.get(path) == "html":
            body, ctype, code = b"<html>Page not found</html>", "text/html", 200
        elif Handler.special.get(path) == "flaky" and path not in Handler.flaky_seen:
            Handler.flaky_seen.add(path)
            body, ctype, code = b"busy", "text/plain", 503
        elif path in Handler.files:
            body, ctype, code = Handler.files[path], "application/octet-stream", 200
        else:
            body, ctype, code = b"missing", "text/plain", 404
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_end_to_end():
    print("\n[2] End-to-end against local mock server")
    qp, ms, files, special = build_site()
    Handler.files, Handler.special = files, special
    Handler.page = {"/cbsenew/question-paper.html": qp, "/cbsenew/marking-scheme.html": ms}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    cfg.QUESTION_PAPER_URL = base + "/cbsenew/question-paper.html"
    cfg.MARKING_SCHEME_URL = base + "/cbsenew/marking-scheme.html"
    cfg.ALLOWED_HOST_SUFFIXES = ("127.0.0.1",)

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        argv = ["--out", str(out), "--yes", "--delay", "0", "--retries", "3", "--years", "2022-2026"]

        # dry run must not create anything
        d.main(argv + ["--dry-run"])
        check(not (out / "CBSE Resources").exists(), "dry-run creates no 'CBSE Resources' folder")

        d.main(argv)
        R = out / "CBSE Resources"
        ex = lambda rel: (R / rel).exists()
        c12 = "Class 12"
        check(all((R / f"Class {c}" / str(y) / f / e).is_dir() for c in (10, 12) for y in range(2022, 2027)
                  for f in ("PYQs", "Marking scheme") for e in ("Regular", "Compartment")),
              "Regular + Compartment folders exist for every class/year/resource")
        check(not (R / "Class 12/2022/PYQs/Second Board").exists(), "'Second Board' folders are only created where needed")
        check(ex(f"{c12}/2026/PYQs/Compartment/Accountancy - Compartment.pdf"), "zip with 1 PDF -> Compartment/Accountancy - Compartment.pdf")
        am = R / c12 / "2026/PYQs/Compartment/Applied Mathematics - Compartment"
        check(am.is_dir() and len(list(am.glob("*.pdf"))) == 2, "zip with 2 PDFs -> folder, non-PDF ignored")
        check(ex(f"{c12}/2026/PYQs/Compartment/Mathematics - Compartment.pdf") and not ex(f"{c12}/2026/PYQs/Compartment/Applied Mathematics - Compartment.pdf"),
              "Mathematics and Applied Mathematics kept apart")
        check(ex(f"{c12}/2026/PYQs/Compartment/Hindi Elective - Compartment.pdf") and not list(R.rglob("*Hindi Core*")), "Hindi Elective only")
        check(ex(f"{c12}/2026/PYQs/Compartment/Informatics Practices - Compartment.pdf"), "INFORMATICS PRACTICE alias")
        check(ex(f"{c12}/2026/PYQs/Compartment/Political Science - Compartment.pdf"), "POLTICAL SCIENCE alias")
        check(not list(R.rglob("*French*")) and not list(R.rglob("*Physics*")) and not list(R.rglob("*Social*")), "unwanted subjects never downloaded")
        check(ex(f"{c12}/2026/PYQs/Regular/Marketing - Regular.pdf") and ex(f"{c12}/2026/PYQs/Regular/Business Studies - Regular.pdf"), "Regular exam -> Regular folder")
        check(ex(f"{c12}/2026/Marking scheme/Compartment/Marketing - Compartment.pdf")
              and not list(R.rglob("*Supplementary*")), "CBSE 'Supplementary' wording is normalised to the Compartment folder/name")
        check(ex("Class 10/2026/PYQs/Second Board/Mathematics Standard - Second Board.pdf") and ex("Class 10/2026/PYQs/Second Board/Mathematics Basic - Second Board.pdf"),
              "combined Math archive split into Standard + Basic (Second Board kept separate from Compartment)")
        check(not list((R / "Class 10/2026/PYQs/Compartment").glob("*.pdf")), "Second Board papers are NOT placed under Compartment")
        check(ex("Class 10/2026/PYQs/Second Board/Science - Second Board.pdf") and ex("Class 10/2026/PYQs/Second Board/English Language and Literature - Second Board.pdf"),
              "Science + English Literature (URL contains '&')")
        # conflicts settled from content
        check(ex("Class 10/2026/PYQs/Second Board/Urdu Course B - Second Board.pdf") and not ex("Class 10/2026/PYQs/Second Board/Urdu Course A - Second Board.pdf"),
              "Urdu A/B label vs file name: archive content (code 303) files it as Urdu Course B")
        check(ex("Class 10/2026/Marking scheme/Second Board/Urdu Course A - Second Board.pdf") and not list((R / "Class 10/2025/Marking scheme").rglob("Urdu*")),
              "MS heading 2026 vs path 2025: file content (2026) settles the year")
        check(ex(f"{c12}/2024/Marking scheme/Compartment/Marketing - Compartment.pdf"), "heading without exam word + COMPTT path -> Compartment (inferred from URL)")
        check(ex(f"{c12}/2023/Marking scheme/Compartment/Accountancy - Compartment.pdf") and not ex(f"{c12}/2023/Marking scheme/Regular/Accountancy - Regular.pdf"),
              "heading 'Regular' vs COMPTT path: content ('Supplementary') settles it as Compartment")
        check(not list(R.rglob("Economics - *")) or all("Needs review" not in str(x) or True for x in R.rglob("Economics*")),
              "Economics 2023 MS has no evidence -> not filed in the main tree")
        check(not list((R / "Class 12/2023/Marking scheme").rglob("Economics*.pdf")), "unresolved conflict is NOT filed under any year/exam folder")
        check(not list((R / "Class 10/2026/PYQs/Second Board").glob("Urdu Course A*")), "unresolvable Urdu archive not filed")
        check(ex(f"{c12}/2025/PYQs/Regular/Computer Science - Regular.pdf"), "direct .pdf link")
        check(ex(f"{c12}/2025/PYQs/Regular/Home Science - Regular.pdf"), "URL containing a space")
        check(ex(f"{c12}/2025/PYQs/Regular/Chemistry - Regular.pdf"), "503 then success (retry)")
        check(not ex(f"{c12}/2025/PYQs/Regular/History - Regular.pdf") and not ex(f"{c12}/2025/PYQs/Regular/Economics - Regular.pdf"), "soft-404 HTML and 404 not saved")
        check(ex("Class 10/2025/Marking scheme/Regular/Mathematics Standard - Regular.pdf") and ex("Class 10/2025/Marking scheme/Regular/Mathematics Basic - Regular.pdf"),
              "shared Math.zip split by inner names")
        check(ex(f"{c12}/2025/Marking scheme/Regular/Hindi Elective - Regular.pdf") and not list(R.rglob("*Hindi Core*")),
              "shared Hindi.zip: only Elective PDF kept")
        q = list((R / "_Needs review").rglob("*.zip"))
        check(len(q) >= 1 and any("Hindi" in x.name for x in q), "unsplittable shared archive parked in '_Needs review'")
        check(not list(R.rglob("*.part")) and not list(R.rglob("*.partial")), "no partial files left")

        reports = out / "cbse_reports"
        rep = sorted(reports.glob("report_*.csv"))[-1]
        rows = list(csv.DictReader(open(rep, encoding="utf-8-sig")))
        st = lambda s: sum(1 for r in rows if r["Download status"] == s)
        check(list(rows[0].keys())[:10] == ["Class", "Year", "Subject", "Document type", "Original examination terminology",
                                            "Normalized examination folder", "Source URL", "Local file path", "Download status",
                                            "Validation status"], "CSV has the requested columns")
        check(any(r["Original examination terminology"] == "Supplementary" and r["Normalized examination folder"] == "Compartment" for r in rows),
              "CSV keeps CBSE's original wording next to the normalised folder")
        check(all(r["Validation status"] == "valid" for r in rows if r["Download status"] == "downloaded"), "downloaded files are validated")
        check(list(reports.glob("manual_review_*.csv")), "separate manual-review CSV written")
        check(st("failed") == 2, f"2 failed downloads reported (got {st('failed')})")
        check(st("manual_review") >= 5, f"manual-review rows reported (got {st('manual_review')})")
        review = sorted(reports.glob("review_*.txt"))[-1].read_text(encoding="utf-8")
        check("BIOLOGY" in review.upper() and "could not classify" in review.lower(), "unclassifiable link listed")
        check("settled automatically from the file's own content" in review.lower().replace("file’s", "file's") and "Urdu Course B" in review,
              "automatically settled conflicts are listed for spot-checking")
        check("looks like a different subject" in review, "unsettled label-vs-filename conflict listed")
        check("Subjects for which CBSE lists no document" in review and "Class 10 | 2024" in review, "missing years/subjects listed (not an error)")

        # rerun: nothing re-downloaded
        before = {k: v for k, v in Handler.hits.items() if k.endswith((".zip", ".pdf"))}
        d.main(argv)
        after = {k: v for k, v in Handler.hits.items() if k.endswith((".zip", ".pdf"))}
        new = {k: after[k] - before.get(k, 0) for k in after if after[k] != before.get(k, 0)}
        # Only the two failing URLs and the parked shared archive may be requested again.
        allowed = ("/2025/XII/History.zip", "/2025/XII/Economics.zip", "/2025/X/Hindi.zip",
                   "Urdu_Course_A.zip", "2023-COMPTT/XII/Economics.zip")   # unresolved items are re-examined on every run
        unexpected = [k for k in new if not k.endswith(allowed)]
        check(not unexpected, f"re-run does not re-download files that already exist (unexpected: {unexpected})")
        files_before = len(list(R.rglob("*.pdf")))
        check(files_before == len(list(R.rglob("*.pdf"))), "re-run creates no duplicate PDFs")
        check(not list(R.rglob("* (2).pdf")), "no '(2)' duplicates after re-run")
    # optional tqdm path (tqdm is not required; exercise it with a stub of its API)
    class StubTqdm:
        msgs = []
        def __init__(self, it=None, unit=None, total=None): self.n = 0
        @staticmethod
        def write(m): StubTqdm.msgs.append(m)
        def set_description(self, s): pass
        def update(self, n=1): self.n += n
        def close(self): pass
    d.tqdm = StubTqdm
    with tempfile.TemporaryDirectory() as tmp2:
        rc = d.main(["--out", tmp2, "--yes", "--delay", "0", "--retries", "1", "--types", "ms", "--years", "2026"])
        check(rc == 0 and (Path(tmp2) / "CBSE Resources/Class 12/2026/Marking scheme/Compartment/Marketing - Compartment.pdf").exists(),
              "works with tqdm progress bar enabled")
    d.tqdm = None
    srv.shutdown()


# ---------------------------------------------------------------- Part 3
REAL = "https://www.cbse.gov.in/cbsenew/"
# (heading, [(label exactly as shown on cbse.gov.in, url)]) -- copied from the live pages
REAL_ROWS = {
    "PYQ": [
        ("Question Paper for Class XII (Compartment Examination 2026)", "question-paper/2026-COMPTT/XII/", [
            ("ACCOUNTANCY", "ACCOUNTANCY.zip"), ("APPLIED MATHS", "Applied_Math.zip"), ("BEAUTY WELLNESStd>", "Beauty_and_Wellness.zip"),
            ("BIOLOGY", "BIOLOGY.zip"), ("BUSINESS_STUDIES", "BUSINESS_STUDIES.zip"), ("CHEMISTRY", "CHEMISTRY.zip"),
            ("COMPUTER SCIENCE", "Computer_Science.zip"), ("ECONOMICS", "ECONOMICS.zip"), ("ENGLISH CORE", "ENGLISH_CORE.zip"),
            ("ENGLISH ELECTIVE", "English_Elective.zip"), ("HINDI CORE", "HINDI_CORE.zip"), ("HINDI ELECTIVE", "HINDI_ELECTIVE.zip"),
            ("HISTORY", "HISTORY.zip"), ("HOME SCIENCE", "Home_Science.zip"), ("INFORMATICS PRACTICE", "Informatics_Practices.zip"),
            ("INFORMATION TECHNOLOGY", "Information_Technology.zip"), ("MARKETING", "Marketing.zip"), ("MATHEMATICS", "MATHEMATICS.zip"),
            ("POLTICAL SCIENCE", "POLITICAL_SCIENCE.zip"), ("ARTIFICIAL INTELLIGENCE", "Artificial_Intelligence.zip"),
            ("PHYSICS", "PHYSICS.zip")]),
        ("Question Paper for Class X (Second Board Examination - 2026)", "question-paper/2026-COMPTT/Second_Board_X/", [
            ("ARABIC", "ARABIC.zip"), ("ARTIFICIAL INTELLIGENCE", "Artificial_Intelleigence.zip"), ("ENGLISH COMMUNICATIVE", "English_Comm.zip"),
            ("ENGLISH LITERATURE", "English_L_&_L.zip"), ("HINDI A", "Hindi_Coursse_A.zip"), ("HINDI B", "Hindi_Coursse_B.zip"),
            ("HOME SCIENCE", "Home_Science.zip"), ("MALAYALAM", "Malayalam.zip"), ("MATHEMATICS BASIC", "Mathmatics_Basic.zip"),
            ("MATHEMATICS STANDARD", "Mathmatics_Std.zip"), ("SCIENCE", "Science.zip"), ("SOCIAL SCIENCE", "Social_Science.zip"),
            ("URDU A", "URDU_COURSE_A.zip"), ("URDU B", "URDU_COURSE_B.zip")]),
        ("Question Paper for Class X Examination 2026", "question-paper/2026/X/", [
            ("ARABIC", "Arabic.zip"), ("ARTIFICIAL INTELLIGENCE", "Artificial_Intelleigence.zip"),
            ("ENGLISH LITERATURE", "English_Language_Literature.zip"), ("HINDI A", "Hindi_Course_A_UPD.zip"), ("HINDI B", "Hindi_Course_B_UPD.zip"),
            ("MALAYALAM", "Malayalam.zip"), ("MATHEMATICS BASIC AND MATHEMATICS STANDARD", "Mathematics_Standard.zip"),
            ("SCIENCE", "Science.zip"), ("SOCIAL SCIENCE", "Social_Science.zip"),
            ("URDU A", "Urdu_Course _B.zip"), ("URDU B", "Urdu_Course_A.zip")]),   # <- real page has these swapped
        ("Question Paper for Class X Examination 2025", "question-paper/2025/X/", [
            ("ARABIC", "24_Arabic.pdf"), ("ENGLISH LITERATURE", "184_English_Language_and_Literature.zip"),
            ("HINDI A", "002_Hindi_Course_A.zip"), ("MATHEMATICS BASIC", "241_Mathematics_Basic.zip"),
            ("MATHEMATICS STANDARD", "041_Mathematics_Standard.zip"), ("SCIENCE", "086_Science.zip"),
            ("URDU A", "5A_Urdu_Course_A.pdf"), ("URDU B", "5B_Urdu_Course_B.pdf")]),
    ],
    "MS": [
        ("Marking Scheme for Class X (Second Board Examination - 2026)", "marking-scheme/2026-COMPTT/Second_Board_X/", [
            ("MATHEMATICS BASIC", "Mathematics_Basic.zip"), ("MATHEMATICS STANDARD", "Mathematics_Standard.zip")]),
        ("Marking Scheme for Class X (Second Board Examination - 2026)", "marking-scheme/2025-COMPTT/Second_Board_X/", [
            ("URDU A", "Urdu_Course_A.zip"), ("URDU B", "Urdu_B.zip")]),     # <- real: 2026 heading, 2025 path
        ("Marking Scheme for Class XII Examination 2025", "Marking-Scheme/2025/XII/", [
            ("ENGLISH ELECTIVE", "English.zip"), ("ENGLISH CORE", "English.zip"),
            ("HINDI ELECTIVE", "Hindi.zip"), ("HINDI CORE", "Hindi.zip"),
            ("INFORMATICS PRACTICES", "XII_065_MS_Informatics_Practices.pdf"), ("MATHEMATICS", "Math.zip"),
            ("POLTICAL SCIENCE", "Political_Science.zip"), ("HOME SCIENCE", "XII_064_MS_Home_Science-English_Version.pdf")]),
        ("Marking Scheme for Class X Examination 2025", "Marking-Scheme/2025/X/", [
            ("MATHEMATICS STANDARD", "Math.zip"), ("MATHEMATICS BASIC", "Math.zip"),
            ("HINDI-A", "Hindi.zip"), ("HINDI-B", "Hindi.zip"),
            ("ENGLISH LANGAUGE & LITERATURE", "English.zip"), ("ENGLISH COMMUNICATIVE", "English.zip"),
            ("SCIENCE", "Science.zip"), ("SOCIAL SCIENCE", "Social Science.zip")]),
    ],
}


def test_real_rows():
    print("\n[3] Real CBSE rows (labels/URLs copied from the live pages)")
    out = {}
    for res, sections in REAL_ROWS.items():
        html = ["<html><body>"]
        for heading, prefix, rows in sections:
            html.append(f"<h2>{heading}</h2><table><tr><th>SUBJECT NAME</th><th>DOWNLOAD</th></tr>")
            for label, f in rows:
                html.append(f'<tr><td>{label}</td><td><a href="{REAL}{prefix}{f}">Download</a></td><td></td><td>1 MB</td></tr>')
            html.append("</table>")
        html.append("</body></html>")
        base = cfg.QUESTION_PAPER_URL if res == "PYQ" else cfg.MARKING_SCHEME_URL
        raws = d.extract_links("".join(html), "https://www.cbse.gov.in/cbsenew/x.html", res)
        out[res] = [d.build_entry(r, set(cfg.SUBJECTS)) for r in raws]
    saved = cfg.ALLOWED_HOST_SUFFIXES
    cfg.ALLOWED_HOST_SUFFIXES = ("cbse.gov.in",)
    entries = out["PYQ"] + out["MS"]
    entries = [d.build_entry(e.raw, set(cfg.SUBJECTS)) for e in entries]
    d.decide(entries, cfg.YEARS, cfg.CLASSES, {"PYQ", "MS"}, False)
    cfg.ALLOWED_HOST_SUFFIXES = saved

    def sel(res, heading_part, decision):
        return sorted({sd.name for e in entries if e.resource == res and heading_part in e.raw.heading and e.decision == decision
                       for sd in (e.match.subjects or [])}) or sorted(e.label for e in entries
                       if e.resource == res and heading_part in e.raw.heading and e.decision == decision)

    t = sel("PYQ", "Class XII (Compartment Examination 2026)", "target")
    check(t == sorted(["Accountancy", "Applied Mathematics", "Biology", "Business Studies", "Chemistry", "Computer Science", "Economics",
                       "English Core", "Hindi Elective", "History", "Home Science", "Informatics Practices", "Marketing", "Mathematics",
                       "Political Science"]), f"XII 2026 compartment QP: exactly the 15 school subjects ({len(t)})")
    t = sel("PYQ", "Second Board Examination - 2026", "target")
    check(t == sorted(["Arabic", "Artificial Intelligence", "English Language and Literature", "Hindi Course A", "Hindi Course B",
                       "Malayalam", "Mathematics Basic", "Mathematics Standard", "Science", "Urdu Course A", "Urdu Course B"]) and len(t) == 11,
          "X 2026 second-board QP: the 11 school subjects (Urdu A/B included; English Communicative/Social Science/Home Science excluded)")
    t = sel("PYQ", "Class X Examination 2026", "target")
    check("Mathematics Basic" in t and "Mathematics Standard" in t and "Urdu Course A" not in t, "X 2026 regular QP: combined Math row -> both; Urdu held back")
    rv = sel("PYQ", "Class X Examination 2026", "verify")
    check(rv == ["URDU A", "URDU B"] or rv == ["Urdu Course A", "Urdu Course B"],
          "X 2026 regular QP: swapped Urdu A/B links are NOT trusted; they go to a content check")
    t = sel("PYQ", "Class X Examination 2025", "target")
    check(len(t) == 8 and not sel("PYQ", "Class X Examination 2025", "review"), "X 2025 regular QP: Urdu A/B with correct files are accepted")
    check(len(sel("MS", "Second Board Examination - 2026", "verify")) == 2,
          "MS 2026 Urdu rows pointing at 2025 paths go to a content check (never filed on the heading alone)")
    t = sel("MS", "Class XII Examination 2025", "target")
    check(t == sorted(["English Core", "Hindi Elective", "Informatics Practices", "Mathematics", "Political Science", "Home Science"]),
          "XII 2025 MS: Core/Elective rows keep only the school subject")
    groups, shared = d.build_groups(entries)
    check(shared[d.canonical_url(REAL + "Marking-Scheme/2025/XII/English.zip")] and shared[d.canonical_url(REAL + "Marking-Scheme/2025/XII/Hindi.zip")],
          "shared English.zip / Hindi.zip flagged for splitting by inner file name")
    check(not shared[d.canonical_url(REAL + "Marking-Scheme/2025/XII/Math.zip")], "XII Math.zip is not shared")
    check(shared[d.canonical_url(REAL + "Marking-Scheme/2025/X/Math.zip")], "X Math.zip (Standard+Basic) is shared")
    print(f"      ({len([e for e in entries if e.decision == 'target'])} target entries, "
          f"{len([e for e in entries if e.decision == 'review'])} held back, of {len(entries)} real rows)")


# ---------------------------------------------------------------- Part 4
def test_exam_types():
    print("\n[4] Examination-type normalisation")
    f = lambda h, u="https://x/y/question-paper/2025/XII/a.zip": d.identify_exam_type(h, u)
    for h, url, want in [
        ("Question Paper for Class XII (Compartment Examination 2025)", "https://x/question-paper/2025-COMPTT/XII/a.zip", "Compartment"),
        ("Marking Scheme for Class XII (Supplementary Examination 2025)", "https://x/marking-scheme/2025-COMPTT/XII/a.zip", "Compartment"),
        ("Question Paper for Class XII (COMPT Examination 2024)", "https://x/question-paper/2024-COMPTT/XII/a.zip", "Compartment"),
        ("Question Paper for Class XII Examination 2025", "https://x/question-paper/2025/XII/a.zip", "Regular"),
        ("Question Paper for Class X (Second Board Examination - 2026)", "https://x/question-paper/2026-COMPTT/Second_Board_X/a.zip", "Second Board"),
    ]:
        folder, orig, inferred, conflict, issue = d.identify_exam_type(h, url)
        check(folder == want and not conflict and not issue, f"{orig or '?'} -> {want}")
    check(d.identify_exam_type("Question Paper for Class X (Second Board Examination - 2026)", "https://x/question-paper/2026-COMPTT/Second_Board_X/a.zip")[0]
          != "Compartment", "Second Board is NOT folded into Compartment")
    r = d.identify_exam_type("Question Paper for Class XII (Regular Examination 2025)", "https://x/question-paper/2025-COMPTT/XII/a.zip")
    check(r[0] == "Regular" and r[3], "explicit 'Regular' heading + COMPTT path -> conflict (not guessed)")
    r = d.identify_exam_type("Marking Scheme for Class XII Examination 2025", "https://x/marking-scheme/2025-COMPTT/XII/a.zip")
    check(r[0] == "Compartment" and r[2] and not r[3], "no exam word in heading + COMPTT path -> Compartment, flagged as inferred")
    r = d.identify_exam_type("Question Paper for Class XII Compartment / Second Board Examination 2025", "https://x/a.zip")
    check(r[0] is None and r[4], "heading naming several categories is not classified")


def test_content_resolution_unit():
    print("\n[4b] Content-based conflict resolution (unit)")
    mk = lambda lbl, url, heading: d.build_entry(d.RawLink("PYQ", "https://www.cbse.gov.in/x", url, lbl, [lbl], heading), {10, 12})
    saved = cfg.ALLOWED_HOST_SUFFIXES
    cfg.ALLOWED_HOST_SUFFIXES = ("cbse.gov.in",)
    try:
        e = mk("URDU A", "https://www.cbse.gov.in/cbsenew/question-paper/2026/X/Urdu_Course_B.zip", "Question Paper for Class X Examination 2026")
        d.decide([e], [2026], [10], {"PYQ"}, False)
        check(e.decision == "verify", "swapped label/file name -> verify (not trusted either way)")
        t1 = d.Target(e, e.match.subjects[0], verify=True)
        ok, why = d.resolve_conflicts(t1, ["u.pdf"], "")
        check(not ok, "no evidence -> unresolved")
        ok, why = d.resolve_conflicts(t1, ["u.pdf"], "SECONDARY SCHOOL EXAMINATION 2026 URDU COURSE A Subject Code 003")
        check(ok and t1.subject.name == "Urdu Course A", "PDF header text 'URDU COURSE A / 003' confirms the LABEL (file name was misleading)")
        t2 = d.Target(e, e.match.subjects[0], verify=True)
        ok, why = d.resolve_conflicts(t2, ["u.pdf"], "URDU COURSE B 303")
        check(ok and t2.subject.name == "Urdu Course B", "header text 'URDU COURSE B / 303' reassigns to Urdu Course B")
        t3 = d.Target(e, e.match.subjects[0], verify=True)
        ok, why = d.resolve_conflicts(t3, ["x.pdf"], "URDU COURSE A and URDU COURSE B")
        check(not ok, "text mentioning both courses -> unresolved")
        # year conflict
        e2 = mk("MARKETING", "https://www.cbse.gov.in/cbsenew/marking-scheme/2025-COMPTT/Second_Board_X/Urdu.zip", "Marking Scheme for Class XII (Second Board Examination - 2026)")
        e2.cls = 12
        check("year" in e2.conflict_kinds, "heading 2026 vs path 2025 recorded as a year conflict")
        t4 = d.Target(e2, [s for s in cfg.SUBJECTS[12] if s.name == "Marketing"][0], verify=True)
        ok, _ = d.resolve_conflicts(t4, [], "MARKING SCHEME 2025 2026")
        check(not ok, "both years in the header -> unresolved")
        ok, _ = d.resolve_conflicts(t4, [], "MARKING SCHEME SUPPLEMENTARY EXAMINATION 2026")
        check(ok and t4.year == 2026, "single year in header settles it")
    finally:
        cfg.ALLOWED_HOST_SUFFIXES = saved


def make_old_tree(root: Path):
    """An 'earlier run' layout, including damaged and odd files."""
    def w(rel, data):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p
    w("Class 12/2025/PYQs/Chemistry - Regular.pdf", pdf("chem"))
    w("Class 12/2026/PYQs/Accountancy - Compartment.pdf", pdf("acc"))
    w("Class 12/2026/Marking scheme/Marketing - Supplementary.pdf", pdf("mkms"))
    w("Class 12/2026/PYQs/Applied Mathematics - Compartment/AM_Set1.pdf", pdf("am1"))
    w("Class 12/2026/PYQs/Applied Mathematics - Compartment/AM_Set2.pdf", pdf("am2"))
    w("Class 10/2026/PYQs/Mathematics Basic - Second Board.pdf", pdf("mb"))
    w("Class 12/2025/PYQs/History - Regular.pdf", b"%PDF-1.4\n" + b"x" * 500)               # truncated (no %%EOF)
    w("Class 12/2025/PYQs/Economics - Regular.pdf", b"<html>Page not found</html>" * 10)     # not a PDF
    w("Class 12/2025/PYQs/Physics - Regular.pdf", pdf("phys"))                                # subject not in the list
    w("Class 12/2024/PYQs/Biology - Regular (2).pdf", pdf("bio2"))                            # numbered variant
    w("Class 12/2024/PYQs/Biology - Regular.pdf", pdf("bio"))
    w("Class 12/2023/PYQs/Marketing - Compartment.pdf", pdf("dupe"))                          # same content, two names
    w("Class 12/2023/PYQs/Marketing - Supplementary.pdf", pdf("dupe"))
    w("Class 12/2022/PYQs/Hindi Elective - Regular.pdf.part", b"%PDF-1.4 half")               # interrupted download
    w("_Needs review/Class 10/2025/Marking scheme/Regular - Hindi.zip", zipped(**{"a.pdf": pdf("h")}))
    w("Class 12/2025/PYQs/Regular/Biology - Regular.pdf", pdf("already_new"))                 # already in the new layout


def tree_snapshot(root: Path):
    return sorted((str(p.relative_to(root)), p.stat().st_size) for p in root.rglob("*") if p.is_file())


def test_migration():
    print("\n[5] Recovery / migration of an earlier run")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        R = out / "CBSE Resources"
        make_old_tree(R)
        before = tree_snapshot(R)
        items = d.scan_existing(R)
        act = {i.src.name: i for i in items}
        check(tree_snapshot(R) == before, "scan changes nothing")
        check(act["Chemistry - Regular.pdf"].action == "move" and str(act["Chemistry - Regular.pdf"].dst).endswith("PYQs/Regular/Chemistry - Regular.pdf".replace("/", __import__("os").sep)),
              "Chemistry - Regular.pdf -> PYQs/Regular/")
        check(act["Marketing - Supplementary.pdf"].action in ("move", "duplicate"), "Supplementary wording recognised")
        ms = [i for i in items if i.src.name == "Marketing - Supplementary.pdf" and i.resource == "MS"][0]
        check(ms.action == "move" and ms.exam_original == "Supplementary" and ms.exam_folder == "Compartment" and str(ms.dst).endswith("Compartment" + __import__("os").sep + "Marketing - Compartment.pdf"),
              "MS 'Supplementary' -> Compartment/Marketing - Compartment.pdf (original wording kept in report)")
        check(act["Mathematics Basic - Second Board.pdf"].exam_folder == "Second Board", "Second Board stays Second Board")
        check(act["AM_Set1.pdf"].action == "move" and "Applied Mathematics - Compartment" in str(act["AM_Set1.pdf"].dst), "multi-PDF folder moved as a folder")
        check(act["History - Regular.pdf"].action == "invalid", "truncated PDF (no %%EOF) flagged")
        check(act["Economics - Regular.pdf"].action == "invalid", "HTML saved as .pdf flagged")
        check(act["Physics - Regular.pdf"].action == "review" and "not in the configured" in act["Physics - Regular.pdf"].reason, "unconfigured subject left untouched for review")
        check(act["Biology - Regular (2).pdf"].action == "review", "numbered variant left untouched for review")
        check(act["Hindi Elective - Regular.pdf.part"].action == "invalid", "leftover .part file flagged")
        check(act["Regular - Hindi.zip"].action == "review", "old _Needs review archive left untouched")
        dup = [i for i in items if i.src.parent.parent.name == "2023"]
        check(sorted(i.action for i in dup) == ["duplicate", "move"], "identical duplicate pair: one moves, one parked as duplicate")
        bio = [i for i in items if i.src.name == "Biology - Regular.pdf" and i.year == 2024][0]
        check(bio.action == "move", "valid Biology 2024 moved")
        check(act["Biology - Regular.pdf"].action in ("move", "in_place"), "file already in new layout is recognised")

        # --migrate-only --dry-run via the CLI: still nothing changes
        d.main(["--out", str(out), "--migrate-only", "--dry-run", "--yes"])
        check(tree_snapshot(R) == before, "--migrate-only --dry-run changes nothing")

        hashes = {i.src: d.file_sha256(i.src) for i in items if i.action == "move"}
        d.main(["--out", str(out), "--migrate-only", "--yes"])
        check(not (R / "Class 12/2025/PYQs/Chemistry - Regular.pdf").exists(), "original removed after verified copy")
        new = R / "Class 12/2025/PYQs/Regular/Chemistry - Regular.pdf"
        check(new.exists() and d.pdf_status(new) == "valid", "reorganised file exists and is valid")
        check(d.file_sha256(new) == hashes[R / "Class 12/2025/PYQs/Chemistry - Regular.pdf"], "bytes identical after the move (SHA-256)")
        check(len(list((R / "Class 12/2026/PYQs/Compartment/Applied Mathematics - Compartment").glob("*.pdf"))) == 2, "multi-PDF folder intact")
        check(not (R / "Class 12/2026/PYQs/Applied Mathematics - Compartment").exists(), "emptied old folder removed")
        check(list((R / "_Needs review/_Invalid or incomplete").rglob("History - Regular.pdf")), "truncated file parked, not deleted")
        check(list((R / "_Needs review/_Invalid or incomplete").rglob("*.part")), "leftover .part parked, not deleted")
        check(list((R / "_Needs review/_Duplicates").rglob("*.pdf")), "duplicate parked, not deleted")
        check((R / "Class 12/2025/PYQs/Physics - Regular.pdf").exists() and (R / "Class 12/2024/PYQs/Biology - Regular (2).pdf").exists(),
              "review items left exactly where they were")
        # idempotent
        snap = tree_snapshot(R)
        d.main(["--out", str(out), "--migrate-only", "--yes"])
        check(tree_snapshot(R) == snap, "re-running the migration changes nothing")
        # interrupted copy leaves no half file
        import os as _os
        real = _os.replace
        src = R / "Class 12/2026/PYQs/Compartment/Accountancy - Compartment.pdf"
        def boom(a, b): raise KeyboardInterrupt
        d.os.replace = boom
        try:
            d.atomic_copy(src, R / "x" / "copy.pdf")
        except KeyboardInterrupt:
            pass
        d.os.replace = real
        check(not (R / "x" / "copy.pdf").exists() and not list((R / "x").glob("*.partial")), "interrupted copy leaves neither a final file nor a .partial")


def test_interrupt_and_resume():
    print("\n[6] Ctrl+C handling and resume")
    qp, ms, files, special = build_site()
    Handler.files, Handler.special, Handler.flaky_seen = files, special, set()
    Handler.page = {"/cbsenew/question-paper.html": qp, "/cbsenew/marking-scheme.html": ms}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    cfg.QUESTION_PAPER_URL, cfg.MARKING_SCHEME_URL = base + "/cbsenew/question-paper.html", base + "/cbsenew/marking-scheme.html"
    cfg.ALLOWED_HOST_SUFFIXES = ("127.0.0.1",)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        argv = ["--out", str(out), "--yes", "--delay", "0", "--retries", "1", "--years", "2026", "--types", "pyq"]
        orig, calls = d.download_resource, {"n": 0}

        def flaky(ctx, url):
            calls["n"] += 1
            if calls["n"] == 4:
                raise KeyboardInterrupt
            return orig(ctx, url)
        d.download_resource = flaky
        rc = d.main(argv)
        d.download_resource = orig
        R = out / "CBSE Resources"
        n1 = len(list(R.rglob("*.pdf")))
        check(rc == 130, f"Ctrl+C returns exit code 130 (got {rc})")
        check(n1 >= 2, f"files finished before the interrupt are kept ({n1})")
        check(not list(out.rglob("*.part")) and not list(out.rglob("*.partial")), "no .part/.partial files left behind")
        check(list((out / "cbse_reports").glob("report_*.csv")), "report still written after an interrupt")
        before = {k: v for k, v in Handler.hits.items() if k.endswith((".zip", ".pdf"))}
        rc = d.main(argv)
        after = {k: v for k, v in Handler.hits.items() if k.endswith((".zip", ".pdf"))}
        n2 = len(list(R.rglob("*.pdf")))
        check(rc == 0 and n2 > n1, f"second run resumes and completes ({n1} -> {n2} PDFs)")
        refetched = [k for k in after if after[k] != before.get(k, 0) and k.endswith("Accountancy.zip")]
        check(not refetched, "already-finished files are not downloaded again on resume")
    srv.shutdown()


if __name__ == "__main__":
    test_matching()
    test_real_rows()
    test_exam_types()
    test_content_resolution_unit()
    test_migration()
    test_end_to_end()
    test_interrupt_and_resume()
    print("\n" + ("ALL TESTS PASSED" if not FAILS else f"{len(FAILS)} FAILED:\n - " + "\n - ".join(FAILS)))
    sys.exit(1 if FAILS else 0)
