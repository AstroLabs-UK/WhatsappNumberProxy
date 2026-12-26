"""Opt-in GitHub update check and host-side apply helpers.

Never runs an automatic apply inside the relay process. Checking is safe;
applying is only for the Docker host (or a writable checkout) with an
explicit APPLY_UPDATE=1 environment variable.

Preserves config.json, .env, data/, pairing and session volumes.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_REPO = "AstroLabs-UK/WhatsappNumberProxy"
DEFAULT_BRANCH = "main"
DEFAULT_API = "https://api.github.com"
USER_AGENT = "WhatsAppNumberProxy-update-check/1.0"


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    })
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as res:
        return json.loads(res.read().decode())


def remote_head(repo=None, branch=None):
    """Return {sha, html_url, date, message} for the branch tip on GitHub."""
    repo = repo or os.environ.get("UPDATE_REPO", DEFAULT_REPO)
    branch = branch or os.environ.get("UPDATE_BRANCH", DEFAULT_BRANCH)
    api = os.environ.get("GITHUB_API", DEFAULT_API).rstrip("/")
    data = _get(f"{api}/repos/{repo}/commits/{branch}")
    commit = data.get("commit") or {}
    return {
        "repo": repo,
        "branch": branch,
        "sha": data.get("sha") or "",
        "html_url": data.get("html_url") or "",
        "date": (commit.get("author") or {}).get("date") or "",
        "message": (commit.get("message") or "").split("\n", 1)[0],
    }


def local_sha(project_root=None):
    """Best-effort local revision: VERSION file, then git, else unknown."""
    root = Path(project_root or os.environ.get("UPDATE_ROOT", ".")).resolve()
    version_file = root / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text.split()[0]
    git_dir = root / ".git"
    if git_dir.exists():
        try:
            out = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL, text=True, timeout=5)
            return out.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def compare(local=None, repo=None, branch=None, project_root=None):
    """Compare local SHA to GitHub tip. Returns a status dict."""
    remote = remote_head(repo=repo, branch=branch)
    local = local or local_sha(project_root)
    status = "unknown"
    if local and remote["sha"]:
        status = "up_to_date" if local == remote["sha"] or remote["sha"].startswith(local) or local.startswith(remote["sha"]) else "update_available"
    elif remote["sha"]:
        status = "update_available"
    return {
        "status": status,
        "local_sha": local or "(unknown)",
        "remote_sha": remote["sha"] or "(unknown)",
        "remote_message": remote["message"],
        "remote_date": remote["date"],
        "remote_url": remote["html_url"],
        "repo": remote["repo"],
        "branch": remote["branch"],
    }


def format_report(info):
    lines = [
        f"repo:    {info['repo']}@{info['branch']}",
        f"local:   {info['local_sha']}",
        f"remote:  {info['remote_sha']}",
        f"status:  {info['status']}",
    ]
    if info.get("remote_message"):
        lines.append(f"message: {info['remote_message']}")
    if info.get("remote_date"):
        lines.append(f"date:    {info['remote_date']}")
    if info.get("remote_url"):
        lines.append(f"url:     {info['remote_url']}")
    if info["status"] == "update_available":
        lines.append(
            "Apply on the Docker host only: APPLY_UPDATE=1 python -m relay.ctl update"
        )
        lines.append(
            "This replaces tracked project files from GitHub; config.json, .env and data/ are kept."
        )
    return "\n".join(lines)


# Paths never replaced from the upstream tree when applying an update.
PRESERVE_NAMES = {
    "config.json", ".env", "data", "pair-qr.png",
    ".git", "__pycache__", "state.db", "STOP",
}


def apply_update(project_root=None, repo=None, branch=None, dry_run=False):
    """Download a source tarball of the branch and overlay it onto project_root.

    Requires APPLY_UPDATE=1 unless dry_run is True.
    Does not touch config.json, .env, data/, or other preserve names.
    Does not rebuild Docker images; print the compose commands for the operator.
    """
    if not dry_run and os.environ.get("APPLY_UPDATE") != "1":
        raise RuntimeError(
            "Refusing to apply: set APPLY_UPDATE=1 on the host after reviewing check-update"
        )
    root = Path(project_root or os.environ.get("UPDATE_ROOT", ".")).resolve()
    if not root.is_dir():
        raise RuntimeError("project root is not a directory")
    remote = remote_head(repo=repo, branch=branch)
    sha = remote["sha"]
    if not sha:
        raise RuntimeError("could not resolve remote commit")
    repo = remote["repo"]
    branch = remote["branch"]
    api = os.environ.get("GITHUB_API", DEFAULT_API).rstrip("/")
    # Tarball URL via the codeload endpoint (same as GitHub archive links).
    tarball = f"https://codeload.github.com/{repo}/tar.gz/{sha}"
    req = urllib.request.Request(tarball, headers={"User-Agent": USER_AGENT})
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    with tempfile.TemporaryDirectory(prefix="wa-relay-upd-") as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / "src.tgz"
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=120) as res:
            archive.write_bytes(res.read())
        subprocess.check_call(
            ["tar", "-xzf", str(archive), "-C", str(tmp_path)],
            timeout=60)
        # GitHub tarballs extract to <repo>-<sha>/ or <repo>-<short>/
        extracted = [p for p in tmp_path.iterdir() if p.is_dir()]
        if not extracted:
            raise RuntimeError("empty archive")
        src = extracted[0]
        planned = []
        for path in sorted(src.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(src)
            if any(part in PRESERVE_NAMES for part in rel.parts):
                continue
            planned.append(rel)
        if dry_run:
            return {
                "status": "dry_run",
                "sha": sha,
                "files": [str(p) for p in planned],
            }
        for rel in planned:
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, dest)
        (root / "VERSION").write_text(sha + "\n", encoding="utf-8")
    return {
        "status": "applied",
        "sha": sha,
        "root": str(root),
        "next": [
            "docker compose build relay",
            "docker compose up -d relay",
            "Review CHANGELOG/README before enabling new config keys.",
        ],
    }
