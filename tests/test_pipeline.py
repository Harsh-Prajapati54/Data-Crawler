import json
import logging
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from github_code_crawler.config import SearchQueryConfig, apply_overrides, load_config
from github_code_crawler.github_client import GitHubAPIError
from github_code_crawler.pipeline import CrawlerPipeline
from github_code_crawler.state import CrawlState

ROOT = Path(__file__).resolve().parents[1]

GOOD_FILE = '''"""Small utility module."""


def add(a, b):
    """Return the sum of two numbers."""
    return a + b


def multiply(a, b):
    """Return the product of two numbers."""
    result = 0
    for _ in range(b):
        result = add(result, a)
    return result
'''

OTHER_FILE = '''import os


def list_python_files(root):
    found = []
    for directory, _, names in os.walk(root):
        for name in names:
            if name.endswith(".py"):
                found.append(os.path.join(directory, name))
    return sorted(found)
'''

AUTHOR_FILE = '''# Author: Jane Doe <jane.doe@somewhere.io>


def greet(name, punctuation="!"):
    message = "Hello, " + name + punctuation
    print(message)
    return message


def farewell(name):
    return greet(name, punctuation=". Goodbye!")
'''


def make_repo(name: str, stars: int = 500) -> dict:
    return {
        "full_name": f"owner/{name}",
        "name": name,
        "owner": {"login": "owner"},
        "default_branch": "main",
        "stargazers_count": stars,
        "license": {"spdx_id": "MIT"},
        "fork": False,
        "archived": False,
        "size": 100,
    }


class FakeClient:
    def __init__(self, tmp: Path, repos: dict[str, dict[str, str]]):
        self.tmp = tmp
        self.repos = repos
        self.downloads = 0

    def search_repositories(self, query, max_repositories, *, start_page=1, max_pages=None):
        if start_page > 1:
            return [], start_page, True
        return [make_repo(name) for name in self.repos], 2, True

    def download_archive(self, owner, repo, ref, format_name="zip"):
        self.downloads += 1
        path = self.tmp / f"{repo}-{self.downloads}.zip"
        assert ref == "main", "archives are requested by branch"
        root = f"{owner}-{repo}-abc1234"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{root}/", "")
            for file_path, content in self.repos[repo].items():
                archive.writestr(f"{root}/{file_path}", content)
        return str(path)


@pytest.fixture
def config(tmp_path: Path):
    cfg = load_config(ROOT / "config.yaml")
    cfg = apply_overrides(cfg, output_dir=tmp_path / "out")
    return replace(
        cfg,
        github=replace(cfg.github, queries=(SearchQueryConfig("test", "language:python", 1.0),)),
        security=replace(cfg.security, enabled=False),
        output=replace(cfg.output, validation_ratio=0.0, state_file=tmp_path / "state.sqlite3"),
        runtime=replace(cfg.runtime, work_dir=tmp_path / "run"),
    )


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def logger():
    return logging.getLogger("test")


def test_end_to_end_archive_crawl_and_cross_run_dedup(config, tmp_path: Path):
    repos = {
        "alpha": {
            "pkg/util.py": GOOD_FILE,
            "pkg/author.py": AUTHOR_FILE,
            "README.md": "# not python",
            "venv/lib/ignored.py": OTHER_FILE,
        },
        "beta": {"walk.py": OTHER_FILE, "copy_of_util.py": GOOD_FILE},
    }
    client = FakeClient(tmp_path, repos)
    stats = CrawlerPipeline(config, logger(), client).run()

    rows = read_jsonl(config.output.train_file)
    texts = [row["text"] for row in rows]
    assert stats["files_accepted"] == 3  # util, author, walk; copy_of_util is a duplicate
    assert stats["rejected_exact_duplicate"] == 1
    assert stats["repositories_crawled"] == 2
    assert any("<EMAIL>" in t for t in texts)
    assert not any("jane.doe@somewhere.io" in t for t in texts)

    manifest = read_jsonl(config.output.metadata_file)
    assert {m["file_path"] for m in manifest} == {"pkg/util.py", "pkg/author.py", "walk.py"}
    assert all(m["commit_sha"] == "abc1234" for m in manifest)
    assert manifest[0]["source_url"].startswith("https://github.com/owner/alpha/blob/abc1234/")
    assert not list(tmp_path.glob("*.zip")), "temporary archives must be deleted"

    # Second run into a fresh shard directory: nothing new is crawled.
    config2 = apply_overrides(config, output_dir=tmp_path / "out2")
    client2 = FakeClient(tmp_path, repos)
    stats2 = CrawlerPipeline(config2, logger(), client2).run()
    assert stats2["files_accepted"] == 0
    assert stats2["repositories_selected"] == 0
    assert client2.downloads == 0, "already crawled repositories must not be downloaded again"


def test_failed_repository_does_not_poison_dedup_state(config, tmp_path: Path):
    class FailingClient(FakeClient):
        def download_archive(self, owner, repo, ref, format_name="zip"):
            path = super().download_archive(owner, repo, ref, format_name)
            # A valid file first, then an entry that makes processing blow up.
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr(f"{owner}-{repo}-abc1234/zz.py", "x")
            return path

    repos = {"alpha": {"a.py": GOOD_FILE}}
    client = FailingClient(tmp_path, repos)
    pipeline = CrawlerPipeline(config, logger(), client)

    original = pipeline._process_file_content

    def explode(state, repo, file_path, *args):
        if file_path == "zz.py":
            raise GitHubAPIError("simulated failure")
        return original(state, repo, file_path, *args)

    pipeline._process_file_content = explode
    stats = pipeline.run()
    assert stats["repositories_failed"] == 1
    assert read_jsonl(config.output.train_file) == []

    state = CrawlState(config.output.state_file)
    try:
        assert state.counts()["exact_hashes"] == 0, "hash of unwritten file must be rolled back"
    finally:
        state.close()

    # Retry succeeds and the file is accepted (not treated as a duplicate).
    stats = CrawlerPipeline(config, logger(), FakeClient(tmp_path, repos)).run()
    assert stats["files_accepted"] == 1


def test_time_budget_stops_cleanly(config, tmp_path: Path):
    config = apply_overrides(config, max_runtime_minutes=0.0001)
    pipeline = CrawlerPipeline(config, logger(), FakeClient(tmp_path, {"alpha": {"a.py": GOOD_FILE}}))
    pipeline.deadline = 0  # already expired
    stats = pipeline.run()
    assert stats["time_budget_reached"] is True
    assert stats["files_accepted"] == 0
    assert (config.runtime.work_dir / "stats.json").exists()


def test_apply_overrides_keeps_file_names(tmp_path: Path):
    cfg = apply_overrides(load_config(ROOT / "config.yaml"), output_dir=tmp_path, max_runtime_minutes=5)
    assert cfg.output.train_file == tmp_path / "train.jsonl"
    assert cfg.output.validation_file == tmp_path / "validation.jsonl"
    assert cfg.output.metadata_file == tmp_path / "manifest.jsonl"
    assert cfg.runtime.max_runtime_minutes == 5
