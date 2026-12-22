# package_freeze_check

Reusable PDF package freeze-and-check tool. It scans every **top-level** PDF in a directory (not subfolders) with Poppler: `pdfinfo` for pages, bytes, and metadata; `pdftotext` for text; optional `pdftoppm` renders for visual QA. It can freeze a hash manifest after a clean check, or verify files against a previously written manifest.

Dependencies: Python 3 stdlib and Poppler (`pdfinfo`, `pdftotext`, `pdftoppm`; `poppler-utils` on Debian/Ubuntu). Already present on this box.

## Usage

```bash
# Check (default): review labels + optional banned phrases. Nonzero exit on any hit.
python3 package-freeze-check/freeze_check.py <package_dir> \
  --banned package-freeze-check/example-banned.txt

# Check with a custom label list and 100 dpi PNG renders in <package_dir>/renders/
python3 package-freeze-check/freeze_check.py <package_dir> \
  --banned package-freeze-check/example-banned.txt \
  --labels labels.txt \
  --render

# Freeze a manifest only if the check passes. Relative --manifest paths go in package_dir.
python3 package-freeze-check/freeze_check.py <package_dir> \
  --banned package-freeze-check/example-banned.txt \
  --freeze --manifest PACKAGE-MANIFEST.json

# Verify hashes, sizes, and page counts against a manifest. Nonzero on mismatch.
python3 package-freeze-check/freeze_check.py <package_dir> \
  --verify ./manifests/FINAL-MANIFEST.json
```

`--verify` is standalone (do not combine it with `--banned`, `--labels`, `--render`, or `--freeze`). `--freeze` requires `--manifest`. Check and `--render` can be combined; renders are written even if the check fails. `--freeze` is skipped when the check fails.

Check and verify only *read* the PDFs. Do not point `--render` or `--freeze` at a frozen package (for example `final-external/`) unless you intend to write into that folder.

## What check flags

- **Review labels**, in page text and in PDF metadata `Title` / `Subject` / `Keywords`. The built-in default list is: `DRAFT`, `REVIEW COPY`, `review only`, `PROPOSED`, `working version`, `TODO`, `TK`, `XXX`, `[ ` (left bracket followed by a space), `lorem`. Pass `--labels labels.txt` to replace the default list.
- **Banned phrases**, case-insensitive, from `--banned` (one phrase per line; `#` comments and blank lines ignored). Omit `--banned` to skip this check.

Text is extracted with `pdftotext -raw` (reading order), plus the Title, Subject, and Keywords metadata fields. Matching is conservative on purpose. Multi-word phrases allow a line break or extra spaces between words. Short tokens (`TK`, `XXX`) use word boundaries so they do not match inside longer words. Other phrases are whole-word when they start with a letter, so `draft` matches “draft letter” but not “drafted”. Hyphenated forms still hit: **`gaming` matches “non-gaming”**, and **`guaranteed` matches “not guaranteed”**. Body-copy uses of “proposed” or “draft” will also flag. That is expected; report hits honestly and do not rewrite a frozen file to silence the checker. Use a tighter `--labels` file if a later package should allow those words in running text.

## Manifest schema

`--freeze` writes:

```json
{
  "created": "2026-11-17T08:44:08-08:00",
  "files": [
    {"name": "example.pdf", "bytes": 123, "pages": 2, "sha256": "…"}
  ]
}
```

`created` is local time with a numeric zone offset (ISO 8601). `--verify` also accepts the older Nov 9 schema (`locked_date`, `status`, per-file `review_label_hits`) and compares only `name`, `bytes`, `pages`, and `sha256`. Extra non-PDF files in the package directory are ignored. Extra or missing *top-level PDFs* are mismatches.

## Exit codes

| Code | Meaning |
| ---- | ------- |
| 0 | Check passed (no hits) or verify matched |
| 1 | Check found hits, or verify found a changed / missing / extra PDF |
| 2 | Usage error, missing Poppler tool, or unreadable input |

## Files

- `freeze_check.py` — the tool
- `example-banned.txt` — generic starter list for other packages
