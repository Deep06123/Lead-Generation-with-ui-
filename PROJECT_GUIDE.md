# Lead Pipeline – Project Walkthrough

This document explains what the project does and walks through every file under `src/` line by line so the code is easy to understand.

## 1. What This Project Does

The Lead Pipeline is an internal command-line tool. You drop an Apollo CSV export into the `input/` folder and run:

```bash
uv run lead-pipeline run input/leads.csv
```

The pipeline then:

1. **Loads** the Apollo CSV (which uses columns like `Company Name`, `First Name`, `Last Name`, `Title`, `Website`, `Email`).
2. **Validates** each row – bad URLs, bad emails, and duplicates are dropped and logged.
3. **Downloads the homepage** of every remaining company (only the homepage, no crawling, no Apollo scraping).
4. **Asks the MiniMax LLM** to produce three things:
   - A structured summary of the company (industry, services, focus, tech hints).
   - A 0–100 lead score and priority (High / Medium / Low) against your ICP.
   - A short, personalised cold email (under 120 words).
5. **Writes reports** to `output/`:
   - `clean.csv` – validated leads.
   - `validation.csv` – skipped rows with reasons.
   - `scored.csv` – summary, score, reason, email subject.
   - `review.md` – human-friendly review document.
6. **Logs** everything to `logs/pipeline.log`.

If a single lead fails (network error, MiniMax timeout, bad data), the pipeline logs it and keeps going. Nothing is ever sent automatically — you read `review.md`, copy approved emails, and send them in Gmail by hand.

The tool is intentionally simple: no database, no web UI, no auth, no background workers.

---

## 2. Project Structure

```
lead-pipeline/
├── input/
│   └── leads.csv                # Apollo export goes here
├── output/
│   ├── clean.csv
│   ├── validation.csv
│   ├── scored.csv
│   └── review.md
├── logs/
│   └── pipeline.log
├── config/
│   ├── icp.yaml                 # ideal-customer-profile rules
│   └── prompts/
│       ├── summary.md           # prompt for company summary
│       ├── score.md             # prompt for lead scoring
│       └── email.md             # prompt for cold email
├── src/                         # all Python source lives here
│   ├── __init__.py
│   ├── cli.py                   # Typer CLI entrypoint
│   ├── loader.py                # reads the CSV
│   ├── validator.py             # cleans rows, drops duplicates
│   ├── website.py               # downloads the homepage
│   ├── extractor.py             # strips HTML, keeps useful text
│   ├── minimax.py               # MiniMax API client
│   ├── summarizer.py            # Task 1: company summary
│   ├── scorer.py                # Task 2: lead score
│   ├── email_generator.py       # Task 3: cold email
│   ├── reporter.py              # writes CSV / Markdown reports
│   ├── models.py                # Pydantic data models
│   └── settings.py              # config + .env loading
├── tests/                       # pytest test suite
├── pyproject.toml               # uv project + dependencies
├── .env.example                 # copy to .env, add MINIMAX_API_KEY
└── README.md
```

---

## 3. Code Walkthrough (`src/`)

### 3.1 `settings.py`

Centralised configuration. A `Settings` Pydantic model holds all paths, timeouts, and MiniMax connection info. `load_settings()` reads `.env` and returns a populated `Settings` instance. `prepare_directories()` makes sure `output/` and `logs/` exist before writing.

### 3.2 `models.py`

Pydantic models that give every row strong typing:

- `Lead` – a clean company + contact record (`company`, `website`, `contact_name`, `title`, `email`).
- `ValidationResult` – valid leads, skipped rows, duplicates removed.
- `HomepageContent` – the URL we fetched and the plain text we kept.
- `CompanySummary`, `LeadScore`, `GeneratedEmail`, `ProcessedLead` – structured results returned by MiniMax and the per-lead processing record.

Pydantic raises a `ValidationError` for any bad row, and `validator.py` catches that.

### 3.3 `loader.py`

Reads the Apollo CSV using `pandas.read_csv`. `DEFAULT_COLUMN_MAP` translates Apollo's header names (`Company Name`, `First Name`, `Last Name`, …) into the internal field names (`company`, `first_name`, `last_name`, …). After renaming, the code joins first + last name into a single `contact_name`, falls back to `"Unknown Contact"` if both are blank, and returns a list of plain dicts ready for validation. Required columns are checked first; missing columns raise `ValueError`.

### 3.4 `validator.py`

`validate_rows(rows)` walks every dict, tries `Lead.model_validate(row)`, and:

- Records a `ValidationIssue` for rows Pydantic rejects (bad URL, bad email, missing fields).
- Skips duplicates by tracking seen company names and emails (case-insensitive).
- Returns a `ValidationResult` with the surviving `Lead` objects and the list of issues.

### 3.5 `website.py`

A thin `httpx.Client` wrapper for fetching one homepage per lead.

- Configures a custom `User-Agent` and follow-redirects.
- Uses `tenacity` to retry on `TimeoutException` / `NetworkError` (3 attempts, exponential backoff).
- Verifies the response is HTML and that we extracted at least some text.
- Returns a `HomepageContent(url, text)`.
- Implements the context-manager protocol (`with WebsiteClient(...) as w:`) so the HTTP connection closes cleanly.

