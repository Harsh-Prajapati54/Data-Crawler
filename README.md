<div align="center">

<img src="crawler.png" alt="GitHub Code Crawler" width="250"/>

# 🦀 GitHub Code Crawler

**A configuration-driven, resumable Python source crawler for building high-quality code datasets from GitHub.**

</div>

---

A configuration-driven, resumable Python source crawler that discovers GitHub repositories, samples a diverse repository set, validates and cleans Python code, scans for secrets, deduplicates it, and produces JSONL suitable for code-LLM training.

> [!WARNING]
> **Use responsibly:** This tool crawls publicly available GitHub source code. Always respect GitHub's policies, repository licenses, API/rate limits, and applicable laws. Do not use it to collect private data, secrets, or bypass access controls.


## Run it on GitHub Actions (builds the dataset while you are offline)

`.github/workflows/build-dataset.yml` runs the crawler **every 6 hours** for up to ~5 hours per run. Each run resumes from the saved state, so it keeps finding *new* repositories and never re-adds code it has already collected.

### One-time setup

1. **Push this repository to GitHub** (public repos get unlimited free Actions minutes).
2. Recommended: store the dataset on Hugging Face so it lives in one place:
   - Create a **write** token at <https://huggingface.co/settings/tokens>.
   - In GitHub: *Settings → Secrets and variables → Actions*
     - **Secrets** tab → `HF_TOKEN` = your token
     - **Variables** tab → `HF_DATASET_REPO` = e.g. `your-hf-username/python-code-dataset` (created automatically, **private** by default; set variable `HF_DATASET_PUBLIC=true` to create it public)
3. Optional but recommended: **Secrets** → `CRAWLER_GITHUB_TOKEN` = a GitHub personal access token (fine-grained, *public repositories read-only*, no extra permissions). Without it the workflow uses the built-in token (1,000 API requests/hour instead of 5,000).
4. *Actions* tab → **Build dataset** → **Run workflow** to start the first run now. After that it runs on its own.

If `HF_TOKEN`/`HF_DATASET_REPO` are not set, the workflow still works: each run's dataset is attached to the run as a downloadable **artifact** (kept 90 days) and the crawl state is kept in the Actions cache.

### What each run does

```text
restore state.sqlite3 (Hugging Face or Actions cache)
  -> discover a few more search pages per query (progress is saved)
  -> sample unseen repositories -> download zipballs -> clean / filter / dedup
  -> stop cleanly when the time budget is reached
  -> upload new shards + updated state in one commit (also runs if the crawl failed)
```

Hugging Face repo layout:

```text
data/train/train-<run>.jsonl.gz        {"text": "..."} per file
data/validation/validation-<run>.jsonl.gz
manifest/manifest-<run>.jsonl.gz       provenance: repo, path, commit, license, URL, hashes
state/state.sqlite3                    crawl state (dedup hashes, crawled repos, search progress)
stats/stats-<run>.json                 per-run statistics
README.md                              dataset card (only created if missing)
```

Each run's page in the *Actions* tab shows a summary table (files accepted, total unique files so far, etc.).

### Use the dataset

```python
from datasets import load_dataset

ds = load_dataset("your-hf-username/python-code-dataset")  # add token=... if private
print(ds["train"][0]["text"])
```

Or export everything to one plain-text file (each file followed by `<|file_end|>`):

```powershell
python -m github_code_crawler.json_to_txt "shards/*.jsonl.gz" data/code.txt
```

### Tuning

- Time budget per run: the `max_runtime_minutes` input when running manually (default 300). Keep it ≤ 320 because GitHub stops jobs at 6 hours.
- Schedule: edit the `cron` line in the workflow.
- What gets crawled: `config.yaml` (queries, licenses, quality filters).
- GitHub disables scheduled workflows in repositories with no activity for 60 days; any commit re-enables them.

## LLM-training-oriented processing

On top of syntax checking, secret scanning and deduplication, each file goes through:

