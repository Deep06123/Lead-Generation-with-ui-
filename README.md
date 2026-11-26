# Lead Pipeline

Internal CLI pipeline that validates Apollo CSV exports, analyzes supplied company homepages, scores leads against a configurable ICP, and creates personalized emails for manual review and sending.

## Setup

```bash
uv sync
copy .env.example .env
```

Open `.env` and set the API key for whichever provider you want. Adjust `config/icp.yaml` and the
prompt files to taste.

## LLM provider

Any model, one env var. Set `LLM_PROVIDER`, or just drop in a provider's own key and it is detected:

```bash
uv run lead-pipeline providers     # list every provider, show the active one
```

| Provider | `LLM_PROVIDER` | Key | Default model |
|---|---|---|---|
| MiniMax | `minimax` | `MINIMAX_API_KEY` | `MiniMax-M2.1` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` | `claude-opus-5` |
| OpenAI | `openai` | `OPENAI_API_KEY` | `gpt-4.1` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` | `gemini-2.5-pro` |
| Groq | `groq` | `GROQ_API_KEY` | `llama-3.3-70b-versatile` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-chat` |
| Mistral | `mistral` | `MISTRAL_API_KEY` | `mistral-large-latest` |
| xAI | `xai` | `XAI_API_KEY` | `grok-4` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` | `anthropic/claude-opus-5` |
| Together | `together` | `TOGETHER_API_KEY` | Llama 3.3 70B |
| Fireworks | `fireworks` | `FIREWORKS_API_KEY` | Llama 3.3 70B |
| Ollama (local) | `ollama` | none | `llama3.3` |
| LM Studio (local) | `lmstudio` | none | `local-model` |
| Anything OpenAI-compatible | `custom` | `LLM_API_KEY` | set `LLM_MODEL` |

Override the model or endpoint for any of them with `LLM_MODEL` and `LLM_BASE_URL`.

Under the hood there are three shapes: Anthropic goes through the official `anthropic` SDK
(`messages.parse()` validates straight into the pipeline's Pydantic models), MiniMax uses its own
endpoint, and everything else speaks OpenAI-compatible `/chat/completions`. Providers that reject
strict `json_schema` fall back to plain JSON mode automatically, and fenced ```` ```json ```` replies
are unwrapped either way — so a model that formats loosely still produces usable leads.

## Input

CSV or Excel (`.csv`, `.xlsx`, `.xls`). Both Apollo export shapes are detected automatically:

```csv
Company Name,Website,First Name,Last Name,Title,Email   # contacts export
Company Name,Website,Industry,# Employees               # accounts export
```

For accounts exports there is no contact address, so one is derived from the domain
(`contact@<domain>`) and flagged `unverified` in the dashboard.

Only the supplied homepage is fetched. The application does not crawl websites, scrape Apollo, or send email.

## Dashboard

```bash
uv run lead-pipeline serve
```

Prints a URL. Open it, upload a CSV or Excel file, and watch the run fill in live:

- **Cards** — Uploaded / Ready / Review / Skip / Failed, using the thresholds in `config/icp.yaml`
  (`scoring.high`, `scoring.medium`). Edit that file to move the bar; no code change needed.
- **Rows** — company, recipient address with a copy button, score, and the full draft inline.
- **Downloads** — the same four reports the CLI writes.

Nothing is sent. There is no SMTP anywhere in the project: you copy the draft and send it yourself.
Runs are held in memory and lost on restart; the files in `output/` are the durable record.

## Commands

```bash
uv run lead-pipeline validate input/leads.csv
uv run lead-pipeline analyze  input/leads.csv
uv run lead-pipeline score    input/leads.csv
uv run lead-pipeline generate input/leads.csv
uv run lead-pipeline run      input/leads.csv
uv run lead-pipeline serve
uv run lead-pipeline providers
```

Leads are processed 8 at a time; tune with `--concurrency/-c` (1–32).

The complete pipeline creates `output/clean.csv`, `output/validation.csv`, `output/scored.csv`, `output/review.md`, and `logs/pipeline.log`. A failed lead is logged and does not stop remaining leads.

## Development

```bash
uv run ruff check .
uv run mypy src
uv run pytest
```
