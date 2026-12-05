"""Sync crawl state and dataset shards with a Hugging Face dataset repository.

Used by the GitHub Actions workflow so the dataset keeps growing across runs
on machines that start empty every time:

    # before crawling: restore state.sqlite3 (dedup hashes, crawled repos, search progress)
    python -m github_code_crawler.hub pull --repo user/python-code --state run/state.sqlite3

    # after crawling: upload this run's shards + the updated state in one commit
    python -m github_code_crawler.hub push --repo user/python-code \\
        --data-dir out --state run/state.sqlite3 --stats run/stats.json --run-id 123-1

Requires ``pip install -e ".[hub]"`` and an ``HF_TOKEN`` with write access.
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

STATE_IN_REPO = "state/state.sqlite3"

DATASET_CARD = """---
pretty_name: Python Code (GitHub crawl)
license: other
language:
- code
task_categories:
- text-generation
tags:
- code
- python
configs:
- config_name: default
  data_files:
  - split: train
    path: data/train/*.jsonl.gz
  - split: validation
    path: data/validation/*.jsonl.gz
---

# Python code dataset

Python source files collected from permissively licensed (MIT, Apache-2.0,
BSD-2/3-Clause) public GitHub repositories by
[Data-Crawler](https://github.com/Harsh-Prajapati54/Data-Crawler), running on a
schedule in GitHub Actions. Each run appends new shards.

Processing: syntax validation, quality filters (generated code, line length,
repetition, alphanumeric ratio), secret scanning, e-mail redaction, exact and
structural deduplication across all runs, and a repository-level
train/validation split.

```python
from datasets import load_dataset
ds = load_dataset("{repo_id}")
print(ds["train"][0]["text"])
```

- `data/{{train,validation}}/*.jsonl.gz`: `{{"text": ...}}` records
- `manifest/*.jsonl.gz`: provenance per file (repository, path, commit, license, URL, hashes)
- `state/state.sqlite3`: crawler state used to resume and deduplicate
- `stats/*.json`: per-run statistics

Each file keeps the license of its source repository; see the manifest for attribution.
"""


def _token(explicit: str | None) -> str | None:
    return explicit or os.getenv("HF_TOKEN") or None


def checkpoint_sqlite(path: Path) -> None:
    """Merge any WAL file into the main database so the single file is complete."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _gzip(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, gzip.open(dst, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout, length=1024 * 1024)


def stage_files(
    data_dir: Path,
    staging_dir: Path,
    run_id: str,
    *,
    state: Path | None = None,
    stats: Path | None = None,
    train_name: str = "train.jsonl",
    validation_name: str = "validation.jsonl",
    manifest_name: str = "manifest.jsonl",
) -> list[tuple[Path, str]]:
    """Prepare local files for upload. Returns (local_path, path_in_repo) pairs."""
    staged: list[tuple[Path, str]] = []
    shards = (
        (train_name, f"data/train/train-{run_id}.jsonl.gz"),
        (validation_name, f"data/validation/validation-{run_id}.jsonl.gz"),
        (manifest_name, f"manifest/manifest-{run_id}.jsonl.gz"),
    )
    for name, repo_path in shards:
        src = data_dir / name
        if src.exists() and src.stat().st_size > 0:
            dst = staging_dir / repo_path
            _gzip(src, dst)
            staged.append((dst, repo_path))

    if state is not None and state.exists():
        checkpoint_sqlite(state)
        staged.append((state, STATE_IN_REPO))

    if stats is not None and stats.exists():
        staged.append((stats, f"stats/stats-{run_id}.json"))

    return staged


def pull_state(repo_id: str, state_path: Path, token: str | None) -> bool:
    """Download the saved state. Returns False when there is none yet (first run).

    Any other failure raises, so a network hiccup can never cause a run to
    start from an empty state and then overwrite the real one.
    """
    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi(token=token)
    if not api.repo_exists(repo_id, repo_type="dataset"):
        print(f"Dataset repo {repo_id} does not exist yet; starting with empty state")
        return False
    if not api.file_exists(repo_id, STATE_IN_REPO, repo_type="dataset"):
        print(f"No {STATE_IN_REPO} in {repo_id} yet; starting with empty state")
        return False

    downloaded = hf_hub_download(repo_id, STATE_IN_REPO, repo_type="dataset", token=token)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(f"{state_path}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(downloaded, state_path)
    print(f"Restored state from {repo_id} ({state_path.stat().st_size:,} bytes)")
    return True


def push_run(
    repo_id: str,
    staged: list[tuple[Path, str]],
    run_id: str,
    token: str | None,
    *,
    private: bool = True,
    retries: int = 4,
) -> None:
    from huggingface_hub import CommitOperationAdd, HfApi

    api = HfApi(token=token)
    api.create_repo(repo_id, repo_type="dataset", private=private, exist_ok=True)

    operations = [
        CommitOperationAdd(path_in_repo=repo_path, path_or_fileobj=str(local))
        for local, repo_path in staged
    ]
    if not api.file_exists(repo_id, "README.md", repo_type="dataset"):
        operations.append(
            CommitOperationAdd(
                path_in_repo="README.md",
                path_or_fileobj=DATASET_CARD.format(repo_id=repo_id).encode("utf-8"),
            )
        )
    if not operations:
        print("Nothing to upload")
        return

    for attempt in range(1, retries + 1):
        try:
            api.create_commit(
                repo_id,
                operations=operations,
                commit_message=f"Crawler run {run_id}",
                repo_type="dataset",
            )
            break
        except Exception as exc:  # network / 5xx from the Hub
            if attempt == retries:
                raise
            delay = 15 * attempt
            print(f"Upload attempt {attempt} failed ({exc}); retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)

    for _, repo_path in staged:
        print(f"Uploaded {repo_path}")
    print(f"Done: https://huggingface.co/datasets/{repo_id}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync crawler state/data with the Hugging Face Hub")
    parser.add_argument("--token", default=None, help="Defaults to the HF_TOKEN environment variable")
    sub = parser.add_subparsers(dest="command", required=True)

    pull = sub.add_parser("pull", help="Restore state.sqlite3 from the dataset repo")
    pull.add_argument("--repo", required=True)
    pull.add_argument("--state", type=Path, default=Path("run/state.sqlite3"))

    push = sub.add_parser("push", help="Upload this run's shards and state")
    push.add_argument("--repo", required=True)
    push.add_argument("--data-dir", type=Path, required=True)
    push.add_argument("--state", type=Path, default=Path("run/state.sqlite3"))
    push.add_argument("--stats", type=Path, default=Path("run/stats.json"))
    push.add_argument("--run-id", default=time.strftime("%Y%m%d-%H%M%S"))
    push.add_argument("--public", action="store_true", help="Create the repo as public if new")
    push.add_argument("--dry-run", action="store_true", help="Stage files locally, do not upload")

    args = parser.parse_args(argv)
    token = _token(args.token)

    if args.command == "pull":
        pull_state(args.repo, args.state, token)
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        staged = stage_files(
            args.data_dir, Path(tmp), args.run_id, state=args.state, stats=args.stats
        )
        if args.dry_run:
            for local, repo_path in staged:
                print(f"{repo_path}  <-  {local} ({local.stat().st_size:,} bytes)")
            return 0
        push_run(args.repo, staged, args.run_id, token, private=not args.public)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
