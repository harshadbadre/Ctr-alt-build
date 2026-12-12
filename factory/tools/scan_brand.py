#!/usr/bin/env python3
"""
scan_brand - fail if the forbidden organisation name appears anywhere in the public factory repository.

Buildathon rule: the public repo must not contain the organisation name (or the client name) in any
form or case - repo name/description, README, INSTRUCTION.md, code, comments, config, prompts, file
names, commit messages, git author/committer names and emails. Git keeps history, so deleting it later
is too late: scan BEFORE the first push.

The patterns below are written so they do not match this file itself.
    python factory/tools/scan_brand.py                # scan the working tree + git history
    python factory/tools/scan_brand.py --extra NAME   # also forbid another name (e.g. the client)
Exit code 0 = clean, 1 = found.

`workspace/` (runtime data: the target application and run state) is not part of the published
factory and is skipped; make sure it is git-ignored. Absolute paths that contain the user name leak
the same way, so a second, softer pattern reports them as warnings.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BRAND = re.compile("cod[i]tas", re.I)
SECRET = re.compile(r"\b(llm_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{20,}|AQ\.[A-Za-z0-9_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|ft_[A-Za-z0-9]{24,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
PATH_LEAK = re.compile(r"cod[i]ta(?!s)", re.I)  # e.g. a Windows user-profile folder in an absolute path
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "workspace"}
RUNTIME_DIRS = ("factory/jobs", "factory/knowledge", "factory/github", "factory/board.json")  # job state holds absolute paths: keep git-ignored


def files(root: Path):
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts) or not p.is_file():
            continue
        if rel.as_posix().startswith(RUNTIME_DIRS):  # job artifacts/state (git-ignored runtime data)
            continue
        yield p, rel.as_posix()


def scan_tree(root: Path, patterns: list[re.Pattern], warn: re.Pattern) -> tuple[list[str], list[str]]:
    hits, warns = [], []
    for p, rel in files(root):
        if any(x.search(rel) for x in patterns):
            hits.append(f"{rel}: forbidden name in the FILE NAME")
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary
        for n, line in enumerate(text.splitlines(), 1):
            if any(x.search(line) for x in patterns):
                hits.append(f"{rel}:{n}: {line.strip()[:120]}")
            elif SECRET.search(line) and not rel.startswith("factory/tests/"):  # tests use fake keys on purpose
                hits.append(f"{rel}:{n}: looks like an API token/secret (never commit it)")
            elif warn.search(line) and not rel.startswith(RUNTIME_DIRS):
                warns.append(f"{rel}:{n}: possible user-name leak in a path: {line.strip()[:100]}")
    return hits, warns


def scan_history(root: Path, patterns: list[re.Pattern]) -> list[str]:
    if not (root / ".git").exists():
        return []
    r = subprocess.run(["git", "-C", str(root), "log", "--all", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = []
    for rec in r.stdout.split("\x1e"):
        parts = rec.strip().split("\x1f")
        if len(parts) >= 6 and any(x.search(" ".join(parts[1:])) for x in patterns):
            out.append(f"commit {parts[0][:10]}: forbidden name in author/committer/message")
    names = subprocess.run(["git", "-C", str(root), "log", "--all", "--name-only", "--format="],
                           capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    out += [f"history file name: {n}" for n in set(names.splitlines()) if any(x.search(n) for x in patterns)]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--extra", action="append", default=[], help="another name to forbid (e.g. the client name)")
    a = ap.parse_args(argv)
    patterns = [BRAND] + [re.compile(re.escape(x), re.I) for x in a.extra if x.strip()]
    root = Path(a.root)
    hits, warns = scan_tree(root, patterns, PATH_LEAK)
    hits += scan_history(root, patterns)
    for w in warns[:20]:
        print("warning:", w)
    for h in hits[:50]:
        print("FOUND:", h)
    print(f"{len(hits)} forbidden occurrence(s), {len(warns)} warning(s)")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
