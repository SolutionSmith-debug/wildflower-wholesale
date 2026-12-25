"""Looks for anything private in every tracked file and every past commit.

Private words, such as real store names and prices, go one per line in `.private-terms`. Git
ignores that file, so the list itself is never published. Run it before every push.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
PATTERNS = {
    "a private key": r"-----BEGIN [A-Z ]*PRIVATE KEY",
    "a GitHub token": r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_\w{30,}",
    "an AWS key": r"\bAKIA[0-9A-Z]{16}\b",
    "an API key": r"\b(?:sk|pk|rk)[-_](?:live|test|ant)[-_]\w{12,}|\bshp(?:at|ss|ca|pa)_\w{20,}",
    "a Google key": r"\bAIza[\w-]{35}\b",
    "a saved token": r"\bgAAAAA[\w-]{60,}|\beyJ[\w-]{20,}\.eyJ[\w-]{20,}",
    "a filled-in secret": r"(?m)^\s*WF_\w*(?:SECRET|TOKEN|CLIENT_ID|TENANT)=(?!\s*(?:#|$|\$))\S+",
    "a real email address": r"[\w.+-]+@(?!(?:[\w-]+\.)*example\b|(?:[\w-]+\.)+example\b)[\w-]+\.[a-z]{2,}",
    "a private document link": r"claude\.ai/(?:artifact|code|chat|project)s?/|docs\.google\.com/\w",
    "a phone number": r"(?<![\w.-])(?:\(\d{3}\) ?|\d{3}[-.])\d{3}[-.]\d{4}(?![\w-])",
}
ALLOWED = {"noreply@anthropic.com"}
NOT_TEXT = {".woff2", ".ttf", ".png", ".jpg"}


def git(*words: str) -> bytes:
    return subprocess.run(["git", *words], cwd=ROOT, check=True, capture_output=True).stdout


def files() -> list[tuple[str, bytes]]:
    names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
    return [
        (name, (ROOT / name).read_bytes()) for name in names if name and (ROOT / name).is_file()
    ]


def history() -> list[tuple[str, bytes]]:
    """Every version of every file, and what each commit says about itself."""
    if not git("for-each-ref"):
        return []
    found = []
    for line in git("rev-list", "--all", "--objects").decode().splitlines():
        sha, _, name = line.partition(" ")
        if name and git("cat-file", "-t", sha).strip() == b"blob":
            found.append((f"{name} (commit history)", git("cat-file", "blob", sha)))
    # A commit may say which session made it. People and message text are checked.
    log = re.sub(
        rb"(?m)^\s*Claude-Session: \S+$", b"", git("log", "--all", "--format=%an <%ae>%n%B")
    )
    return [*found, ("commit messages", log)]


def problems(name: str, content: bytes, terms: list[str]) -> list[str]:
    if Path(name.split(" (")[0]).suffix in NOT_TEXT:
        return []
    text = content.decode("utf-8", "replace")
    found = [
        f"{name}: {what}: {match[:12]}…"
        for what, pattern in PATTERNS.items()
        for match in re.findall(pattern, text)
        if match not in ALLOWED and not match.endswith("users.noreply.github.com")
    ]
    lower = text.lower()
    # Never print the private word itself: this output may end up in a public log.
    return found + [
        f"{name}: private term on line {number}"
        for number, term in enumerate(terms, start=1)
        if re.search(rf"(?<!\w){re.escape(term.lower())}(?!\w)", lower)
    ]


def main() -> int:
    listed = ROOT / ".private-terms"
    terms = [line.strip() for line in listed.read_text().splitlines()] if listed.exists() else []
    terms = [term for term in terms if term and not term.startswith("#")]
    everything = files() + history()
    found = sorted(
        {line for name, content in everything for line in problems(name, content, terms)}
    )
    print(
        "\n".join(found)
        or f"Clean: {len(everything)} files and versions, {len(terms)} private terms."
    )
    if not terms:
        print("No .private-terms file here, so only secrets were looked for.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
