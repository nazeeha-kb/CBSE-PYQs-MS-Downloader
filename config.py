"""
User-editable configuration for the CBSE downloader.

Everything a person might want to change lives here:
  * which years / classes to fetch
  * the school's subject lists and the aliases CBSE uses for them
  * naming options

Matching is deliberately CONSERVATIVE: a CBSE label is accepted only if, after
normalisation (lower-case, "&" -> "and", punctuation/spacing collapsed, trailing
3-digit subject code removed), it EXACTLY equals one of the aliases below.
There is no fuzzy matching.

To add a subject later: add one `_s(...)` line to the right class list.
To add a year later: add it to YEARS.
"""
from __future__ import annotations

from dataclasses import dataclass


# --------------------------------------------------------------------------
# General settings
# --------------------------------------------------------------------------
ROOT_DIR_NAME = "CBSE Resources"

YEARS = [2026, 2025, 2024, 2023, 2022]
CLASSES = [10, 12]

QUESTION_PAPER_URL = "https://www.cbse.gov.in/cbsenew/question-paper.html"
MARKING_SCHEME_URL = "https://www.cbse.gov.in/cbsenew/marking-scheme.html"

# Folder names inside <root>/Class N/<year>/
RESOURCE_FOLDERS = {"PYQ": "PYQs", "MS": "Marking scheme"}
RESOURCE_LABELS = {"PYQ": "PYQ", "MS": "Marking scheme"}   # used in the CSV

# Examination categories -> folder names.
# COMPTT / COMPT / COMPARTMENT / SUPPLEMENTARY are all filed under "Compartment".
# "Second Board" is a DIFFERENT category and always keeps its own folder.
# The wording CBSE actually used is preserved in the CSV ("Original examination
# terminology" column); only the folder / file name is normalised.
FOLDER_REGULAR = "Regular"
FOLDER_COMPARTMENT = "Compartment"
FOLDER_SECOND_BOARD = "Second Board"
# Folders created up-front for every class/year/resource, even if empty.
ALWAYS_CREATE_EXAM_FOLDERS = (FOLDER_REGULAR, FOLDER_COMPARTMENT)
# Created only when a file actually belongs there ("only if applicable").
ON_DEMAND_EXAM_FOLDERS = (FOLDER_SECOND_BOARD,)

# Review folder (inside the root) for anything that could not be filed with confidence.
REVIEW_DIR_NAME = "_Needs review"

# Politeness / robustness
REQUEST_DELAY_SECONDS = 1.0     # minimum gap between requests to CBSE
MAX_RETRIES = 4
CONNECT_TIMEOUT = 20
READ_TIMEOUT = 90
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
    "CBSE-PYQ-Downloader/1.0 (personal school use)"
)

# Links must point at one of these hosts, otherwise they are held for review.
ALLOWED_HOST_SUFFIXES = ("cbse.gov.in",)

# Safety cap when unpacking archives (bytes)
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024 ** 3


# --------------------------------------------------------------------------
# Subject definitions
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SubjectDef:
    name: str            # canonical name used in filenames
    school_entry: str    # the line in the school's list this belongs to
    aliases: tuple       # exact (post-normalisation) labels CBSE uses
    codes: tuple = ()    # CBSE subject codes; used ONLY to pick PDFs inside shared archives
    reject: frozenset = frozenset()  # tokens in a URL/file name that signal a DIFFERENT subject...
    accept: frozenset = frozenset()  # ...unless one of these tokens is also present


def _s(name, school_entry, aliases, codes=(), reject=(), accept=()):
    return SubjectDef(
        name=name,
        school_entry=school_entry,
        aliases=tuple(aliases),
        codes=tuple(codes),
        reject=frozenset(reject),
        accept=frozenset(accept),
    )


