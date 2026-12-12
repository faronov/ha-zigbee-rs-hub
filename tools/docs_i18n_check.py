#!/usr/bin/env python3
"""Check the English/Russian documentation pairs (docs/TRANSLATING.md).

Every in-scope `X.md` has a Russian `X.ru.md` next to it and the other way
round (except the paths in docs/i18n-exclude.txt), both start with the
language switch line, `X.ru.md` names the hash of the English file it was
translated from, and the relative links and same-file anchors of both resolve.

Errors fail (exit status 1). A translation whose recorded hash differs from
the current English file is stale: a warning (`::warning::` in GitHub
Actions), not a failure. `--hash FILE` prints the source line for a
translation of FILE. Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_FILE = ROOT / "docs" / "i18n-exclude.txt"
RU_SUFFIX = ".ru.md"
SOURCE_LINE = re.compile(r"^<!-- source: (?P<file>\S+) sha256:(?P<hash>[0-9a-f]{12}) -->$")
LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE = re.compile(r"`+[^`]*`+")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def short_hash(path: Path) -> str:
    """The first 12 hex digits of the file's SHA-256."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def en_header(path: Path) -> str:
    """The switch line an English file starts with."""
    return f"**English** | [Русский]({path.name[: -len('.md')]}{RU_SUFFIX})"


def ru_header(en_path: Path) -> str:
    """The switch line a Russian file starts with."""
    return f"[English]({en_path.name}) | **Русский**"


def source_line(en_path: Path) -> str:
    """The second line of a Russian file: the English file and its hash."""
    return f"<!-- source: {en_path.name} sha256:{short_hash(en_path)} -->"


def markdown_files() -> list[Path]:
    """The Markdown files of the repository, tracked or new, not ignored."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        names = out.splitlines()
    except (OSError, subprocess.CalledProcessError):
        names = [
            str(p.relative_to(ROOT))
            for p in ROOT.rglob("*.md")
            if not any(part.startswith(".") for part in p.relative_to(ROOT).parts)
        ]
    return sorted({ROOT / n for n in names if (ROOT / n).is_file()})


def excluded_patterns() -> list[str]:
    """Paths (globs, relative to the repository) that need no translation."""
    if not EXCLUDE_FILE.is_file():
        return []
    lines = EXCLUDE_FILE.read_text(encoding="utf-8").splitlines()
    return [s for line in lines if (s := line.split("#", 1)[0].strip())]


def is_excluded(path: Path, patterns: list[str]) -> bool:
    """Whether the path matches docs/i18n-exclude.txt."""
    rel = path.relative_to(ROOT).as_posix()
    return any(fnmatch.fnmatch(rel, p) for p in patterns)


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = text.replace("`", "").replace("*", "").strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def scan(path: Path) -> tuple[list[tuple[int, str]], set[str]]:
    """The file's link targets (line, target) outside code, and its anchors."""
    links: list[tuple[int, str]] = []
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    in_fence = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if heading := HEADING.match(line):
            base = slug(heading.group(2))
            count = seen.get(base, 0)
            seen[base] = count + 1
            anchors.add(base if count == 0 else f"{base}-{count}")
        links.extend((number, m.group(1)) for m in LINK.finditer(INLINE_CODE.sub("", line)))
    return links, anchors


def check_links(path: Path, errors: list[str]) -> None:
    """Relative links point at existing files; `#anchor` links at headings of the file."""
    links, anchors = scan(path)
    rel = path.relative_to(ROOT)
    for number, target in links:
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
            continue  # http:, https:, mailto: …
        file_part, _, anchor = target.partition("#")
        if not file_part:
            if unquote(anchor).lower() not in anchors:
                errors.append(f"{rel}:{number}: no heading for the anchor #{anchor}")
            continue
        dest = (path.parent / unquote(file_part.split("?", 1)[0])).resolve()
        if not dest.exists():
            errors.append(f"{rel}:{number}: broken link {target}")


def first_lines(path: Path, count: int) -> list[str]:
    """The first `count` lines of the file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [*lines[:count], *([""] * (count - len(lines)))]


def check(errors: list[str], warnings: list[str]) -> int:
    """Check every pair; returns the number of files checked."""
    patterns = excluded_patterns()
    files = [p for p in markdown_files() if not is_excluded(p, patterns)]
    for path in files:
        rel = path.relative_to(ROOT)
        if path.name.endswith(RU_SUFFIX):
            en_path = path.with_name(path.name[: -len(RU_SUFFIX)] + ".md")
            if not en_path.is_file():
                errors.append(f"{rel}: no English {en_path.relative_to(ROOT)}")
                check_links(path, errors)
                continue
            head, source = first_lines(path, 2)
            if head.strip() != ru_header(en_path):
                errors.append(f"{rel}:1: expected the switch line {ru_header(en_path)!r}")
            match = SOURCE_LINE.match(source.strip())
            if not match or match["file"] != en_path.name:
                errors.append(f"{rel}:2: expected {source_line(en_path)!r}")
            elif match["hash"] != short_hash(en_path):
                warnings.append(
                    f"{rel} is stale: translated from {en_path.name} sha256:{match['hash']}, "
                    f"now sha256:{short_hash(en_path)}"
                )
        else:
            ru_path = path.with_name(path.name[: -len(".md")] + RU_SUFFIX)
            if not ru_path.is_file():
                errors.append(
                    f"{rel}: no Russian translation {ru_path.relative_to(ROOT)} "
                    "(or list the file in docs/i18n-exclude.txt)"
                )
            head = first_lines(path, 1)[0]
            if head.strip() != en_header(path):
                errors.append(f"{rel}:1: expected the switch line {en_header(path)!r}")
        check_links(path, errors)
    return len(files)


def main() -> int:
    """Run the check, or print a source line with --hash."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hash", metavar="FILE", help="print the source line for FILE.ru.md")
    args = parser.parse_args()
    if args.hash:
        print(source_line(Path(args.hash).resolve()))
        return 0
    errors: list[str] = []
    warnings: list[str] = []
    checked = check(errors, warnings)
    for warning in warnings:
        print(f"::warning::{warning}")
    for error in errors:
        print(f"::error::{error}")
    print(f"docs i18n: {checked} files, {len(errors)} errors, {len(warnings)} stale translations")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
