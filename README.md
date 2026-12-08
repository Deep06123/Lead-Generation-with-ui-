# Lead Pipeline

Internal CLI pipeline that takes a lead list — an Apollo export, a job-board scrape, or a business-directory search it runs itself — researches each company, scores it against a configurable ICP, and drafts a personalized message for manual review and sending.

## Setup

```bash
uv sync
cp .env.example .env        # Windows: copy .env.example .env
```

Open `.env` and set the API key for whichever provider you want. Adjust `config/icp.yaml` and the
prompt files to taste.

### On a fresh machine

`uv` is the only prerequisite — it fetches Python 3.12 itself, so there is nothing to install
beforehand. On macOS:

```bash
xcode-select --install                          # git and compilers, if not already there
curl -LsSf https://astral.sh/uv/install.sh | sh
exec $SHELL -l                                  # reload PATH
```

Then clone and install:

```bash
git clone git@github.com:Deep06123/Lead-Generation-with-ui-.git
cd Lead-Generation-with-ui-

uv sync                                 # creates .venv, installs from uv.lock
cp .env.example .env                    # then paste in your API keys
uv run lead-pipeline providers          # confirms the active provider and key

uv run pytest                           # verify
uv run lead-pipeline serve              # dashboard, prints the URL
```

Two things to know:

- **Secrets and data do not travel with the clone.** `.env`, `input/`, `output/`, `logs/` and
  `uploads/` are all gitignored — copy them across by hand if you want them. `config/icp.yaml`
  and the prompt files *are* tracked, so your ICP and prompt tuning comes over.
- **Don't copy `vendor/` between machines.** The Google Maps scraper binary is
  platform-specific; the first search that needs it fetches the right build for the
  machine it runs on (or `uv run lead-pipeline scraper install`, to get it over with). Likewise the Playwright browser (~400 MB, into `~/.cache/ms-playwright`)
  downloads itself on first use — there is no separate install step.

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

## Job boards as a lead source

