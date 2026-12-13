# Jobdesk

Jobdesk is a local application workspace for working-student roles and internships. It collects public job postings, compares them with a verified profile, and prepares cover letters and document checklists for an applicant to review. A pixel-art dashboard shows the pipeline from discovery to review.

**[Browse the sample workflow](https://aliennor.github.io/jobdesk/)** to see the dashboard, review queue, and application packets with fictional data.

## Try the demo

On macOS or Linux, install Python 3.11+ and [uv](https://docs.astral.sh/uv/), then run these commands from the repository directory.

```sh
uv sync --locked
uv run --locked python -m jobdesk demo
```

Open [Jobdesk demo](http://127.0.0.1:8001). It starts with four fictional listings, a sample CV, and prepared drafts. It uses fixture sources and profile-based drafting, so the demo needs no API keys or model downloads.

1. Open **Activity** to see two source checks, four matches, and three prepared drafts. **Scan now** replays the sample sources.
2. Open **Shortlist** to compare roles and see how a stated German B2 requirement is flagged for the sample applicant.
3. Open **Tracker**, choose **Working Student, AI Workflow Automation**, and open **Application packet**. Preview the saved letter or export it with the sample CV. The checklist flags the missing transcript.

The demo creates its own temporary database and removes it when stopped with Ctrl+C. Use `demo --port 8002` if port 8001 is occupied.

## Start

Open the [inbox](http://127.0.0.1:8000) and add your verified profile facts in Preferences. You can run Jobdesk in the foreground on macOS or Linux or install it as a macOS background service.

### Run from a checkout

Run these commands from the project directory with Python 3.11 or newer and [uv](https://docs.astral.sh/uv/) installed.

```sh
uv sync --locked
uv run python -m jobdesk serve
```

Open [the workspace](http://127.0.0.1:8000). The service runs a scan when the workspace has no scan history, then checks every six hours by default. Change the interval, locations, role types, keywords, and boards in **Preferences**. Use `serve --port 8001` if port 8000 is occupied.

To run once and print the source outcomes:

```sh
uv run python -m jobdesk scan
```

The default public feeds require no API keys or subscription. They include TUM Students & Alumni, Celonis, Flix, Auterion, Helsing, ProGlove, Blickfeld, TWAICE, Magazino, FINN, Novaspace, constellr, The Mobility House, tado°, PLAN, and Academia Gruppe. Add a board as `greenhouse:board-id`, `personio:board-id`, `lever:board-id`, `lever-eu:board-id`, or `ashby:board-id`. The scan history shows each feed's scope and result. Failed reads and limited feeds preserve the status of previously seen postings. A listing missing from two complete scans is marked inactive. Its application and draft history remain available in the tracker for tracked jobs.

For each Personio board, Jobdesk combines the German and English XML feeds by position ID. It uses the fuller description and prefers English when the copies have similar coverage. If one feed fails, the scan history names the missing language and records limited coverage.

Open [Activity](http://127.0.0.1:8000/activity) for a pixel-art view of source checks, matches, draft preparation, and applications waiting for your decision. It updates during a scan and links directly to the review queue.

Open [Source coverage](http://127.0.0.1:8000/sources) for recent unique, shared and tracked matches by board. Automated sources include keyless Greenhouse, Personio, Lever, and SmartRecruiters boards, the TUM feed, and Amazon's public careers search. Filtered or bounded searches report limited coverage so missing results preserve earlier job records. The Sources page also has user-run LinkedIn and large-employer search links. A posting link check leaves the tracker status intact.

In **Preferences**, working-student locations and internship area are separate. Europe searches include the UK and Switzerland and listings with an explicit Europe-wide remote scope. Jobdesk uses the published location and leaves generic remote or EMEA-only locations out of that scope when no European location is given.

### Resume an interrupted scan

If Jobdesk stops mid-scan, the next service start resumes the same scan automatically. You can also choose **Resume scan** from the inbox, Activity, or scan history, or run `uv run python -m jobdesk scan`. Jobdesk keeps the original source list and search preferences in the workspace database. API and model credentials continue to come from the local environment.

Jobdesk saves each completed source check together with its listing updates and saves the draft queue before preparing its first letter. A source request or draft generation can repeat if Jobdesk stopped before saving its outcome. Saved checks and drafts count once. The original three-draft limit still applies, and Jobdesk skips a queued job if you saved a letter or moved the application past **New** or **Saved**. Interrupted scans created before checkpointing remain visible in scan history. **Scan now** starts a new scan for those older runs.

The [local digest](http://127.0.0.1:8000/operations) groups new strong matches and prepared drafts by role and lists follow-ups due. It also shows verified SQLite backups. The service creates a backup daily while running and keeps the seven most recent snapshots. If a stopped checkpoint keeps failing, use **Set scan aside** there. You can start a fresh run while the previous scan remains in history.

## Apply

1. Add verified facts and a current PDF CV in **Preferences**. Add availability, work authorization and other personal answers when you can confirm them.
2. Open the [Shortlist](http://127.0.0.1:8000/shortlist) to compare working-student roles and internships. Review employer quotes and the matching profile facts. Use **Fit feedback** to mark a role worth applying to, skipped or undecided and optionally log editing time. You can also choose **Import listing** to paste a public job link and its text.
3. Choose the draft language, prepare or write the letter, and save edits. Open **Application packet** to confirm screening answers and attach any required PDFs. **Check form** reads public upload controls on supported employer sites and shows which ones the employer marks required or optional. Jobdesk also checks these forms for new drafts prepared by a scan. For forms it cannot read, use the employer link to verify uploads. Export a chosen draft as a letter PDF or a short text message, with your CV and only the extra files and confirmed answers you select.
4. Submit directly in the employer portal. Record **Applied** in Jobdesk to set a follow-up seven days out. Edit the date from the tracker.

You can save an optional German CEFR level in **Preferences**. The inbox and tracker flag clear minimums above that level and surface missing descriptions or unconfirmed listings. Open a job to read the employer's wording, including optional German and requirements with no clear level. Confirm missing requirements and posting status on the employer page before applying.

Automatic drafting is off on a fresh install. Enable it in **Preferences** to prepare drafts for up to three of the highest-ranked eligible roles after each scan. It skips roles you marked **Skip**, confirmed requirement conflicts, previously drafted roles, and postings with missing descriptions or stale source evidence.

## Local AI and optional discovery

| Environment variable | Purpose |
| --- | --- |
| `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` | Enable Adzuna Germany with your API account. The connector searches the first page per role around your first saved location. |
| `OLLAMA_MODEL` | Enable AI-assisted drafting using an installed local model. Set this to the model name shown in `ollama list`. |
| `OLLAMA_FALLBACK_MODEL` | Try a second installed local model if the primary model fails before preparing a profile-based draft. |
| `OLLAMA_HOST` | Change the Ollama address. Defaults to `http://127.0.0.1:11434` and accepts loopback addresses. |

The primary model selects relevant verified statements and suggests a short role-specific opening. If the primary fails, Jobdesk tries the configured fallback model and can still produce a profile-based draft without a model. Selected statements keep your original wording. Your CV file and the separate applicant-name field stay out of the model request.

Review the ranking against your local fit decisions and audit draft evidence with `uv run --locked python scripts/evaluate-drafting-models.py --workspace /path/to/data`. Add repeated `--model` flags to test installed local models on the same sampled real postings. The report gives top-five label coverage before showing comparative results.

For a new setup, install [Ollama](https://docs.ollama.com/macos), start it with cloud features disabled, then pull the model.

```sh
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11436 ollama serve
```

In a second terminal:

```sh
OLLAMA_HOST=127.0.0.1:11436 ollama pull qwen3.5:9b-q4_K_M
OLLAMA_HOST=127.0.0.1:11436 ollama pull qwen3.5:4b-q4_K_M
export OLLAMA_HOST=127.0.0.1:11436
export OLLAMA_MODEL=qwen3.5:9b-q4_K_M
export OLLAMA_FALLBACK_MODEL=qwen3.5:4b-q4_K_M
```

A foreground run stores data in `.jobdesk/` by default. Set `JOBDESK_DATA_DIR` to point to another workspace directory.

## Local background service on macOS

Run this from the project directory to register or update Jobdesk for your macOS account. The service runs from Application Support so it can start at login when the checkout is on your Desktop. The installer carries over the original workspace on first install and preserves the installed database on updates.

```sh
uv run --locked python scripts/install-macos-service.py
```

Set `OLLAMA_HOST` and `OLLAMA_MODEL` before the first install to persist local AI settings.

```sh
launchctl print "gui/$(id -u)/local.jobdesk"
launchctl bootout "gui/$(id -u)/local.jobdesk"
```

Data and logs are in `~/Library/Application Support/Jobdesk/data`. To run a CLI scan against the installed service's workspace:

```sh
JOBDESK_DATA_DIR="$HOME/Library/Application Support/Jobdesk/data" uv run --locked python -m jobdesk scan
```

## Verify

```sh
uv run python -m unittest discover -s tests -v
```

## Related work

- [ARF Self-hosted LLM Platform](https://aliennor.github.io/arf-workflow-demo/), a case study on model serving, document-backed assistants, automation, and tracing.
- [Inbox Intelligence](https://github.com/Aliennor/inbox-intelligence), an inbox storage review dashboard with fictional sample data.
- [When Many-Shot Prompting Fails](https://arxiv.org/abs/2510.16809), a coauthored study of functional correctness across more than 90,000 LLM code translations.
- [Operator runbooks](https://github.com/Aliennor/runbooks), a collection of public deployment and operations notes.
