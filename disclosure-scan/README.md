# Pre-Publish Disclosure Scanner

Read-only pre-publish scanner that checks local files or a live URL against a private local `terms.yaml` ruleset before publishing public copy.

It never edits, publishes, or deploys anything.

## Setup

Create a private `terms.yaml` file (gitignored — never commit sensitive terms to a public repository) defining your `fail`, `review`, and `allowlist` patterns.

## Usage

```bash
python3 disclosure-scan/scan.py ./site/src
python3 disclosure-scan/scan.py --url https://example.com
python3 disclosure-scan/scan.py --public-only ./site/src ./listings
python3 disclosure-scan/scan.py --json ./site/src
```

## Severity Levels

- **FAIL** — terms that must be removed before publishing (exit code `1`).
- **REVIEW** — cautionary terms that require human verification before publishing.
- **INFO** — expected hits in designated non-public paths (skipped with `--public-only`).

Exit code `0` means no FAIL hits; `1` means at least one FAIL hit; `2` means a usage or fetch error.