A company advertising a role it cannot fill has work that is defined, funded, and unstaffed.
[JobSpy](https://github.com/speedyapply/JobSpy) fetches those postings and the pipeline treats
them as leads:

```bash
uv run lead-pipeline boards                               # which boards you can ask
uv run lead-pipeline scrape "react developer" -l Chicago  # writes input/jobs-*.csv
uv run lead-pipeline scrape "php developer" --run         # scrape, then score in one go
```

Useful flags: `--boards/-b` (default `indeed,linkedin`), `--results/-n` **per board**,
`--hours-old`, `--job-type contract`, `--remote`, `--country` (Indeed, Glassdoor and SEEK),
`--proxy` (repeatable), and `--descriptions`.

`--descriptions` fetches each posting's own page so a real address in the ad is found instead of
guessing `contact@<domain>`. It costs one extra request per posting and is blocked more often.
Only Indeed returns descriptions without it.

Two rules keep the output honest, both in `src/loader.py`:

- **The website must be the company's own.** An Indeed or LinkedIn profile page is not a company
  site, so it is dropped rather than used to invent `contact@indeed.com`.
- **One company, one lead.** A firm advertising four roles is one prospect, not four.

The scrape is also available on the dashboard ("Or scrape job boards"), which queues it behind any
running file — job boards rate-limit too. Either way the CSV lands in `input/`, so a scrape you
liked can be re-scored against a different prompt set without fetching it again.

The `hiring-signal` prompt set in `config/prompts/` is written for this input; pair it with
`--prompts hiring-signal`.

### Which boards actually work

Measured live on 30 November 2026, 8 postings per board, with `--descriptions`:

| Board | Verdict |
|---|---|
| `indeed` | **best** — the only board returning descriptions with the search |
| `glassdoor` | works |
| `seek` | works with `--descriptions` (0 leads without) |
| `bdjobs` | works with `--descriptions` (0 leads without) |
| `linkedin` | works, but rate-limits hard on repeat calls — use a proxy |
| `naukri`, `bayt`, `hellowork` | fetch fine, **0 leads** — they link only their own profile pages and publish no address in the ad either |
| `zip_recruiter` | failing — responds `307` |
| `google` | failing — returns no job data (already excluded from the defaults) |

`lead-pipeline boards` prints this. The best measured combination is
`-b indeed,glassdoor,seek --descriptions`.

`--country` only reaches Indeed, Glassdoor and SEEK — but JobSpy validates it up front, so an
unsupported value fails *every* board in the run. Bangladesh is the trap: `bdjobs` is a
Bangladeshi board and "bangladesh" is not a country JobSpy knows. Leave it at the default for
the regional boards, and see `lead-pipeline countries` for the 68 accepted names.

Boards block datacentre IPs aggressively. A board that fails is reported per board and the others
still run; only an all-boards failure stops the scrape, so an empty file never gets mistaken for
"nobody is hiring".

Proxies help with that, and are rotated one request at a time. Set them once in `.env`:

```bash
SCRAPE_PROXIES=http://user:pass@host:8080,http://user:pass@host2:8080
```

Or name them per run with `--proxy` (repeatable) on the CLI, or the **Proxies** box on the
dashboard form (one per line, or comma-separated). A proxy named on the run wins over
`SCRAPE_PROXIES` — the point of naming one is to use that one.

Proxies are held in memory for the run only. A proxy URL usually carries a username and password,
so the run's saved description records the count and never the URLs.

## Business directories as a lead source

The other half of the sourcing story. A job ad says a company has work it cannot staff; a
directory listing says a company exists, how busy it looks, and **whether it has a website at
all**. For selling web development the second signal is the stronger one — a restaurant with
400 reviews and no site is a better prospect than one that already has a site.

```bash
uv run lead-pipeline sources                                   # which directories you can ask
uv run lead-pipeline find dentists -l Mohali --without-website
uv run lead-pipeline find "furniture manufacturer" -s indiamart -l Jalandhar
```

| Source | What it gives | Reliability |
|---|---|---|
| `google_maps` | name, address, phone, website, category, rating, reviews | **official Places API** — needs a key, costs money, ToS-clean |
| `google_maps_scrape` | the same, **plus email** | **free** — a scraper you host; against Google's terms |
| `indiamart` | B2B suppliers and manufacturers, name + city | **not working** — see below |
| `justdial` | local businesses, name + city + rating | **not working** — see below |
| `mca` | newly incorporated Indian companies, **with an email address** | free official bulk file you download — not fetched |

Naming no source searches Google Maps by whichever road is open: the Places API if
`GOOGLE_MAPS_API_KEY` is set, the scraper if not. `sources` marks the one you would get
with a `*`, and both the CLI and the dashboard decide the same way — so a machine with no
key never fails a search just for want of one.

### Google Maps without the bill

`google_maps_scrape` is the same directory by the other road:
[gosom/google-maps-scraper](https://github.com/gosom/google-maps-scraper), kept **inside
this repo** and run as a subprocess. No Docker, no service, no second window — a search
writes its query to a file, runs the binary once, and reads the CSV it leaves behind.

The binary is a 74 MB static build and is not committed — **the first search that needs it
fetches it**, so a fresh clone has no install step. Bring that download forward with the
dashboard button (**Get the scraper now**, under the Directories checkboxes) or the CLI:

```bash
uv run lead-pipeline scraper install        # into vendor/, checksum-verified
uv run lead-pipeline scraper status         # where it is, or where it would go
uv run lead-pipeline scraper remove         # delete it again

uv run lead-pipeline find dentists -l Mohali                  # if no API key is set
uv run lead-pipeline find dentists -l Mohali -s google_maps_scrape   # always
```

The first search after that downloads a browser (~400 MB, once, into
`~/.cache/ms-playwright`). The scraper does that itself.

It is pinned to one release and checked against the project's own published SHA-256 before
it is made executable — this downloads a program and runs it, so a mismatch is a hard stop
rather than a warning. `MAPS_SCRAPER_BIN` points at a binary you built or installed
yourself and skips all of that. `MAPS_SCRAPER_EMAIL`, `MAPS_SCRAPER_DEPTH`,
`MAPS_SCRAPER_WORKERS`, `MAPS_SCRAPER_MAX_MINUTES` and `MAPS_SCRAPER_LANG` are documented
in `.env.example`.

**What it buys you.** No key, no billing account, no per-search cost, and an **email
address** — which it finds by opening the business's own website and following its contact
links. Until now `mca` was the only source here that had one.

**What it costs you.** It drives a headless browser against maps.google.com. Google's terms
do not permit that, and the page changes without warning, so this is the source that will
break — the opposite bargain from the Places API. It is also slow where the API is instant,
because somewhere a browser is scrolling a map. `find` prints an upper bound before it
starts.

**Measured on 1 December 2026** (Mohali/Zirakpur/Kharar, no proxy):

| Search | Returned | Time |
|---|---|---|
| dentists, with emails | 20 businesses, 8 emails | 84s |
| cafes, no emails | 20 businesses, 7 with no website | 59s |
| gyms, with emails | 20 businesses, 10 with no website, 7 emails | 59s |
| opticians, no emails | 16 businesses, 10 with no website | 28s |

One scroll is about 20 businesses, and most local searches run out after one or two, so a
bigger `--limit` usually costs nothing. Email collection is the expensive part: it is a
second website fetched and read per business.

Two notes on using it:

- **Do not tick both Google sources.** They find the same businesses and merge into one row
  on the phone number, so the only thing the second one adds is the bill from the first.
- **Emails and `--without-website` do not mix.** An email can only be found by visiting a
  site, and `--without-website` keeps only the businesses that have none. So email
  collection switches itself off in that mode; `MAPS_SCRAPER_EMAIL=1` forces it back on if
  you want both halves of a list.

### Newly registered companies (MCA)

The best signal of the four, and the only free official one. A company incorporated last month
has no website, has money in the bank, and nobody has told it that yet. The register also
publishes an **email address** for most companies, which no other directory here does.

It is not fetched: the Ministry of Corporate Affairs has no API and its search sits behind a
captcha. What it does publish is a free bulk file. Download it once a month —

- `mca.gov.in` → MCA Services → Master Data, or
- `data.gov.in` → search "Company Master Data"

— drop the `.xlsx`, `.csv` or `.zip` into `input/`, and it is picked up automatically:

```bash
uv run lead-pipeline find -s mca -l Punjab                    # every new company in Punjab
uv run lead-pipeline find "computer programming" -s mca       # filter on business activity
uv run lead-pipeline find -s mca -f ~/Downloads/mca.zip --since-days 30
```

`QUERY` is optional for `mca` alone — "every new company in Punjab" is a complete search, and
the term only filters on business activity. `--since-days` defaults to 180, which matters for
the master file (it lists every company ever registered, and a firm incorporated in 2011 is not
a new-business lead). Struck-off and dissolved companies are dropped. Column names drift between
years and between the two portals, so headers are matched by meaning rather than exact spelling.

### IndiaMART and JustDial

Measured on 30 November 2026: **neither returns results to any client we can run**, and the
reason is not a stale selector.

- **IndiaMART** caps its response to non-browser clients at exactly 30,000 bytes and ships a
  Next.js shell whose `searchResponse` is `null`. It parses the query correctly — the page
  echoes back the right keyword and city — and then returns nothing. A headless Chromium does
  no better: the page loads GoKwik bot fingerprinting and never requests the listings at all.
- **JustDial** returns a 14-byte shell over plain HTTP and refuses headless Chromium outright
  with `ERR_HTTP2_PROTOCOL_ERROR`.

Both are kept, failing loudly with the real diagnosis, in case this changes. Neither permits
automated collection in its terms.

One trap worth knowing about: IndiaMART's shell pads itself with **hardcoded placeholder
cards** — a search for "dentists in Mohali" comes back decorated with "cotton t-shirts
supplier, Noida". `_is_placeholder()` refuses anything carrying those `static*` class names,
because a source that invents plausible-looking leads is far more dangerous than one that
returns none. There is a test pinning that behaviour.

**Use `google_maps` (or `google_maps_scrape`) and `mca`.** Those work.

**Cost.** Asking Places for a website field bills at the Enterprise tier: ~$35 per 1,000
requests, with the first 1,000 a month free. One request returns 20 businesses, so the free
allowance covers roughly 20,000 businesses a month. `find` prints the estimate and asks before
spending anything; pass `--yes` to skip the prompt. "Has no website" is not something the API
can filter on, so `--without-website` filters after fetching — you pay for the ones that do
have a site.

Businesses found by more than one source are merged on their phone number, so the same shop
spelled two ways is one lead.

### Leads with no website

These are the good ones, and they need the pipeline to work differently:

- **Nothing to fetch.** There is no homepage, so `summarize_company()` reads the *listing*
  instead — category, rating, review count, address — introduced to the model as a third
  party's description rather than the company's own words.
- **No email, ever.** Maps does not publish addresses, and `contact@` a business with no domain
  would bounce, so none is invented. The draft is reached by phone instead; `review.md` names
  the channel rather than printing an empty `Email:` line.

A `Lead` therefore needs a company name plus **at least one** of website, email or phone — one
to research by, or one to reach them by. That is looser than it used to be: a lead with a
website but no address now gets through, where before it was dropped.

## Finding work for yourself

Every other source in this project answers "who should I sell to?". `gigs` answers the
opposite question — **which long-term freelance contracts on LinkedIn match my own profile?**

```bash
uv run lead-pipeline gigs                       # the whole profile -> output/gigs-*.csv + .md
uv run lead-pipeline gigs -t "contract rag engineer" --locations ""
```

It reads `config/freelance-profile.yaml`: your search terms, your skills and what each is
worth, the phrases that mean *long-term*, and the ones that mean *not this*. Edit that file
rather than the code — it is the only thing that decides what scores well.

### Building that profile from a CV

Writing the profile by hand works for one person. For anyone else, point `profile` at a CV:

```bash
uv run lead-pipeline profile ~/cv.pdf                      # -> config/profile-<name>.yaml
uv run lead-pipeline profile https://example.com/me --run  # draft it, then search with it
uv run lead-pipeline profile ~/cv.docx --dry-run           # see the draft, write nothing
```

Reads `.pdf`, `.docx`, `.txt`, `.md` or a public URL, and makes **one** LLM call to translate
it into a search profile. That translation is the whole point and it is the one job here that
rules are bad at: a CV says "LangGraph, 3 years"; LinkedIn indexes "contract AI engineer". The
model writes search terms in the board's vocabulary, groups skills with the aliases adverts
actually use, and picks a title blocklist of the adjacent roles *you specifically* would be
wrongly shown.

What it is deliberately *not* asked for are the `long_term_signals` and `negative_signals`
tables. Those describe what a good freelance contract looks like, not who you are — they are
the same for everybody, so they are copied from the template rather than regenerated and
quietly degraded per CV.

The draft is written, then immediately loaded back through `load_profile` — a profile `gigs`
cannot parse is worse than none, because the failure would otherwise surface inside a run that
had already spent its requests. Two guards worth knowing about: a `must_match_any` key the
model invented is dropped (it would reject every posting and read as "no work exists"), and an
empty gate falls back to your heaviest skills rather than letting anything through.

Read it before you spend 300 requests on it. It is a first draft, and a human who knows the
market will beat it.

Output is two files: a CSV ranked by score (with `company`, `title` and `job_url`, so
`lead-pipeline run` can take it straight on if you want the hiring company researched too),
and a `.md` shortlist grouped into **strong** and **worth a look**, each with the evidence
behind its score and the link.

### Why it is cheap

The expensive request is the description page — one per posting, rate-limited, and the first
thing that gets you blocked. So almost none of them happen:

| Stage | What it costs | What it saves |
| --- | --- | --- |
| Search | 1 request per 10 results, per (term, location) | — |
| Dedupe | free | overlapping terms return the same postings; a 12-term run collapses 40–60% |
| Title filter | free | recruiters, interns, WordPress and frontend-only never cost a fetch |
| Budget | `--max-details` (default 60) | the budget goes to the best titles first, not the first 60 found |
| Cache | free | `.cache/linkedin-descriptions.json`, 14 days — tomorrow's run re-reads today's postings for nothing |
| Scoring | free | pure text rules. No LLM, no API key, no per-lead cost |

A posting whose description could not be fetched is still scored on its title, capped at 55 so
it ranks below anything that was actually read — and the report says so rather than quietly
treating the silence as a "no".

Two LinkedIn facts worth knowing. JobSpy's LinkedIn scraper **ignores `is_remote` and
`job_type`**, so contract-ness and remote-ness are decided here, from the posting's own words —
which is why the search terms carry "freelance" and "contract" themselves. And LinkedIn
rate-limits search pagination hard from a datacentre IP: expect `429` after the first page of
each term, which costs you depth, not the run. `--proxy` (or `SCRAPE_PROXIES`) fixes it.

```bash
uv run lead-pipeline gigs --max-details 120 --proxy http://user:pass@host:8080
uv run lead-pipeline gigs --hours-old 48      # only what was posted since the last run
uv run lead-pipeline gigs --refresh           # ignore the cache and refetch
```

### In the dashboard

All of it is on the **Find work** tab (`lead-pipeline serve` → `/gigs`), which is a separate
section rather than part of the run flow — a gig search has no upload, no LLM and no drafts,
so it would have had to be bent badly to fit.

- **Profiles** — every profile in `config/` that loads, with the selected one marked. Upload a
  CV or paste a URL to build a new one; **Edit** opens the YAML with a note on what each
  section does. A broken edit is rejected and the file left untouched, so a typo cannot
  survive to break a run twenty minutes in. The shipped template cannot be deleted — every
  generated profile copies its signal tables from it.
- **Search** — every CLI flag as a field. Blank means "use the profile's own". The button
  shows the estimated request count and runtime before you press it.
- **Live progress** — the job page polls a fragment: which search it is on, how many
  descriptions are read, and whether LinkedIn has started throttling. Safe to close; the run
  keeps going and writes its files.
- **Results** — leads as cards, ranked, colour-coded strong / worth-a-look, each with its
  matched skills, the evidence behind its score, and any concerns, plus links to the CSV and
  shortlist.

One job runs at a time, on purpose. LinkedIn rate-limits by IP, so a second concurrent search
would not finish sooner — it would make the first one worse.

## Dashboard

```bash
uv run lead-pipeline serve
```

Prints a URL. Open it, upload a CSV or Excel file, and watch the run fill in live:

Four sections in the header: **Runs** (lead processing), **Saved** (the shortlist),
**Find work** (freelance gigs — see above), and **Prompt sets**.

- **Cards** — Uploaded / Ready / Review / Skip / Failed, using the thresholds in `config/icp.yaml`
  (`scoring.high`, `scoring.medium`). Edit that file to move the bar; no code change needed.
- **Rows** — company, recipient address with a copy button, score, and the full draft inline.
- **Downloads** — the same four reports the CLI writes.

### Saved leads

A run is a batch: you read it once and most of it is noise. **Save** on a lead card keeps it
on a shortlist — the **Saved** tab in the header, with a count beside it — and `/saved` holds
every lead you kept, across every run, newest first, with its draft and a
`Download saved.csv`.

What is stored is a copy, not a link. Delete the run a lead came from and the lead stays,
marked *run gone*; the shortlist lives in `uploads/saved.json` and survives a restart.
Saving does not touch the run or its reports.

Nothing is sent. There is no SMTP anywhere in the project: you copy the draft and send it yourself.

## Commands

```bash
uv run lead-pipeline scrape "react developer" -l Chicago   # job boards -> input/jobs-*.csv
uv run lead-pipeline find dentists -l Mohali               # directories -> input/biz-*.csv
uv run lead-pipeline profile ~/cv.pdf                      # a CV -> config/profile-*.yaml
uv run lead-pipeline gigs                                  # freelance work for you -> output/gigs-*
uv run lead-pipeline validate input/leads.csv
uv run lead-pipeline analyze  input/leads.csv
uv run lead-pipeline score    input/leads.csv
uv run lead-pipeline generate input/leads.csv
uv run lead-pipeline run      input/leads.csv
uv run lead-pipeline serve
uv run lead-pipeline boards
uv run lead-pipeline sources
uv run lead-pipeline prompts
uv run lead-pipeline providers
uv run lead-pipeline runs --keep-last 20 --delete
```

Leads are processed 8 at a time; tune with `--concurrency/-c` (1–32).

The complete pipeline creates `output/clean.csv`, `output/validation.csv`, `output/scored.csv`, `output/review.md`, and `logs/pipeline.log`. A failed lead is logged and does not stop remaining leads.

## Development

```bash
uv run ruff check .
uv run mypy src
uv run pytest
```
