<<<<<<< HEAD
# Lead Pipeline

Internal CLI pipeline that validates Apollo CSV exports, analyzes supplied company homepages, scores leads against a configurable ICP, and creates personalized emails for manual review and sending.

## Setup

```bash
uv sync
copy .env.example .env
```

Add `MINIMAX_API_KEY` to `.env`. Adjust `config/icp.yaml`, prompt files, and `MINIMAX_MODEL` as needed for the MiniMax account.

## Input

The default CSV headers are:

```csv
Company,Website,Contact Name,Title,Email
```

Only the supplied homepage is fetched. The application does not crawl websites, scrape Apollo, or send email.

## Commands

```bash
uv run lead-pipeline validate input/leads.csv
uv run lead-pipeline analyze input/leads.csv
uv run lead-pipeline score input/leads.csv
uv run lead-pipeline generate input/leads.csv
uv run lead-pipeline run input/leads.csv
```

The complete pipeline creates `output/clean.csv`, `output/validation.csv`, `output/scored.csv`, `output/review.md`, and `logs/pipeline.log`. A failed lead is logged and does not stop remaining leads.

## Development

```bash
uv run ruff check .
uv run mypy src
uv run pytest
```
=======
# Lead-Generation-with-ui-
>>>>>>> aa0a23191caf2554504d62fb4478d43fb1f57189
