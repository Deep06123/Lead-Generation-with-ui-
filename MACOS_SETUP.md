# Running this on a Mac

Works on Intel and Apple Silicon. Every binary dependency ships an Apple
Silicon wheel, so nothing compiles. The Google Maps scraper resolves to
`google_maps_scraper-1.30.1-darwin-arm64` (or `-amd64` on Intel).

## First, from the Linux machine

Push, or the Mac clones a broken `main`.

```bash
git commit -m "Restore the gigs modules and profiles 051cc9a left out"
git push origin main
```

## Then, on the Mac

Git and the command-line tools:

```bash
xcode-select --install
```

uv — the only prerequisite, it fetches Python 3.12 itself:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```bash
exec $SHELL -l
```

```bash
uv --version
```

Clone:

```bash
git clone https://github.com/Deep06123/Lead-Generation-with-ui-.git
```

```bash
cd Lead-Generation-with-ui-
```

Install — creates `.venv` from `uv.lock`:

```bash
uv sync
```

Configure:

```bash
cp .env.example .env
```

```bash
echo 'GEMINI_API_KEY=your-key-here' >> .env
```

```bash
uv run lead-pipeline providers
```

Browser for reading homepages, ~400 MB, once:

```bash
uv run playwright install chromium
```

Check:

```bash
uv run pytest
```

Start the dashboard:

```bash
uv run lead-pipeline serve
```

Open http://127.0.0.1:8000

## Notes

Run every command from the repo root — `vendor/`, `config/` and `output/`
resolve from the working directory.

The Maps scraper binary downloads itself on the first local-business
search (74 MB, once). To get it over with first:

```bash
uv run lead-pipeline scraper install
```

```bash
uv run lead-pipeline scraper status
```

`.env`, `input/`, `output/`, `logs/` and `uploads/` are gitignored and do
not come with the clone. `config/icp.yaml` and the prompt files do.

Never copy `vendor/` from the Linux machine — that binary is a Linux
build and will not run here.