# NOTE on "Hindi" and "Urdu" in Class 10:
# CBSE publishes these as Course A and Course B. The school list just says
# "Hindi" / "Urdu", so BOTH courses are selected by default. Delete a line
# below if the school only teaches one course.
SUBJECTS = {
    10: [
        _s("Arabic", "Arabic", ["Arabic"], ["016"]),
        _s("Artificial Intelligence", "Artificial Intelligence (AI)",
           ["Artificial Intelligence", "Artificial Intelligence AI", "AI",
            "Artificial Intellligence", "Artificial Intelleigence", "Artifical Intelligence"],
           ["417"]),
        _s("English Language and Literature", "English Language and Literature",
           ["English Language and Literature", "English Language Literature",
            "English Langauge and Literature", "English Literature",
            "English L and L"],
           ["184"], reject=["communicative", "comm"]),
        _s("Hindi Course A", "Hindi",
           ["Hindi A", "Hindi Course A", "Hindi Coursse A"], ["002"],
           reject=["b"], accept=["a"]),
        _s("Hindi Course B", "Hindi",
           ["Hindi B", "Hindi Course B", "Hindi Coursse B"], ["085"],
           reject=["a"], accept=["b"]),
        _s("Malayalam", "Malayalam", ["Malayalam"], ["012"]),
        _s("Mathematics Standard", "Mathematics Standard",
           ["Mathematics Standard", "Maths Standard", "Math Standard", "Mathematics Std"],
           ["041"], reject=["basic"], accept=["standard", "std"]),
        _s("Mathematics Basic", "Mathematics Basic",
           ["Mathematics Basic", "Maths Basic", "Math Basic"],
           ["241"], reject=["standard", "std"], accept=["basic"]),
        _s("Science", "Science", ["Science"], ["086"], reject=["social"]),
        _s("Urdu Course A", "Urdu",
           ["Urdu A", "Urdu Course A"], ["003"], reject=["b"], accept=["a"]),
        _s("Urdu Course B", "Urdu",
           ["Urdu B", "Urdu Course B"], ["303"], reject=["a"], accept=["b"]),
    ],
    12: [
        _s("Accountancy", "Accountancy", ["Accountancy"], ["055"]),
        _s("Applied Mathematics", "Applied Mathematics",
           ["Applied Mathematics", "Applied Maths", "Applied Math",
            "Mathematics Applied", "Maths Applied"], ["241"]),
        _s("Arabic", "Arabic", ["Arabic"], ["116"]),
        _s("Biology", "Biology", ["Biology"], ["044"]),
        _s("Business Studies", "Business Studies",
           ["Business Studies", "Bussiness Studies", "Bussines Studies"], ["054"]),
        _s("Chemistry", "Chemistry", ["Chemistry"], ["043"]),
        _s("Computer Science", "Computer Science", ["Computer Science"], ["083"]),
        _s("Informatics Practices", "Informatics Practices",
           ["Informatics Practices", "Informatics Practice",
            "Information Practices", "Information Practice"], ["065"]),
        _s("Economics", "Economics", ["Economics"], ["030"]),
        _s("English Core", "English Core", ["English Core"], ["301"],
           reject=["elective"], accept=["core"]),
        _s("Hindi Elective", "Hindi Elective", ["Hindi Elective"], ["002"],
           reject=["core"], accept=["elective"]),
        _s("History", "History", ["History"], ["027"]),
        _s("Home Science", "Home Science", ["Home Science"], ["064"]),
        _s("Marketing", "Marketing", ["Marketing"], ["812"]),
        # Plain "Mathematics" must never be confused with Applied Mathematics.
        _s("Mathematics", "Mathematics", ["Mathematics", "Maths", "Math"], ["041"],
           reject=["applied"]),
        _s("Political Science", "Political Science",
           ["Political Science", "Poltical Science", "Politcal Science"], ["028"]),
    ],
}

# Some CBSE rows cover two subjects in ONE file, e.g. the 2026 Class X question
# paper row "MATHEMATICS BASIC AND MATHEMATICS STANDARD". Map such labels to the
# canonical subject names they cover.
COMBINED_LABELS = {
    10: {
        "Mathematics Basic and Mathematics Standard": ("Mathematics Basic", "Mathematics Standard"),
        "Mathematics Standard and Mathematics Basic": ("Mathematics Basic", "Mathematics Standard"),
    },
    12: {},
}

# --------------------------------------------------------------------------
# Examination-type vocabulary
# (regex searched in section headings / file names, original label, folder)
# A heading that names more than one category is NOT classified automatically.
# --------------------------------------------------------------------------
EXAM_PATTERNS = [
    (r"second[\s_\-]*board", "Second Board", FOLDER_SECOND_BOARD),
    (r"compartment(?:al)?", "Compartment", FOLDER_COMPARTMENT),
    (r"\bcompt{1,2}\b", "Compt", FOLDER_COMPARTMENT),
    (r"supplementary|supplimentary|\bsupply\b", "Supplementary", FOLDER_COMPARTMENT),
    (r"\bregular\b", "Regular", FOLDER_REGULAR),
]