### 3.6 `extractor.py`

Converts raw HTML into useful plain text with BeautifulSoup.

- Removes `<script>`, `<style>`, `<nav>`, `<footer>`, `<noscript>`, `<svg>`.
- Keeps the `<title>`, all headings, and meaningful paragraphs inside `main` / `article` / `section`.
- Joins text with single spaces, deduplicates, and truncates to ~12 KB so the LLM prompt stays cheap.

### 3.7 `minimax.py`

The MiniMax LLM client.

- Builds a `httpx.Client` with the `Authorization: Bearer …` header and a base URL from settings.
- `structured(prompt, schema)` calls `/text/chatcompletion_v2` with `response_format=json_object`, parses the returned JSON, and validates it against the supplied Pydantic model (so the rest of the pipeline gets typed objects, not raw strings).
- Retries on transient network errors with exponential backoff.
- `render_prompt(path, **values)` loads a `.md` template and substitutes `{placeholders}` so prompts stay in config files, not source code.

### 3.8 `summarizer.py` – Task 1

Loads `config/prompts/summary.md`, fills in the company name, website URL, and extracted homepage text, asks MiniMax for a structured `CompanySummary`, and returns it.

### 3.9 `scorer.py` – Task 2

Loads `config/prompts/score.md` plus the ICP YAML (`config/icp.yaml`), injects the lead, summary, and ICP into the prompt, and asks MiniMax to return a typed `LeadScore` (numeric score, priority enum, reason text).

### 3.10 `email_generator.py` – Task 3

Loads `config/prompts/email.md`, sends the lead + summary + score, and asks MiniMax for a `GeneratedEmail` (`subject`, `opening`, `body`, `cta`). After generation it re-checks word count – anything over 120 words is rejected so the email stays short and human.

### 3.11 `reporter.py`

Pure file writers, no business logic.

- `write_clean_csv` – the surviving leads as CSV.
- `write_validation_report` – skipped rows + reasons.
- `write_scored_csv` – summary, score, priority, reason, subject.
- `write_review` – builds `review.md` as one Markdown section per lead: contact, score, reason, subject, full email body.

### 3.12 `cli.py`

The Typer CLI that ties everything together.

- `configure()` loads settings, creates `output/` and `logs/`, and attaches the rotating log file to `loguru`.
- `load_and_validate(csv_path)` runs `loader` + `validator` and logs counts.
- `process(...)` opens a `WebsiteClient` and a `MiniMaxClient`, then loops through every lead: fetch → summarise → (optional) score → (optional) generate email. Each lead is wrapped in `try/except`; failures land on `item.error` so the loop continues.
- Five commands are exposed:
  - `validate` – writes `clean.csv` + `validation.csv`.
  - `analyze` – adds company summaries.
  - `score` – adds scores.
  - `generate` – adds emails.
  - `run` – does everything (same as `generate`, kept for the spec).
- `run_command` wraps the worker with global logging + a non-zero exit on failure.

---

## 4. End-to-End Flow

```
input/leads.csv
      │
      ▼
loader.load_csv ─► validator.validate_rows
      │                       │
      ▼                       ▼
website.fetch ◄── HomepageContent
      │
      ▼
summarizer.summarize_company ◄── config/prompts/summary.md
      │
      ▼
scorer.score_lead ◄── config/icp.yaml + config/prompts/score.md
      │
      ▼
email_generator.generate_email ◄── config/prompts/email.md
      │
      ▼
reporter.write_scored_csv + write_review
      │
      ▼
output/scored.csv + output/review.md
```

## 5. How To Run

1. `uv sync`
2. Copy `.env.example` to `.env`, set `MINIMAX_API_KEY`.
3. Drop the Apollo CSV into `input/leads.csv`.
4. `uv run lead-pipeline run input/leads.csv`
5. Open `output/review.md`, copy the email you like, paste into Gmail, send.

## 6. Where To Extend

- **New lead source** – add another `DEFAULT_COLUMN_MAP` variant and a new branch in `loader.py`.
- **New LLM** – replace `minimax.py` with a different provider that returns typed JSON; the rest of the pipeline only depends on `CompanySummary`, `LeadScore`, and `GeneratedEmail`.
- **More fields in the report** – extend the models in `models.py` and the writers in `reporter.py`.
- **Different prompts** – edit the `config/prompts/*.md` files; no code change required.










## what to know more 

- about score criteria

*** ICP rules — config/icp.yaml
The Ideal Customer Profile is what the score is measured against.

industries:
  - SaaS
  - professional services
  - ecommerce
company_sizes:
  min_employees: 10
  max_employees: 500
positive_signals:
  - growing team
  - modern technology offering
  - repetitive manual workflows
  - clear opportunity for AI automation
negative_signals:
  - no active website
  - consumer-only business
  - unclear business model
scoring:
  high: 80
  medium: 50
Industries tell the LLM which sectors count as a fit (e.g. SaaS).
Company size is checked against Apollo's # Employees column via the homepage analysis.
Positive / negative signals guide the LLM when it justifies the score.
scoring.high / scoring.medium are the thresholds MiniMax uses to pick the priority label (High if score ≥ high, otherwise Medium if ≥ medium, otherwise Low).
****