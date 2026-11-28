#!/usr/bin/env python3
"""Public-hygiene gate for commits and added lines since upstream base ref.

Ensures zero private hostnames, Tailscale CGNAT addresses, internal ADR refs,
local filesystem roots, non-synthetic card IDs, or organization-specific
identifiers ever enter the public repository.

Organization-specific tokens are matched via SHA-256 hex digests so the gate
itself never embeds confidential strings.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_REF = os.environ.get("HYGIENE_BASE_REF", "v0.23.5")

BLOCKED_TOKEN_SHA256 = frozenset({
    "7f454f487d0c3a02c9f79360c73f43eae07c82a5c1364922892de2376d1716bc",
    "6b9dc07ca32d0c9637b2978442bdb11e96e3329eea223f98ef1d91ea420aa0bf",
    "5cadf6e926b44b6f6ad0b5a061ec729dfbcfc066b00708cb662ed4d8065609c4",
    "a2c024cc1d084302e415bcb03f3808d77487821dea954f97ee766f909f6fff21",
    "e08c55c466d69677b2161d2bd91aae0536903e7ee3fa1d77a2626b0470d8d963",
    "4e8ff5bd7ff87fe64023989bffa734211cbe7e84488092fd621d5750e89b68c8",
    "fb6657023393c64e0af9ddeef4ca36bb5fcd7d9b7c46339d2392047b478f217e",
    "5ed259ec64f966c6f38635f83dee721d00a2f85581278cdd36ab70feca2d3b9f",
    "b196e3a127d5089bc8417173713b94151be79d6752e8042e175537591484d93b",
    "7f7d2e061b4394c913963abe66de0f513020973f2f76303fe14587cac2ecabd7",
    "4de1456cd3e4d4ed808f0848a3bbaeef7aa5a4839def1b99e3c938590695ea58",
    "216016a8050f7df7d7302341465e5746c918aeea1e49c8cab4708e5a2159f383",
    "773075bb10f009377698254d4bbdce7d96c31faa57225a70ca795936407320c0",
    "585d14ac23b8dac8cdca2af4f5651f5a9d28233d6d768061381971a1df79b3a6",
    "fad16d4ec9112e9d15215c88a747c6c80f5ed0faf0f0973b07ff716e75aa14f5",
    "ba71a45295c034bc3f25ef976e1b9d3729766d11d57ea2aeeb3105fd422eccd7",
    "cd6bd0d5fe6f666e1e619e6814bac3790765cd016395ec3484f4864f29fd0de8",
    "524c46e77845e9c136e53909ac0445504f7409b6893ac74a12bdaaa193454522",
})

ALLOWED_TASK_IDS = frozenset({
    "t_64075faf",
    "t_00000000",
    "t_00000001",
    "t_00000002",
    "t_00000003",
    "t_10000001",
    "t_10000002",
    "t_10000003",
    "t_10000004",
    "t_11223344",
    "t_12345678",
    "t_8d0f029e",
    "t_abc12345",
    "t_fb50c792",
    "t_deadbeef",
    "t_cafebabe",
})

PATTERN_CHECKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tailnet-domain", re.compile(r"[.]ts[.]net\b", re.IGNORECASE)),
    ("internal-adr-ref", re.compile(r"\bADR-\d{3,4}\b")),
    ("tailscale-cgnat-ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("windows-user-path", re.compile(r"[A-Za-z]:[\\]Users[\\]", re.IGNORECASE)),
    ("storage-root-path", re.compile(r"\bAI[-_][S]TORAGE\b", re.IGNORECASE)),
    ("srv-docker-path", re.compile(r"[/]srv[/]docker-data\b")),
)

_TASK_ID_RE = re.compile(r"\bt_[0-9a-f]{8}\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,62}")
_BIN_SUFFIX_RE = re.compile(r"\.(?:png|jpg|jpeg|gif|webp|ico|pdf|woff2?)$", re.IGNORECASE)


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scan_text(label: str, content: str, findings: list[str]) -> None:
    for name, rx in PATTERN_CHECKS:
        m = rx.search(content)
        if m:
            findings.append(f"{label}: matched {name} ({m.group(0)})")
    for m in _TASK_ID_RE.finditer(content):
        tid = m.group(0).lower()
        if tid not in ALLOWED_TASK_IDS:
            findings.append(f"{label}: non-synthetic task id ({tid})")
    seen: set[str] = set()
    for m in _TOKEN_RE.finditer(content.lower()):
        tok = m.group(0)
        if tok in seen:
            continue
        seen.add(tok)
        cands = [tok, *(p for p in tok.split(".") if len(p) >= 3)] if "." in tok else [tok]
        for cand in cands:
            digest = _sha256(cand)
            if digest in BLOCKED_TOKEN_SHA256:
                findings.append(f"{label}: matched blocked token digest ({digest[:12]}...)")


def main() -> int:
    findings: list[str] = []

    log_out = _git("log", f"{BASE_REF}..HEAD", "--format=%H %ae %B")
    if log_out:
        scan_text(f"commits({BASE_REF}..HEAD)", log_out, findings)

    diff_out = _git("diff", "-U0", BASE_REF)
    if diff_out:
        current_file = "diff"
        added_by_file: dict[str, list[str]] = {}
        for line in diff_out.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:].strip()
                continue
            if line.startswith("+") and not line.startswith("+++"):
                added_by_file.setdefault(current_file, []).append(line[1:])
        for rel, lines in added_by_file.items():
            if _BIN_SUFFIX_RE.search(rel):
                continue
            scan_text(f"{rel} (+lines)", "\n".join(lines), findings)

    untracked = [
        rel
        for rel in _git("ls-files", "--others", "--exclude-standard").splitlines()
        if rel and not _BIN_SUFFIX_RE.search(rel)
    ]
    for rel in untracked:
        full = ROOT / rel
        if full.is_file():
            scan_text(rel, full.read_text(encoding="utf-8", errors="replace"), findings)

    if findings:
        print("Public hygiene check FAILED:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"Public hygiene OK (diff against {BASE_REF} + {len(untracked)} untracked file(s) clean)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
