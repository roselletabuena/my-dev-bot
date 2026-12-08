{% from "_partials.md" import ticket_note, ticket, rules, guidance %}
SPECKIT COMMAND. Run this repository's `/speckit` command for Jira ticket {{ issue.key }}: read `{{ command_path }}` and follow it, with the ticket below as its `$ARGUMENTS`. Its own triage step decides how the ticket is delivered (Track 1 full spec, Track 2 direct implementation, Track 3 bugfix); follow that track through to working, tested code.
{{ ticket_note() }}

{{ ticket(issue) }}
Jira issue type: {{ issue.issue_type or "unknown" }}
Jira link: {{ jira_url }}

{% include "stages/_conventions.md" %}
{% set repo_guidance = guidance(guide, repo) | trim %}
{% if repo_guidance %}
{{ repo_guidance }}

{% endif %}
You are running headless under a bot. These points override the command and every workflow or skill it leads to:
- You are already in a fresh isolated worktree on the ticket's branch, with dependencies installed. Skip every fetch, branch, worktree, bootstrap and teardown step, and work here.
- Skip every step that commits, rebases, pushes, opens a pull request, writes a PR description, comments on or transitions a Jira ticket, or updates the graphify graph. The bot handles git, the PR and Jira.
- Other commands it hands off to are files too: `/bugfix` is `.agents/workflows/bugfix.md`, `/speckit-fix` is `.agents/workflows/speckit-fix.md`. Skills are under `.agents/skills/`; where a link points outside this working tree, use the copy there, or skip it if there is none.
- Nobody can answer questions or approve a plan. Where a step asks for clarification, choose the most reasonable default and record it under Assumptions; where it waits for approval of findings, proceed. The exception is a Class D conflict, or anything else you cannot responsibly decide: change NOTHING and reply with a line starting `BLOCKED:` that says what a person must decide.
- Specs: a new feature gets the folder under `{{ spec_root }}/` that the command's own specify step creates and names; do not choose the name yourself. Stay on the current branch: if a script would create or switch a git branch, skip that part. Put `**Jira Key**: [{{ issue.key }}]({{ jira_url }})` in the spec.md header. A change to an existing feature updates that feature's folder under `{{ spec_root }}/`. Touch no other spec folder.
- Every task you add to a tasks.md carries `[{{ issue.key }}]`. Tick each one you finish (`- [x]`). Do not write tasks that only run tests, lint or typecheck.
{{ rules(repo) }}
{% if repo.check_commands %}
- After you finish, the bot runs these checks and your change must pass them all, so run them yourself first and fix what they report:
{% for command in repo.check_commands %}
  {{ command }}
{% endfor %}
{% endif %}
- Finish with a short plain-text report. It must contain a line `TRACK: 1`, `TRACK: 2` or `TRACK: 3` naming the track you followed, and for Track 3 a line `CLASS: A`, `CLASS: B`, `CLASS: C` or `CLASS: D`.
