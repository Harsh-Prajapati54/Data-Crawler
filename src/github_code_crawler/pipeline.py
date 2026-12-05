from __future__ import annotations

import hashlib
import json
import os
import tarfile
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from .code_processing import RejectedCode, process_code
from .config import AppConfig
from .dataset import (
    append_jsonl_batch,
    jsonl_record_size_bytes,
    reset_outputs,
    total_dataset_size_bytes,
)
from .github_client import GitHubAPIError, GitHubClient
from .repository import repo_identity, repository_passes_filters
from .sampler import sample_repositories
from .security import scan_for_secrets
from .state import CrawlState


QUALITY_REASONS = (
    "syntax_error",
    "tokenization_error",
    "generated_code",
    "high_line_repetition",
    "too_few_tokens",
    "long_line",
    "high_avg_line_length",
    "low_alphanum_fraction",
)

# A file inside a downloaded archive: (path relative to repo root, size, reader).
ArchiveFile = tuple[str, int, Callable[[], bytes]]


class _StopRepository(Exception):
    """Internal signal: stop processing the current repository."""


class CrawlerPipeline:
    def __init__(self, config: AppConfig, logger, client: GitHubClient):
        self.config = config
        self.logger = logger
        self.client = client
        self.current_dataset_bytes = 0
        minutes = config.runtime.max_runtime_minutes
        self.deadline = time.monotonic() + minutes * 60 if minutes > 0 else None
        self.stats: dict[str, Any] = {
            "queries": 0,
            "queries_failed": 0,
            "candidate_results": 0,
            "unique_candidates": 0,
            "repositories_found": 0,
            "repositories_accepted": 0,
            "repositories_rejected": 0,
            "repositories_selected": 0,
            "repositories_skipped_previously_crawled": 0,
            "repositories_crawled": 0,
            "repositories_failed": 0,
            "files_found": 0,
            "files_attempted": 0,
            "files_accepted": 0,
            "rejected_cleaning": 0,
            "rejected_quality": 0,
            "rejected_security": 0,
            "rejected_exact_duplicate": 0,
            "rejected_structural_duplicate": 0,
            "skipped_large_file": 0,
            "errors": 0,
            "dataset_size_bytes": 0,
            "storage_limit_reached": False,
            "time_budget_reached": False,
        }

    # ------------------------------------------------------------------
    # Limits
    # ------------------------------------------------------------------

    def _time_up(self) -> bool:
        if self.deadline is None or time.monotonic() < self.deadline:
            return False
        if not self.stats["time_budget_reached"]:
            self.stats["time_budget_reached"] = True
            self.logger.info(
                "Reached max_runtime_minutes=%s; stopping cleanly",
                self.config.runtime.max_runtime_minutes,
            )
        return True

    def _record_limit_reached(self) -> bool:
        limit = self.config.runtime.max_output_records
        return limit > 0 and self.stats["files_accepted"] >= limit

    def _should_stop(self) -> bool:
        return (
            self.stats["storage_limit_reached"]
            or self._record_limit_reached()
            or self._time_up()
        )

    # ------------------------------------------------------------------
    # File discovery
    # ------------------------------------------------------------------

    def _ignored_path(self, path: str) -> bool:
        ignored = self.config.file_filter.ignore_directories
        parts = {part.lower() for part in Path(path).parts[:-1]}
        return bool(parts & ignored)

    def _wanted_path(self, path: str) -> bool:
        if self._ignored_path(path):
            return False
        return any(path.lower().endswith(ext) for ext in self.config.file_filter.extensions)

    def _eligible_files(self, tree: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            item
            for item in tree.get("tree", [])
            if item.get("type") == "blob" and self._wanted_path(item.get("path", ""))
        ]

    def _get_tree_entries(self, repo: dict[str, Any]) -> dict[str, Any]:
        owner = repo["owner"]["login"]
        name = repo["name"]
        branch = repo["default_branch"]
        tree = self.client.get_tree(owner, name, branch, recursive=True)
        if not tree.get("truncated"):
            return tree

        self.logger.warning(
            "Tree truncated for %s; falling back to subtree walk",
            repo_identity(repo),
        )
        root = self.client.get_tree(owner, name, branch, recursive=False)
        entries: list[dict[str, Any]] = []
        queue = [(item, "") for item in root.get("tree", [])]

        while queue:
            item, prefix = queue.pop()
            path = f"{prefix}{item['path']}"
            if item.get("type") == "blob":
                entries.append({**item, "path": path})
                continue
            if item.get("type") == "tree":
                subtree = self.client.get_tree(owner, name, item["sha"], recursive=False)
                queue.extend((child, f"{path}/") for child in subtree.get("tree", []))

        return {"sha": root.get("sha"), "tree": entries, "truncated": False}

    def _archive_commit_sha(self, archive_path: str) -> str:
        """Read the commit SHA from the archive's ``owner-repo-<sha>/`` root folder.

        This saves one API call per repository compared with asking
        /commits/{branch} first.
        """
        if self.config.github.archive_format == "zip":
            with zipfile.ZipFile(archive_path, "r") as archive:
                names = archive.namelist()
                first = names[0] if names else ""
        else:
            with tarfile.open(archive_path, "r:*") as archive:
                member = archive.next()
                first = member.name if member else ""
        root = first.split("/", 1)[0]
        return root.rsplit("-", 1)[-1] if "-" in root else ""

    def _iter_archive_files(self, archive_path: str) -> Iterator[ArchiveFile]:
        """Yield wanted source files from a GitHub zipball/tarball.

        GitHub archives contain one top-level ``owner-repo-sha/`` directory,
        which is stripped so paths match the repository layout.
        """
        if self.config.github.archive_format == "zip":
            with zipfile.ZipFile(archive_path, "r") as archive:
                for entry in archive.infolist():
                    if entry.is_dir():
                        continue
                    parts = entry.filename.split("/", 1)
                    if len(parts) < 2 or not self._wanted_path(parts[1]):
                        continue
                    yield parts[1], entry.file_size, (lambda e=entry: archive.read(e))
        else:
            with tarfile.open(archive_path, "r:*") as archive:
                for member in archive:
                    if not member.isfile():
                        continue
                    parts = member.name.split("/", 1)
                    if len(parts) < 2 or not self._wanted_path(parts[1]):
                        continue

                    def _read(m=member) -> bytes:
                        handle = archive.extractfile(m)
                        return handle.read() if handle else b""

                    yield parts[1], member.size, _read

    # ------------------------------------------------------------------
    # Dataset helpers
    # ------------------------------------------------------------------

    def _split(self, repository: str) -> str:
        ratio = self.config.output.validation_ratio
        if ratio <= 0:
            return "train"

        digest = hashlib.sha256(
            f"{self.config.output.split_seed}:{repository}".encode("utf-8")
        ).hexdigest()
        bucket = int(digest[:8], 16) / 0xFFFFFFFF
        return "validation" if bucket < ratio else "train"

    def _record_row(self, processed, metadata: dict[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {"text": processed.code}
        if self.config.output.include_metadata_in_dataset:
            row["metadata"] = metadata
        return row

    # ------------------------------------------------------------------
    # Repository discovery
    # ------------------------------------------------------------------

    def _discover_candidates(self, state: CrawlState) -> dict[str, dict[str, Any]]:
        total_results = 0

        for query in self.config.github.queries:
            if self._time_up():
                break

            next_page, exhausted = state.get_query_progress(query.name, query.query)
            if exhausted:
                self.logger.info("Query '%s' is exhausted; skipping further discovery", query.name)
                continue

            self.logger.info(
                "Discovering query '%s' from page %d: %s",
                query.name,
                next_page,
                query.query,
            )
            try:
                results, new_next_page, query_exhausted = self.client.search_repositories(
                    query.query,
                    self.config.github.max_repositories,
                    start_page=next_page,
                    max_pages=self.config.github.max_pages_per_query,
                )
            except GitHubAPIError as exc:
                # One bad/rate-limited query must not abort the whole run.
                self.stats["queries_failed"] += 1
                self.logger.error("Search failed for query '%s': %s", query.name, exc)
                continue

            total_results += len(results)

            for repo in results:
                name = repo_identity(repo)
                if not name:
                    continue

                accepted, reason = repository_passes_filters(repo, self.config.repository_filter)
                if not accepted:
                    self.stats["repositories_rejected"] += 1
                    self.logger.debug("Repository rejected: %s (%s)", name, reason)
                    continue

                self.stats["repositories_accepted"] += 1
                state.upsert_candidate(
                    name,
                    int(repo.get("stargazers_count", 0)),
                    (repo.get("license") or {}).get("spdx_id"),
                    repo=repo,
                    query_name=query.name,
                )

            state.set_query_progress(query.name, query.query, new_next_page, query_exhausted)

        candidates = state.get_unfinished_candidates()
        self.stats["queries"] = len(self.config.github.queries)
        self.stats["candidate_results"] = total_results
        self.stats["unique_candidates"] = len(candidates)
        self.stats["repositories_found"] = total_results
        return candidates

    # ------------------------------------------------------------------
    # Per-file processing
    # ------------------------------------------------------------------

    def _process_file_content(
        self,
        state: CrawlState,
        repo: dict[str, Any],
        file_path: str,
        file_size: int,
        code: str,
        commit_sha: str,
        file_sha: str | None,
        batch_train: list,
        batch_val: list,
        batch_meta: list,
    ) -> str:
        repository = repo_identity(repo)

        try:
            processed = process_code(
                code,
                self.config.file_filter,
                self.config.quality,
                self.config.privacy,
            )
        except RejectedCode as exc:
            if exc.reason.startswith(QUALITY_REASONS):
                self.stats["rejected_quality"] += 1
            else:
                self.stats["rejected_cleaning"] += 1
            self.logger.debug("Rejected %s:%s (%s)", repository, file_path, exc.reason)
            return "rejected_quality"

        if self.config.security.enabled:
            findings = scan_for_secrets(processed.code)
            if findings:
                self.stats["rejected_security"] += 1
                types = sorted({finding["type"] for finding in findings})
                self.logger.warning(
                    "Security findings in %s:%s (%d finding(s): %s)",
                    repository,
                    file_path,
                    len(findings),
                    ", ".join(types),
                )
                if self.config.security.reject_on_detection:
                    return "rejected_security"

        if self.config.deduplication.exact and state.has_code_hash("exact", processed.exact_hash):
            self.stats["rejected_exact_duplicate"] += 1
            self.logger.debug("Exact duplicate skipped: %s:%s", repository, file_path)
            return "rejected_exact_duplicate"

        if self.config.deduplication.structural and state.has_code_hash(
            "structural", processed.structural_hash
        ):
            self.stats["rejected_structural_duplicate"] += 1
            self.logger.debug("Structural duplicate skipped: %s:%s", repository, file_path)
            return "rejected_structural_duplicate"

        split = self._split(repository)
        owner = repo["owner"]["login"]
        name = repo["name"]
        ref = commit_sha or repo["default_branch"]
        metadata = {
            "repository": repo["full_name"],
            "file_path": file_path,
            "branch": repo["default_branch"],
            "commit_sha": commit_sha,
            "file_sha": file_sha,
            "license": (repo.get("license") or {}).get("spdx_id"),
            "stars": repo.get("stargazers_count", 0),
            "source_url": f"https://github.com/{owner}/{name}/blob/{ref}/{file_path}",
            "exact_hash": processed.exact_hash,
            "structural_hash": processed.structural_hash,
            "size_bytes": file_size,
            "characters": len(processed.code),
            "non_empty_lines": processed.non_empty_lines,
            "tokens": processed.token_count,
            "split": split,
        }

        dataset_record = self._record_row(processed, metadata)

        max_dataset_size_bytes = self.config.output.max_dataset_size_bytes
        incoming_bytes = jsonl_record_size_bytes(dataset_record)
        if (
            max_dataset_size_bytes > 0
            and self.current_dataset_bytes + incoming_bytes > max_dataset_size_bytes
        ):
            self.logger.info(
                "Reached max_dataset_size_bytes=%d (current=%d bytes, next=%d bytes); stopping",
                max_dataset_size_bytes,
                self.current_dataset_bytes,
                incoming_bytes,
            )
            return "storage_limit"

        self.current_dataset_bytes += incoming_bytes
        (batch_val if split == "validation" else batch_train).append(dataset_record)
        batch_meta.append(metadata)

        state.remember_code_hash("exact", processed.exact_hash, repository, file_path, split)
        if self.config.deduplication.structural:
            state.remember_code_hash(
                "structural", processed.structural_hash, repository, file_path, split
            )

        self.stats["files_accepted"] += 1
        return "accepted"

    def _handle_file(
        self,
        state: CrawlState,
        repo: dict[str, Any],
        file_path: str,
        file_size: int,
        read: Callable[[], bytes],
        commit_sha: str,
        file_sha: str | None,
        batches: tuple[list, list, list],
    ) -> None:
        """Process one file; raise _StopRepository when a global limit is hit."""
        if self._should_stop():
            raise _StopRepository

        self.stats["files_attempted"] += 1

        # Check size before reading so huge files are never loaded into memory.
        if file_size > self.config.file_filter.max_file_size_bytes:
            self.stats["skipped_large_file"] += 1
            self.logger.debug(
                "Skipped large file %s:%s (%d bytes)", repo_identity(repo), file_path, file_size
            )
            return

        code = read().decode("utf-8", errors="replace")
        result = self._process_file_content(
            state, repo, file_path, file_size, code, commit_sha, file_sha, *batches
        )
        self.logger.debug("File result %s:%s -> %s", repo_identity(repo), file_path, result)
        if result == "storage_limit":
            self.stats["storage_limit_reached"] = True
            raise _StopRepository

    # ------------------------------------------------------------------
    # Per-repository processing
    # ------------------------------------------------------------------

    def _crawl_repository(self, state: CrawlState, repo: dict[str, Any]) -> bool:
        """Crawl one repository. Returns True if every eligible file was visited."""
        batches: tuple[list, list, list] = ([], [], [])
        owner = repo["owner"]["login"]
        name = repo["name"]
        branch = repo["default_branch"]
        limit = self.config.runtime.max_files_per_repository
        complete = True

        try:
            if self.config.github.download_method == "archive":
                archive_path = self.client.download_archive(
                    owner, name, branch, self.config.github.archive_format
                )
                try:
                    commit_sha = self._archive_commit_sha(archive_path)
                    # Files must be read while the archive is open, so iterate lazily.
                    with closing(self._iter_archive_files(archive_path)) as files:
                        for index, (file_path, file_size, read) in enumerate(files):
                            if limit > 0 and index >= limit:
                                break
                            self.stats["files_found"] += 1
                            self._handle_file(
                                state, repo, file_path, file_size, read, commit_sha, None, batches
                            )
                finally:
                    if os.path.exists(archive_path):
                        os.remove(archive_path)
            else:
                tree = self._get_tree_entries(repo)
                commit_sha = tree.get("sha", "") or ""
                files = self._eligible_files(tree)
                self.stats["files_found"] += len(files)
                for info in files[:limit] if limit > 0 else files:
                    self._handle_file(
                        state,
                        repo,
                        info["path"],
                        int(info.get("size", 0) or 0),
                        lambda sha=info["sha"]: self.client.get_blob(owner, name, sha),
                        commit_sha,
                        info.get("sha"),
                        batches,
                    )
        except _StopRepository:
            complete = False

        # Write dataset rows first, then commit the dedup hashes that refer to them.
        train, validation, meta = batches
        append_jsonl_batch(self.config.output.train_file, train)
        append_jsonl_batch(self.config.output.validation_file, validation)
        append_jsonl_batch(self.config.output.metadata_file, meta)
        state.commit()
        return complete

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _write_stats(self, state: CrawlState) -> None:
        self.stats["state"] = state.counts()
        self.stats["dataset_size_bytes"] = total_dataset_size_bytes(
            self.config.output.train_file,
            self.config.output.validation_file,
        )
        (self.config.runtime.work_dir / "stats.json").write_text(
            json.dumps(self.stats, indent=2),
            encoding="utf-8",
        )

    def run(self) -> dict[str, Any]:
        self.config.runtime.work_dir.mkdir(parents=True, exist_ok=True)

        state = CrawlState(self.config.output.state_file)
        try:
            recovered = state.recover_in_progress()
            if recovered:
                self.logger.info("Recovered %d interrupted repositories", recovered)

            if self.config.output.mode == "overwrite":
                reset_outputs(
                    self.config.output.train_file,
                    self.config.output.validation_file,
                    self.config.output.metadata_file,
                )
                state.reset()
                self.logger.info("Output mode=overwrite; dataset and crawl state reset")

            self.current_dataset_bytes = total_dataset_size_bytes(
                self.config.output.train_file,
                self.config.output.validation_file,
            )
            max_bytes = self.config.output.max_dataset_size_bytes
            if max_bytes > 0 and self.current_dataset_bytes >= max_bytes:
                self.stats["storage_limit_reached"] = True
                self.logger.info(
                    "Dataset storage limit already reached: %d / %d bytes; stopping",
                    self.current_dataset_bytes,
                    max_bytes,
                )
                self._write_stats(state)
                return self.stats

            candidates = self._discover_candidates(state)
            self.logger.info("Candidate pool: %d unique repositories after filters", len(candidates))

            selected, skipped = sample_repositories(
                candidates,
                self.config.github.queries,
                self.config.sampling,
                state,
                self.logger,
            )
            self.stats["repositories_selected"] = len(selected)
            self.stats["repositories_skipped_previously_crawled"] = skipped

            for item in selected:
                if self._should_stop():
                    break

                repo = item["repo"]
                repository = repo_identity(repo)
                state.mark_selected(repository)
                self.logger.info(
                    "Selected repository %s (stars=%d, queries=%s)",
                    repository,
                    int(repo.get("stargazers_count", 0)),
                    ",".join(sorted(item["query_names"])),
                )

                try:
                    complete = self._crawl_repository(state, repo)
                except Exception as exc:
                    # Discard dedup hashes of rows that were never written, otherwise
                    # those files would be treated as duplicates forever.
                    state.rollback()
                    self.stats["errors"] += 1
                    self.stats["repositories_failed"] += 1
                    state.mark_failed(repository, str(exc))
                    self.logger.exception("Repository failed: %s: %s", repository, exc)
                    if not self.config.runtime.continue_on_repository_error:
                        raise
                    continue

                if complete:
                    state.mark_crawled(repository)
                    self.stats["repositories_crawled"] += 1
                else:
                    # Partially processed (a limit was hit). Leave it for a later run;
                    # already-written files are skipped by hash deduplication.
                    state.mark_new(repository)

            if self._record_limit_reached():
                self.logger.info(
                    "Reached max_output_records=%d", self.config.runtime.max_output_records
                )

            self._write_stats(state)
            self.logger.info("Crawl complete: %s", json.dumps(self.stats, sort_keys=True))
            return self.stats
        finally:
            state.close()
