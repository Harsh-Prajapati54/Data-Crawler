"""Export dataset JSONL (plain or .gz) to a single plain-text corpus file.

Each source file is followed by a separator token, which is convenient for
training a tokenizer or a small model directly on raw text:

    python -m github_code_crawler.json_to_txt data/train.jsonl data/code.txt
    python -m github_code_crawler.json_to_txt "shards/*.jsonl.gz" data/code.txt
"""

from __future__ import annotations

import argparse
import glob
import gzip
import json
import sys
from collections.abc import Iterable
from pathlib import Path

FILE_END = "<|file_end|>"


def _open_text(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open("r", encoding="utf-8")


def export_txt(inputs: Iterable[Path], output: Path, separator: str = FILE_END) -> int:
    """Write the ``text`` field of every record to ``output``. Returns records written."""
    output.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with output.open("w", encoding="utf-8") as out:
        for path in inputs:
            with _open_text(path) as handle:
                for line_number, line in enumerate(handle, start=1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        code = json.loads(line).get("text", "")
                    except json.JSONDecodeError:
                        print(f"Skipping invalid JSON at {path}:{line_number}", file=sys.stderr)
                        continue
                    if code:
                        out.write(f"{code}\n{separator}\n\n")
                        written += 1
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", help="JSONL / JSONL.GZ files or glob patterns")
    parser.add_argument("output", help="Output .txt file")
    parser.add_argument("--separator", default=FILE_END, help=f"Default: {FILE_END}")
    args = parser.parse_args(argv)

    paths: list[Path] = []
    for pattern in args.inputs:
        matches = sorted(glob.glob(pattern))
        paths.extend(Path(m) for m in (matches or [pattern]))

    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        print(f"Input not found: {', '.join(missing)}", file=sys.stderr)
        return 2

    count = export_txt(paths, Path(args.output), args.separator)
    print(f"Exported {count} records to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
