# bot-scripts

Small, reusable automation scripts for scheduled routines, deploy checks, and document verification. Each folder is one tool.

| Folder | What it does | Used by |
|---|---|---|
| `routine-checks/` | Deterministic checks for scheduled routines: morning-brief weather and markets fetch, site heartbeat, news sitemap check, documentation page hashing, manuals hash check | Scheduled routines |
| `trail-life/connect_roster.py` | Turns a Trail Life Connect roster CSV export into the troop roster/label sheet | Youth troop / volunteer ops / Trail Life |
| `deploy/preview_deploy_verify.py` | Deploys a static site to a Cloudflare Pages **preview** branch and verifies it; refuses production branches | Site work (your projects, your projects Church) |
| `disclosure-scan/` | Read-only pre-publish scanner for public copy against a local private terms.yaml | Publishing ops |
| `package-freeze-check/` | Checks PDF packages (labels, banned phrases) and freezes/verifies a hash manifest | your projects, your projects packages |
| `leads-reply-check/` | Builds the watch list and Gmail query for lead replies, and filters new replies from saved results | Leads Bot |
| `localai/` | `localai`: runs a job on a local LM Studio model and prints only the result; converts PDFs/Office files with markitdown | your projects / local model work |

## Setup

Python 3 standard library covers most scripts. Extra needs:

- `package-freeze-check` needs Poppler (`pdfinfo`, `pdftotext`, `pdftoppm`).
- `deploy/preview_deploy_verify.py` needs Node.js (`npx wrangler`) and a logged-in Cloudflare account.
- `localai` needs LM Studio running locally on port 1234, plus `markitdown` for document conversion. `mcp.json` is its optional MCP config for web search/fetch.

## Usage

Each script prints its usage with `--help` or in its module docstring. Examples:

    python3 routine-checks/brief_fetch.py
    python3 routine-checks/site_heartbeat.py
    python3 routine-checks/xai_news_check.py --dry-run
    python3 routine-checks/manual_hash_check.py [MANUALS_DIR]
    python3 trail-life/connect_roster.py EXPORT.csv -o roster.csv
    python3 disclosure-scan/scan.py --terms disclosure-scan/terms.yaml PATH
    python3 package-freeze-check/freeze_check.py PACKAGE_DIR --banned package-freeze-check/example-banned.txt
    localai/localai "summarize" file.pdf

`routine-checks/run_tests.sh` runs the routine-check smoke tests.

## Where they run

Each folder is standalone and can be run from this repository root.

## Environment variables

- `TEMPEST_TOKEN` (optional): Tempest weather station token for `brief_fetch.py`.
- `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` (optional): used by wrangler for preview deploys.
- `LOCALAI_MODEL`, `LOCALAI_MAXTOK` (optional): local model overrides.

## Data left out on purpose

`disclosure-scan/terms.yaml` (private names and contract figures) is not included; create it locally from your private copy. Lead watch-list config, roster exports and routine state files are excluded too.

## Security

Never commit credentials, tokens, keys, `.env` files, or personal data. Secrets are read from environment variables or the platform's secret store (names only are listed here). Run a secret scan (for example `gitleaks dir .`) before every push.

## License

Licensed under the [MIT License](LICENSE).
