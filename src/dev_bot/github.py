from __future__ import annotations

import subprocess
from dataclasses import dataclass

import requests


@dataclass
class PullRequest:
    number: int
    url: str
    base: str = ""  # the branch it is opened against


def resolve_token(configured: str = "") -> str:
    """GITHUB_TOKEN if set, else the local `gh` login."""
    if configured:
        return configured
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


class GitHubClient:
    def __init__(self, token: str, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                # See JiraClient: a connection kept alive across a long engine call goes stale.
                "Connection": "close",
            }
        )

    def find_open_pr(self, repo: str, branch: str) -> PullRequest | None:
        owner = repo.split("/")[0]
        resp = self.session.get(
            f"https://api.github.com/repos/{repo}/pulls",
            params={"head": f"{owner}:{branch}", "state": "open"},
            timeout=30,
        )
        resp.raise_for_status()
        prs = resp.json()
        return PullRequest(prs[0]["number"], prs[0]["html_url"], prs[0]["base"]["ref"]) if prs else None

    def get_pr(self, repo: str, number: int) -> dict:
        resp = self.session.get(f"https://api.github.com/repos/{repo}/pulls/{number}", timeout=30)
        resp.raise_for_status()
        return resp.json()

    def pr_commits(self, repo: str, number: int) -> list[dict]:
        """The PR's commits (GitHub lists at most 250)."""
        commits: list[dict] = []
        for page in range(1, 4):
            resp = self.session.get(
                f"https://api.github.com/repos/{repo}/pulls/{number}/commits",
                params={"per_page": 100, "page": page},
                timeout=30,
            )
            resp.raise_for_status()
            batch = resp.json()
            commits += batch
            if len(batch) < 100:
                break
        return commits

    def set_base(self, repo: str, number: int, base: str) -> None:
        """Open the PR against `base` instead (after its branch was moved on top of `base`)."""
        resp = self.session.patch(f"https://api.github.com/repos/{repo}/pulls/{number}", json={"base": base}, timeout=30)
        resp.raise_for_status()

    def comment(self, repo: str, number: int, body: str) -> None:
        resp = self.session.post(
            f"https://api.github.com/repos/{repo}/issues/{number}/comments", json={"body": body}, timeout=30
        )
        resp.raise_for_status()

    def convert_to_draft(self, repo: str, number: int) -> None:
        """Ensure the PR is marked as draft (best effort via gh CLI)."""
        try:
            subprocess.run(
                ["gh", "pr", "ready", str(number), "--undo", "-R", repo],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception:
            pass

    def open_draft_pr(
        self, repo: str, branch: str, base: str, title: str, body: str, labels: list[str] | None = None
    ) -> PullRequest:
        existing = self.find_open_pr(repo, branch)  # retried ticket: force-pushed branch already has a PR
        if existing:
            self.convert_to_draft(repo, existing.number)
            return existing
        resp = self.session.post(
            f"https://api.github.com/repos/{repo}/pulls",
            json={"title": title, "head": branch, "base": base, "body": body, "draft": True},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        pr = PullRequest(data["number"], data["html_url"], base)
        if labels:  # labels are best-effort: a missing label must not fail the PR
            self.session.post(
                f"https://api.github.com/repos/{repo}/issues/{pr.number}/labels",
                json={"labels": labels},
                timeout=30,
            )
        return pr