- **The Stack-style filters** (`quality`): rejects files with a line over 1,000 characters, average line length over 100, or less than 25% alphanumeric characters (minified code, embedded data, base64 blobs).
- **E-mail redaction** (`privacy.redact_emails`): author/contact addresses are replaced with `<EMAIL>` before hashing (`example.com`-style placeholders are kept).
- **Repository-level train/validation split** so code from one repo never leaks across splits.
- **Cross-run deduplication**: exact + structural hashes are kept in the state DB, so shards from different runs never contain the same file.
- **Per-run shards** (`--output-dir`), so new data is appended without re-uploading old data.
- **Time budget** (`--max-runtime-minutes` / `runtime.max_runtime_minutes`): stops between files and keeps everything collected so far.

## Design goal

The crawler is intentionally **not** a "top GitHub repositories downloader".

A normal run works like this:

```text
configured search queries
        ↓
paginated candidate pool
        ↓
repository quality/license filters
        ↓
remove repositories already completed in previous runs
        ↓
query-group sampling + star-band sampling
        ↓
selected repositories
        ↓
Python file discovery
        ↓
cleaning + syntax/quality checks
        ↓
secret scanning
        ↓
exact + optional structural deduplication
        ↓
repository-level train/validation split
        ↓
train.jsonl / validation.jsonl
```

This means repeated runs can expand the corpus instead of repeatedly crawling the same popular repositories, as long as `output.mode: append` and the persistent state database are retained.

## Project layout

```text
github-code-crawler/
├── main.py
├── config.yaml
├── pyproject.toml
├── requirements.txt
├── .env.example
│
├── src/github_code_crawler/
│   ├── cli.py
│   ├── config.py
│   ├── github_client.py
│   ├── repository.py
│   ├── code_processing.py
│   ├── security.py
│   ├── sampler.py
│   ├── state.py
│   ├── dataset.py
│   ├── pipeline.py
│   ├── hub.py            # Hugging Face sync used by GitHub Actions
│   ├── json_to_txt.py    # JSONL(.gz) -> plain-text corpus export
│   └── logging_utils.py
│
├── .github/workflows/
│   ├── ci.yml            # tests on every push
│   └── build-dataset.yml # scheduled dataset builder
│
└── tests/
```

Each module has one main responsibility, which makes failures easier to isolate and test.

## Installation

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

Copy `.env.example` to `.env` and add your GitHub token:

```text
GITHUB_TOKEN=github_pat_...
```

Do not commit `.env`.

## Test configuration

```powershell
python main.py --dry-run
```

Preview the actual repository selection without downloading source code:

```powershell
python main.py --preview
```

This is useful before a large crawl: it shows the selected repositories, star counts, licenses, and query groups.

## Build a dataset

```powershell
python main.py
```

The command is equivalent to:

```powershell
python -m github_code_crawler
```

when the package is installed in editable mode.

## Diversity and repeated runs

The most important settings are:

```yaml
github:
  queries:
    - name: general
      query: "language:python stars:>=100 archived:false fork:false"
      weight: 0.45
    - name: machine_learning
      query: "language:python topic:machine-learning stars:>=100 archived:false fork:false"
      weight: 0.15

  max_repositories: 300
  max_pages_per_query: 3

sampling:
  strategy: stratified
  repositories_per_run: 100
  candidate_pool_size: 1500
  avoid_previously_crawled: true
```

The crawler:

1. searches all configured query groups,
2. keeps a persistent page position for each query,
3. stores discovered repositories in SQLite so unselected candidates survive to later runs,
4. merges duplicate repository hits,
5. filters repositories,
6. removes repositories already marked `crawled` in the state database,
7. allocates selections across query groups using their weights,
8. samples across star bands within each group.

For example, with `max_pages_per_query: 3`, the first run can discover pages 1-3, the next run pages 4-6, and so on until a query is exhausted. Unselected repositories from earlier pages remain available for later sampling. This prevents the crawler from restarting at the same top repositories on every run.

### Search coverage vs selection

`github.max_repositories` controls how many candidates can be collected **per search query**. `sampling.repositories_per_run` controls how many repositories are actually crawled.

For example:

```text
6 query groups × 300 candidates
             ↓
       candidate pool
             ↓
     select 100 repos
             ↓
        crawl 100
```

Multiple search queries are useful when you want domain diversity. The general query can be kept broad, while other queries target domains such as machine learning, web development, automation, scientific computing, and data science.

