# CBSE Previous-Year Papers and Marking-Scheme Downloader

This Python script checks the official CBSE question-paper and marking-scheme
pages, selects the subjects configured for Classes 10 and 12, and downloads
available papers. CBSE links may point to a PDF or a ZIP archive; PDFs in ZIP
archives are extracted and saved.

The script checks the page headings, links, and file names before filing a
download. Anything ambiguous is reported or held for review instead of being
silently treated as the wrong subject or exam.

## Run it on Windows

### 1. Install Python

Install Python 3.10 or later from [python.org](https://www.python.org/downloads/).
During setup, select **Add python.exe to PATH**.

### 2. Open PowerShell in this project folder

For example:

```powershell
cd "C:\repos\CBSE PYQs MS downloader"
```

### 3. Install the required packages

```powershell
py -m pip install -r requirements.txt
```

### 4. Preview, then download

First preview the run. This checks CBSE's pages and existing files, but does not
move or download files:

```powershell
py cbse_downloader.py --dry-run
```

Review the preview and reports. Then run the downloader:

```powershell
py cbse_downloader.py
```

The normal run asks for confirmation before reorganising existing files and
before downloading. Answer `y` when prompted. To skip the prompts:

```powershell
py cbse_downloader.py --yes
```

If you stop a download with Ctrl+C, completed files are kept. Run the same
command again to continue; valid files already present are not downloaded again.

## Where files go

By default, results are created in the current folder:

```text
CBSE Resources\
  Class 10\
    2026\
      PYQs\
        Regular\
        Compartment\
        Second Board\       (only when CBSE has papers for this exam)
      Marking scheme\
        Regular\
        Compartment\
        Second Board\       (only when applicable)
  Class 12\
    ...
  _Needs review\
```

Regular and Compartment folders are created for each selected class, year, and
resource, even if they are empty. Second Board is kept separate from
Compartment. A typical file name is `Chemistry - Compartment.pdf`.

Reports are written to `cbse_reports\` next to `CBSE Resources\`. They include
a download report, an audit of links found, a manual-review CSV, a review and
missing-papers summary, and a migration report when existing files are checked.

## What is selected

By default, the script checks years 2022–2026, Classes 10 and 12, and both
question papers (PYQs) and marking schemes. Subject names and aliases are in
`config.py`; edit that file to change the subject lists or default years.

You can also select a different range, class, or resource:

```powershell
py cbse_downloader.py --years 2024-2026 --classes 12
py cbse_downloader.py --years 2025,2026 --classes 10 --types pyq
py cbse_downloader.py --classes 10 --types ms
```

`--types` accepts `pyq`, `ms`, or both separated by a comma. Use `--out` to
choose the parent folder for `CBSE Resources` and `cbse_reports`:

```powershell
py cbse_downloader.py --out "D:\School papers" --dry-run
```

See all options with:

```powershell
py cbse_downloader.py --help
```

## Existing downloads and safe reorganisation

The script inspects files already under `CBSE Resources` and can reorganise
recognisable files from an earlier folder layout. Run `--dry-run` first and
check the generated `migration_*.csv`. Back up `CBSE Resources` before
confirming a reorganisation.

For a reorganisation without contacting CBSE:

```powershell
py cbse_downloader.py --migrate-only --dry-run
py cbse_downloader.py --migrate-only
```

Files are validated before reuse. When moving a file, the script verifies the
copy before removing the original. Invalid, incomplete, duplicate, or
unrecognised files are preserved under `_Needs review` or listed in the review
reports, depending on the case.

## How mismatches and conflicts are handled

The script uses the CBSE section heading to identify the class, year, and exam,
then cross-checks those against the URL path. It also compares the subject label
on the page with clues in the link/file name. Subject matching is conservative:
the label must match a configured name or alias in `config.py`; ambiguous
labels (for example, Class 10 `MATHEMATICS`) are not guessed.

- **Consistent information:** the file is downloaded and filed.
- **Heading and URL disagree:** the script downloads the file to a temporary
  location and checks its contents before choosing a year or exam folder.
- **Subject label and file name disagree:** it checks the archive's PDF member
  names and, if available, text from the first page of the PDFs. `pypdf` enables
  this PDF text check; archive member names can still provide evidence without
  it.
- **Evidence clearly identifies one answer:** the file is filed accordingly,
  and the decision is noted in the report as automatically resolved. Spot-check
  these cases after the run.
- **Evidence is missing or ambiguous:** the file is not filed as a regular
  download. It is saved unopened under `CBSE Resources\_Needs review` when
  possible and listed for manual review.

Shared ZIP archives are split by their internal PDF names when the subject
assignment is clear. If they cannot be split confidently, the archive is
preserved under `_Needs review`. RAR archives are not unpacked automatically
and need manual handling. When the heading has no exam designation, the script
assumes Regular unless the URL provides a clear exam type, and records the
inference.

`--no-content-check` disables content checks and holds conflicting links for
review. `--include-conflicts` instead allows conflicting information to be
filed based on the heading alone, without checking the file contents; use it
only if you have verified the CBSE labels yourself.

## Download reliability

Downloads are sequential and throttled (one second between requests by
default). The script uses connection/read timeouts, retries temporary failures
with backoff, and does not retry common permanent HTTP errors such as 404. Each
download has a 10-minute limit and is checked for expected size and valid PDF
or ZIP content. ZIP integrity is tested before extraction. Temporary `.part`
files are removed after failures or interruption; completed files are only
placed in their destination after validation. A failure on one file is
reported and does not stop the rest of the run.

## After the downloader finishes

For a normal run, the console prints a summary and the paths to the timestamped
reports. Check the summary and then:

1. **Check for an interruption.** If the summary says `Interrupted` or
   `NOT YET PROCESSED`, run the same command again to resume.
2. **Check failed downloads.** If `Failed downloads` is greater than zero, look
   at the error details in `report_*.csv` or `manual_review_*.csv`. Try the
   command again for temporary network or CBSE server errors. Persistent
   failures may require checking the link or downloading it manually.
3. **Review held files and unresolved mismatches.** Open `manual_review_*.csv`
   and `review_*.txt`. Check the reason and local path/source URL; inspect
   anything saved under `CBSE Resources\_Needs review`. Decide manually whether
   to file it, keep it for later, or leave it aside. Ambiguous or conflicting
   papers are intentionally not silently assigned to a subject/year/exam.
4. **Spot-check automatically settled conflicts.** In `review_*.txt`, see the
   section **“Conflicts settled automatically from the file's own content
   (please spot-check)”**. Verify those papers if the labels matter to you.
5. **Treat missing papers as informational.** The review text lists years or
   subjects for which CBSE had no matching section/document. This is not
   necessarily an error; check the audit if you expected a particular paper.
6. **Check any migration.** If the run reorganised older files, review
   `migration_*.csv` and confirm the files are in the intended folders. Keep
   your backup until you are satisfied with the results.

If there are no failed or manual-review items, and no automatically settled
conflicts that you want to spot-check, the run generally needs no further
action. The main download report records each file's status, validation, notes,
and local path. `audit_all_links_*.csv` records all links found and the script's
selection decision, which is useful if a CBSE page appears to be missing a
subject.

## Troubleshooting

- **A page cannot be fetched:** open the relevant CBSE page in a browser and
  save it as HTML, then pass it with `--qp-html` or `--ms-html`. For example:
  `py cbse_downloader.py --types pyq --qp-html "C:\Downloads\question-paper.html"`.
- **SSL certificate error:** only if needed, try `--insecure`.
- **No papers for a subject/year:** check the review and missing-papers summary;
  CBSE may not have published a matching link.
- **A link or file is uncertain:** check `manual_review_*.csv` and
  `review_*.txt`; inspect files in `CBSE Resources\_Needs review`.

## Offline test

Run the self-test from the project folder:

```powershell
py test_offline.py
```

It uses a local mock server and does not download files from CBSE. It tests the
downloader's matching, validation, reporting, and recovery logic, but cannot
confirm that the live CBSE pages have not changed. Use `--dry-run` to preview
what the current pages contain.
