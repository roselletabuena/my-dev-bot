from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import requests

log = logging.getLogger("dev_bot")

_FIELDS = ["summary", "description", "project", "status", "issuetype", "labels", "parent", "issuelinks"]
_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")


@dataclass
class Blocker:
    key: str
    summary: str
    status: str
    resolved: bool  # statusCategory is "done"


@dataclass
class Issue:
    key: str
    summary: str
    description: str
    project: str
    status: str = ""
    issue_type: str = ""  # Bug | Story | Task | ...
    labels: list[str] = field(default_factory=list)
    parent_key: str = ""  # parent epic, when the ticket has one
    parent_summary: str = ""
    blockers: list[Blocker] = field(default_factory=list)  # "is blocked by" links, any status
    status_category: str = ""  # Jira's statusCategory key: "new" | "indeterminate" | "done"

    @property
    def open_blockers(self) -> list[Blocker]:
        return [b for b in self.blockers if not b.resolved]

    @property
    def done(self) -> bool:
        return self.status_category == "done"


def adf_to_text(node: object) -> str:
    """Flatten an Atlassian Document Format tree to plain text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)
    kind = node.get("type")
    if kind == "text":
        text = node.get("text", "")
        link = next((m for m in node.get("marks", []) if m.get("type") == "link"), None)
        if link:
            href = link.get("attrs", {}).get("href", "")
            return f"{text} ({href})" if href and href not in text else text
        return text
    if kind == "hardBreak":
        return "\n"
    if kind in ("inlineCard", "blockCard", "embedCard"):
        return node.get("attrs", {}).get("url", "")
    inner = adf_to_text(node.get("content"))
    if kind in ("paragraph", "heading", "listItem", "codeBlock", "blockquote"):
        return inner.rstrip("\n") + "\n"
    return inner


def text_to_adf(text: str) -> dict:
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]}
        for line in text.split("\n")
        if line.strip()
    ]
    return {"type": "doc", "version": 1, "content": paragraphs}


class JiraClient:
    def __init__(self, base_url: str, email: str, api_token: str, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.auth = (email, api_token)
        # A fresh connection per request: one kept alive across a long engine call is dropped by the server
        # meanwhile, and the next request on it fails with "Connection aborted" (ConnectionResetError).
        self.session.headers.update({"Accept": "application/json", "Connection": "close"})

    def _url(self, path: str) -> str:
        return f"{self.base_url}/rest/api/3{path}"

    def _issue(self, raw: dict) -> Issue:
        f = raw["fields"]
        return Issue(
            key=raw["key"],
            summary=f.get("summary", ""),
            description=adf_to_text(f.get("description")).strip(),
            project=f.get("project", {}).get("key", raw["key"].split("-")[0]),
            status=(f.get("status") or {}).get("name", ""),
            issue_type=(f.get("issuetype") or {}).get("name", ""),
            labels=list(f.get("labels") or []),
            parent_key=(f.get("parent") or {}).get("key", ""),
            parent_summary=((f.get("parent") or {}).get("fields") or {}).get("summary", ""),
            blockers=self._blockers(f.get("issuelinks") or []),
            status_category=((f.get("status") or {}).get("statusCategory") or {}).get("key", ""),
        )

    @staticmethod
    def _blockers(issuelinks: list[dict]) -> list[Blocker]:
        """"Is blocked by" links from an issuelinks field, in either direction Jira may send them."""
        blockers = []
        for link in issuelinks:
            other = link.get("inwardIssue")
            inward = (link.get("type") or {}).get("inward", "")
            if other is None or inward.strip().lower() != "is blocked by":
                continue
            other_fields = other.get("fields") or {}
            status = other_fields.get("status") or {}
            category = (status.get("statusCategory") or {}).get("key", "")
            blockers.append(
                Blocker(
                    key=other["key"],
                    summary=other_fields.get("summary", ""),
                    status=status.get("name", ""),
                    resolved=category == "done",
                )
            )
        return blockers

    def search(self, jql: str, max_results: int = 25) -> list[Issue]:
        resp = self.session.post(
            self._url("/search/jql"),
            json={"jql": jql, "maxResults": max_results, "fields": _FIELDS},
            timeout=30,
        )
        resp.raise_for_status()
        return [self._issue(i) for i in resp.json().get("issues", [])]

    def search_all(self, jql: str, page_size: int = 50, limit: int = 500) -> list[Issue]:
        """Every match, following Jira's `nextPageToken` pages, up to `limit` issues."""
        issues: list[Issue] = []
        token: str | None = None
        while len(issues) < limit:
            body: dict = {"jql": jql, "maxResults": min(page_size, limit - len(issues)), "fields": _FIELDS}
            if token:
                body["nextPageToken"] = token
            resp = self.session.post(self._url("/search/jql"), json=body, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            issues.extend(self._issue(i) for i in data.get("issues", []))
            token = data.get("nextPageToken")
            if not token or data.get("isLast"):
                break
        return issues

    def children(self, key: str) -> list[Issue]:
        """The issues whose parent is `key` (an Epic's stories, or a story's sub-tasks)."""
        if not _ISSUE_KEY.match(key):  # the key goes into JQL: never let a malformed one through
            raise ValueError(f"not a Jira issue key: {key!r}")
        return self.search_all(f'parent = "{key}" ORDER BY key ASC')

    def get_issue(self, key: str) -> Issue:
        resp = self.session.get(self._url(f"/issue/{key}"), timeout=30)
        resp.raise_for_status()
        return self._issue(resp.json())

    def add_label(self, key: str, label: str) -> None:
        self._update_labels(key, {"add": label})

    def remove_label(self, key: str, label: str) -> None:
        self._update_labels(key, {"remove": label})

    def _update_labels(self, key: str, op: dict) -> None:
        resp = self.session.put(self._url(f"/issue/{key}"), json={"update": {"labels": [op]}}, timeout=30)
        resp.raise_for_status()

    def comment(self, key: str, text: str) -> None:
        resp = self.session.post(
            self._url(f"/issue/{key}/comment"), json={"body": text_to_adf(text)}, timeout=30
        )
        resp.raise_for_status()

    def transition(self, key: str, name: str) -> bool:
        """Move the issue via the transition called `name`. Returns False if unavailable."""
        resp = self.session.get(self._url(f"/issue/{key}/transitions"), timeout=30)
        resp.raise_for_status()
        wanted = name.lower()
        offered = resp.json().get("transitions", [])
        for t in offered:
            if t["name"].lower() == wanted or t.get("to", {}).get("name", "").lower() == wanted:
                post = self.session.post(
                    self._url(f"/issue/{key}/transitions"), json={"transition": {"id": t["id"]}}, timeout=30
                )
                post.raise_for_status()
                return True
        # The usual cause is a status named differently in this project: say what the workflow does offer.
        choices = ", ".join(f"{t['name']!r} -> {t.get('to', {}).get('name', '?')!r}" for t in offered) or "(none)"
        log.warning("%s: no transition to %r from its current status; the workflow offers: %s", key, name, choices)
        return False