## Sampling strategies

```yaml
sampling:
  strategy: stratified
```

Supported strategies:

- `top`: highest-star repositories first.
- `random`: random repositories from the candidate pool.
- `stratified`: query-group allocation plus random sampling inside configurable star bands.

For dataset building, `stratified` is the recommended default.

## Persistent state

The crawler stores state in:

```text
run/state.sqlite3
```

It tracks:

- repositories already completed,
- repositories currently being processed,
- failed repositories,
- exact code hashes,
- structural code hashes.

This gives append runs memory across process restarts.

If a run is interrupted while processing a repository, the next startup recovers repositories left in `processing` state.

## Output modes

### Append mode

```yaml
output:
  mode: append
```

This is recommended for building a large corpus over multiple runs.

The crawler keeps the existing JSONL files and uses `state.sqlite3` to avoid re-crawling completed repositories and previously seen code hashes.

Keep these together:

```text
data/train.jsonl
data/validation.jsonl
data/manifest.jsonl
run/state.sqlite3
```

If you delete the JSONL files but keep the state database, the crawler will intentionally not regenerate already indexed examples.

### Overwrite mode

```yaml
output:
  mode: overwrite
```

This clears the three JSONL output files and resets the persistent crawl state before starting a fresh build.

## Output format

### Training data

`data/train.jsonl` contains records such as:

```json
{"text": "def hello():\n    return 'world'"}
```

This keeps the crawler model-independent. Tokenization should happen later using the tokenizer for the model you actually plan to train.

### Validation data

`data/validation.jsonl` uses the configured validation ratio.

The split is deterministic and repository-based, which reduces train/validation leakage from the same repository.

### Manifest

`data/manifest.jsonl` stores provenance and quality metadata without duplicating the source text.

Example fields include:

```text
repository
file_path
branch
tree_sha
file_sha
license
stars
source_url
exact_hash
structural_hash
characters
non_empty_lines
tokens
split
```

## Data quality and security

The pipeline can:

- ignore vendored/build/cache directories,
- enforce per-file size limits,
- normalize line endings and whitespace,
- reject empty/tiny files,
- reject overly repetitive files,
- reject generated-code markers,
- validate Python syntax,
- count Python tokens,
- scan for potential secrets,
- perform exact deduplication,
- optionally perform conservative structural deduplication.

Secret scanning is heuristic-based and should not be treated as a guarantee that every secret is detected.

The license allowlist is also an initial screening mechanism, not a legal determination that every source file is suitable for every downstream use.

## Rate limits and API behavior

The crawler uses a persistent `requests.Session`, authenticated requests when `GITHUB_TOKEN` is present, retries transient failures, respects rate-limit/reset signals, paginates repository search, and falls back to subtree traversal if the Git tree endpoint reports a truncated recursive result.

GitHub documents a primary authenticated REST limit of 5,000 requests/hour for a personal access token, while search endpoints have stricter limits and GitHub also enforces secondary limits. The crawler therefore avoids uncontrolled concurrency and includes retry/backoff behavior. See the official GitHub API documentation for current limits and best practices.

## Scaling example

For an initial test:

```yaml
github:
  max_repositories: 50
  max_pages_per_query: 1

sampling:
  repositories_per_run: 10

runtime:
  max_files_per_repository: 20
  max_output_records: 500
```

For a larger multi-run corpus:

```yaml
github:
  max_repositories: 300
  max_pages_per_query: 3

sampling:
  repositories_per_run: 100
  candidate_pool_size: 1500

runtime:
  max_files_per_repository: 0
  max_output_records: 0
```

Start small, inspect `run/crawler.log` and `run/stats.json`, then increase the limits.

## Open-source notes

Before publishing your fork/repository publicly:

- choose a license for this crawler itself,
- keep GitHub token credentials out of the repository,
- document the source-code licensing policy you use for datasets,
- preserve provenance in the manifest,
- document the exact configuration used to produce any released dataset.

The license of the crawler is separate from the licenses of source code collected by it.

## Tests

```powershell
pip install -e ".[dev]"
pytest
```

You can also run:

```powershell
python -m compileall -q src tests
```
