"""Fails if secrets or an .env file would be committed. Complements gitleaks (see README)."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[1]

PATTERNS = {
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "64-byte keypair array": re.compile(r"\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]"),
    "base58 secret key (87-88 chars)": re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{87,88}(?![1-9A-HJ-NP-Za-km-z])"),
    "openrouter/openai key": re.compile(r"sk-(?:or-)?[A-Za-z0-9_-]{20,}"),
    "github token": re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    "slack/discord webhook": re.compile(r"hooks\.slack\.com/services/T\w+|discord(?:app)?\.com/api/webhooks/\d+"),
}


def repo_files() -> list[Path]:
    """Tracked files plus untracked-but-not-ignored ones (what `git add -A` would commit)."""
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return [ROOT / p for p in out.splitlines() if (ROOT / p).is_file()]


def test_dotenv_is_ignored_and_not_committable():
    names = {p.name for p in repo_files()}
    assert ".env" not in names
    r = subprocess.run(["git", "check-ignore", ".env"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, ".env must be gitignored"


def test_env_example_has_names_only():
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, value = line.partition("=")
        assert name.isupper(), line
        assert value == "", f".env.example must not carry values: {line}"


def test_no_secret_shaped_strings_in_repo():
    hits = []
    for f in repo_files():
        if f.suffix in {".lock", ".png", ".jpg", ".ico"} or f.name == "test_repo_hygiene.py":
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for label, rx in PATTERNS.items():
            if rx.search(text):
                hits.append(f"{f.relative_to(ROOT)}: {label}")
    assert not hits, hits


def test_scripts_are_executable_in_git():
    out = subprocess.run(["git", "ls-files", "-s", "scripts"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout
    modes = {line.split()[-1]: line.split()[0] for line in out.splitlines()}
    assert modes, "no scripts tracked"
    assert all(m == "100755" for m in modes.values()), modes


def test_readme_cron_uses_bash_and_single_install_path():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    cron = [line for line in text.splitlines() if line.startswith(("55 23", "*/5"))]
    assert cron and all("bash /opt/meme-agents-paper/scripts/" in line and "$HOME/" in line for line in cron)
    import re
    assert not re.search(r"/opt/meme-agents(?!-paper)", text)
