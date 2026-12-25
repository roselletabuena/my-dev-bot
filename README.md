# dev-bot

Polls Jira Cloud for tickets labeled for the bot, checks each is implementable, has a coding agent
(`agy` or `claude`) implement it in an isolated git worktree, verifies the result, and opens a **draft** GitHub PR.
A human reviews and merges; the bot never merges and only pushes `bot/*` branches.

One bot instance serves any number of GitHub repos: each `[[repos]]` block in `config.toml` has its own Jira project(s), checks, path rules, workflows and skills (see [Repos](#repos)).

## How to run it

### 1. Install what it needs
- **Python 3.11 or newer** and **git**.
- **A coding agent**, installed and logged in: `claude` (Claude Code) or `agy` (Antigravity).
- **GitHub access**: log in with the GitHub CLI (`gh auth login`), or create a token (step 3).
- **A Jira API token** for the account the bot will use.
- Whatever your target repos need to build and test (for example Node.js), because the bot runs their checks.

### 2. Set up the project (first time only)
In PowerShell, from this folder:
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
copy config.example.toml config.toml   # these two overwrite existing files: skip them if you already have yours
copy .env.example .env
```
In every new terminal, run `.venv\Scripts\Activate.ps1` first so the `dev-bot` command is found, and stay in this folder: the bot looks for `config.toml` here. Without activating, use `.venv\Scripts\dev-bot` instead.

### 3. Fill in `.env` (never commit it)
| Name | Value |
|---|---|
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | Required. The bot's Jira login. |
| `GITHUB_TOKEN` | Optional. If empty, the bot uses your `gh` login. A fine-grained token needs read and write access to Contents and Pull requests on the target repos. |
| `SLACK_WEBHOOK` | Optional. Where run summaries and failures are sent. |

### 4. Fill in `config.toml`
The comments in the file explain each setting. Check at least these:
- `engine`: `claude` or `antigravity`. Delete `fallback_engine` if you only have one of them.
- `[jira]`: `base_url` is your Jira site. The names under `[jira.transitions]` must match your Jira workflow.
- One `[[repos]]` block per GitHub repo: `name` (`owner/repo`), `jira_projects`, `setup_commands`, `check_commands` and `allowed_paths`. Remove the example repos you do not use.

### 5. Try it safely
```powershell
dev-bot epic VS-208 --plan          # review an Epic and show the build order; builds nothing
dev-bot --dry-run ticket VS-123     # build one ticket, but no Jira changes, push or PR
```
Both still use engine credits. `--dry-run` goes **before** the command name.

### 6. Run it for real
| I want to | Command |
|---|---|
| Build one ticket | `dev-bot ticket VS-123` |
| Build a whole Epic, one draft PR per story | `dev-bot epic VS-208` |
| Build every ticket marked for the bot | `dev-bot run` |
| Review an Epic again after changing its tickets | `dev-bot epic VS-208 --replan` |
| Skip the reviews because I know the tickets are ready | add `--skip-review` to `epic` or `ticket` |
| Build an Epic without starting the app locally afterwards | `dev-bot epic VS-208 --no-local` |
| Set up and start the local test branch of a built Epic | `dev-bot local VS-208` |
| See how well the bot is doing | `dev-bot metrics` |

`dev-bot run` picks up tickets that match `jql` in `config.toml`. With the example query, that means the label `dev-bot` and the status **Ready for Bot**. `ticket` and `epic` take the key you give them, whatever its label or status.

When a PR is ready, review it and merge it yourself. Merge an Epic's PRs from the bottom of the stack up.

### 7. Run it on a schedule (optional)
This checks Jira every 15 minutes and writes to `logs\scheduler.log`. Use the full path to this folder:
```powershell
schtasks /Create /TN dev-bot /SC MINUTE /MO 15 /TR "C:\path\to\my-dev-bot\scripts\run-scheduled.cmd"
```
To pause `run` and `epic`, create an empty file named `.bot-paused` in `work_dir` (`~/.dev-bot` by default). Delete it to resume.

### When something goes wrong
| What you see | What to do |
|---|---|
| `dev-bot` is not recognized | Activate the environment: `.venv\Scripts\Activate.ps1`. |
| `Activate.ps1` cannot be loaded | Run `Set-ExecutionPolicy -Scope Process Bypass` in that terminal, then activate again. |
| `No GitHub token` | Run `gh auth login`, or set `GITHUB_TOKEN` in `.env`. |
| `config error in config.toml` | The message names the setting to fix. |
| `skipped: another run holds ...` | The bot is already running. Wait for it. If it crashed, the lock expires after 2 hours. |
| The ticket got questions in a Jira comment | Answer them in the ticket description, then run the same command again. For `dev-bot run`, move it back to **Ready for Bot**. |
| `Engine review: NOT READY` for an Epic | The questions are shown in the terminal, not in Jira. Answer them in the tickets, then run the Epic command again. |
| The ticket failed | Read the Jira comment, fix the cause, then run `dev-bot ticket KEY`, or the Epic command again. For `dev-bot run`, also remove the `bot-claimed` label and move the ticket back to **Ready for Bot**. |
| You need more detail | Add `-v` before the command name: `dev-bot -v ticket VS-123`. |

The rest of this file is reference: how each part works and every setting.

## Epics in detail
`epic --plan` never writes to Jira or GitHub. It reads the Epic's child issues and orders them into the stack they will be implemented in. "Is blocked by" links come first. Stories that name the same files under *Target Files* are kept in a fixed order, and otherwise backend goes before frontend. It also parses each story's Gherkin scenarios and Definition of Done (`story.py`). Without `--no-engine`, one engine call reviews the whole Epic against the code on the repo's default branch: is it ready, which names and shapes the stories must share, and where they contradict each other. It exits 1 when the Epic cannot start (a link cycle, no repo for the project, or a not-ready review).

`dev-bot epic KEY` (without `--plan`) plans the Epic the same way, then builds its stories one at a time (`epic_run.py`):
- **Stack.** Each story is built on the branch of the last story that was built, and its draft PR is opened against that branch, so every PR shows only its own change. Merge them from the bottom up. The PR description says where it sits in the stack.
- **Contracts.** The engine's review of the Epic is saved the first time it says "ready" and reused on every later run, so stories built on different days use the same names. Every story's prompt gets the contracts and conflicts that name it, what is already in its branch, and what is built after it. `--replan` reviews again; use it once for an Epic whose saved review is from before reviews read the code.
- **Open details.** A story of an Epic is only handed back when a product decision is missing: what users may do, what happens to their data, money or official results, or what the feature covers. The engine decides the rest (layout, wording, error messages, edge cases with a safe default), following the repo's mockups where they cover it, and its PR lists those choices under *Decisions the bot made*. Check that list when you review. The Epic review and the check before each story use this same bar, and both read the code first (below). A ticket run outside an Epic is still checked for enough detail to implement without guessing.
- **A story goes wrong** (it fails, is handed back with questions, or is blocked by a ticket outside the Epic): the Epic carries on. Stories that depend on it, by an "is blocked by" link or by naming the same files, are skipped. Every other story is built on the last branch that did get built. Skipped stories are left alone in Jira.
- **Run it again** after fixing a ticket: stories that already have an open PR are left alone and the rest are retried.
- **Restack.** A retried story can end up under a PR that was built without it, so that PR now sits beside the stack. The bot moves it on top: it rebases that PR's own commits onto the top of the stack. When a commit conflicts, the engine resolves the conflicted files (`conflicts.py`). The bot then checks that no conflict markers are left and that no other file was changed. The moved branch must pass the guardrails, `setup_commands` and `check_commands`, with the usual repair rounds; a repair becomes a commit of its own. Only then is the branch force-pushed and its PR reopened against the new base, with a PR comment naming the files the engine resolved. If anything fails, nothing is pushed, the story is `restack_failed` (the run exits 1) and the stories that need it are skipped. A dry run tries the move without pushing.
- **Blockers.** A story is not held back by an unfinished blocker that is part of the same Epic, since that blocker's work is already in its branch. Blockers outside the Epic still hold it back.
- **Limits.** The daily cap applies (`daily_cap`); stories left over are marked `deferred` for the next run. `max_tickets_per_run` does not apply. The kill switch and the run lock work as for `run`.
- **Dry run.** Nothing is pushed, so the stories cannot be stacked on each other; each is built on the last real PR's branch (or the default branch) to show whether the engine can do it. The saved review is not written.

It exits 1 when the Epic cannot start, a story failed, or the local test step failed.

**Local test step.** For a repo that sets `local_checkout` (your own clone), `dev-bot epic KEY` ends by creating `test/<key>-stack` there from the default branch, merging every open PR of the Epic into it, running `local_setup_commands` (install, migrate) and starting `local_run_command`. On Windows the app opens in its own window; elsewhere its output goes to `{work_dir}/local-app.log`. `--no-local` skips the step, and a dry run never does it.
- It stops without changing anything if the clone has uncommitted changes, or if the test branch has commits that are in no open PR (a fix you made while testing).
- If two PRs conflict when merged, the engine resolves the conflicted files, with the same checks as for a restack, and the merge is committed on the test branch only; the summary lists those files so you can look at them. If the resolution fails, the merge is undone and your clone goes back to the branch it was on.
- The commands run with your clone's own `.env` files: nothing from the bot's `.env` is passed on. A migration therefore changes whatever database your clone points to.
- Stop an app that is already running from that clone first, or the new one may refuse to start.

Kill switch: create `~/.dev-bot/.bot-paused` (or whatever `work_dir` is) and runs exit immediately.
The kill switch does not stop `dev-bot ticket KEY`. An internal lock prevents overlapping runs. Developing the bot itself: `python -m pytest` needs no network or engine credits.

Verified commits: drop an SSH private key at `{work_dir}/signing_key` and add its public half to
GitHub (Settings -> SSH and GPG keys -> New SSH key -> key type **Signing Key**) on the account whose
token pushes; the bot then signs every commit and GitHub shows it as **Verified**. No signing key
there means commits are made unsigned, same as before.

## Metrics
`dev-bot metrics` prints a report. `--since 2026-12-01` keeps only tickets worked on from that day (UTC), and `--no-github` skips asking GitHub.

| Metric | Meaning | Covers |
|---|---|---|
| Tickets that got a PR | Share of attempted tickets with a PR. Tickets only ever skipped as blocked are not counted. | all history |
| Attempts per ticket | Runs per ticket, reruns included. | all history |
| Merge rate | Merged, out of the PRs that are merged or closed. Open ones are not counted either way. | all history |
| Merged PRs people edited | Merged PRs with a commit by a person on them. Merge commits, and commits by an author or account named `...-bot`, are not counted. A fix made elsewhere, or by rewriting the bot's commit, is not seen. | all history |
| Cost and time per merged PR | All attempts at the ticket, averaged over merged tickets. A ticket with any unmeasured attempt is left out. | since metrics were added |
| Why attempts failed | The recorded reason, grouped by the patterns in `metrics.py`. | all history |
| Engine calls by task | Calls, time, cost and tokens for each kind of call. | since metrics were added |

Every engine call is saved to `state.sqlite` in `work_dir`, including those of a dry run. Only the `claude` engine reports a cost, and it is the list price: on a subscription it is not your bill. A call that timed out reports no cost either.

## Models
`[models.<engine>]` in `config.toml` picks a model for each kind of engine call; each engine reads its own table, so only those for `engine` and `fallback_engine` are used. `config.example.toml` has a full set for both engines: Gemini models for `antigravity`, Claude models for `claude`. Each entry is a model id, or `{ model = "...", effort = "..." }`.

The tasks are `epic_review`, `triage`, `routing`, `specify`, `plan`, `tasks`, `implement`, `bugfix`, `speckit`, `repair`, `repair_escalated` (repair round 3 onwards), `conflicts` (resolving merge and rebase conflicts), `commits` and `pr_text`. A task left out uses `default`. With no table, each CLI uses its own default model.

## Repos
A ticket goes to the repo whose `jira_projects` lists the ticket's Jira project, so **one Jira project maps to exactly one repo** (config load fails if two repos claim the same project). To add a repo, add a `[[repos]]` block; `jql = '{projects} AND ...'` expands to `project in ("VS", "DS", ...)` from all repos, so the query needs no edit. `config.example.toml` has a Spec Kit app and a spec-free component library side by side.

Per-repo settings beyond the basics (`setup_commands`, `check_commands`, `allowed_paths`, `denied_paths`, `max_diff_lines`):

| Setting | Effect |
|---|---|
| `workflows` | Which of `bugfix`/`feature`/`amend`/`task` the repo runs, or `["speckit"]` alone to skip routing (below). A repo without Spec Kit sets `["bugfix", "task"]`: it is never sent down a spec path, its bugfix prompt drops the spec classes, and a `bot-feature`/`bot-amend` label bounces the ticket with an explanation. |
| `env` | Extra environment for setup and check commands; `{work_dir}` expands to the bot's `work_dir` (e.g. `npm_config_cache`). |
| `transitions` | Override the Jira transition names for this repo's projects (`[repos.transitions]`). |
| `skills_include`, `skills_exclude`, `skills_max`, `skills_dirs` | Which of the repo's own skills are offered to the engine (below). |
| `bugfix_skill` | Name of the repo's bugfix skill; the bugfix prompt points the engine at it. |
| `read_first` | Repo files (rules, constitution) the engine must read before coding. Missing files are skipped with a warning. |
| `instructions` | Free-text rules for this repo, added to every code-writing prompt. |

### Repo skills
Repos keep agent skills in `.agents/skills/<name>/SKILL.md` (mirrored to `.claude/skills`). Before the engine writes code the bot lists the relevant ones in the prompt (name, one-line description, path) and requires the engine to open the ones that apply before it edits anything, and to name them in a `SKILLS READ:` line, which the bot logs (this is the engine's own report, not a verified trace). That works for any engine that can read files, whether or not it discovers skills itself. Skills are read from the worktree, which is cut from `origin/<default branch>`, so only merged content is used.

The engine runs headless and can run commands to check its work, and install the libraries a ticket needs, but the bot owns git and the checks that gate the PR. The prompt tells it to skip any skill step that commits, pushes or opens a PR. For installs to reach the PR, `package.json` and the lockfile must be allowed by `allowed_paths` and absent from `denied_paths`; lockfile lines do not count towards `max_diff_lines`. Use `skills_exclude` for skills that are mostly that (`pr-creator`, `git-atomic-commit`, ...), or `skills_include` for a repo with dozens of skills; `bugfix_skill` and the Spec Kit stage skills are found even if filtered out of the list. A dry run (`dev-bot --dry-run -v ticket KEY`) logs which skills were offered.

## How a ticket flows
claim (label `bot-claimed` in Jira) -> readiness check against the code (vague tickets get questions, no code) -> worktree off
`origin/<default>` -> engine edits -> guardrails (non-empty diff, size cap, allowed/denied paths) -> setup + check
commands from config -> re-verify diff -> commit (repo hooks run) -> push -> draft PR -> comment + transition in Jira.
Failures comment on the ticket, move it to the `needs_info` status, keep the claim label, and notify Slack if configured.

**Reviews read the code.** The Epic review and the readiness check run in a throwaway checkout of the code the work will be built on: the default branch, or for a story of an Epic the branch it is stacked on. They look up what the ticket touches, so they do not ask what the code answers, and they do ask when a ticket relies on code that does not exist, contradicts what the code does, or leaves a question open. With the `claude` engine they only have file-reading tools. `antigravity` has no such switch here: it is told not to change anything, and the checkout is deleted afterwards either way. One Epic review is capped at 150 turns and $10 (`REVIEW_LIMITS` in `epic.py`, `claude` only).

`--skip-review` (on `epic` and `ticket`) builds without either review, for tickets you know are ready. An Epic's saved review is still used if there is one; without it, the stories get no shared contracts, so they may name the same thing differently. Blockers, link cycles, guardrails and `check_commands` still apply, and the engine can still hand a ticket back while building it. `--no-engine` is different: it skips only the Epic review, and ignores a saved one.

## `/speckit` repos (no orchestrator)
A repo with `workflows = ["speckit"]` is not routed: after the readiness check, every ticket (stories and bugs alike, including each story of an Epic) runs the repo's own `/speckit` command (`.agents/workflows/speckit.md`, or else the skill `.agents/skills/speckit/SKILL.md`) in one engine call. The command's triage step picks the track (a command without one gets its triage rules from the repo's `instructions`); the bot tells it to leave worktrees, commits, the PR and Jira to the bot. Workflow labels such as `bot-bugfix` have no effect on these repos.

The bot then checks the result against the track the engine reports:

| Track | Required before a PR |
|---|---|
| 1 (full spec) | one spec folder with all 8 artifacts, this ticket's tasks ticked, code changed |
| 2 (direct implementation) | only the usual guardrails and checks |
| 3 (bugfix) | a changed test file |

A reply with `BLOCKED:` or `CLASS: D` hands the ticket back with no code. The call uses the `speckit` model, `speckit_timeout_s` (default 7200), and for the `claude` engine `speckit_max_turns` (300) and `speckit_max_budget_usd` (25).

## Workflows (orchestrator)
For other repos, after the readiness check the bot routes each ticket (`orchestrator.py`), cheapest signal first:
1. a `bot-bugfix` / `bot-feature` / `bot-amend` label (configurable under `[jira.workflow_labels]`);
2. Jira issue type `Bug` -> **bugfix**;
3. the ticket quotes an existing `specs/NNN-slug` folder, or its key is the `**Jira Key**` of exactly one spec -> **amend**;
4. otherwise the engine classifies it among the workflows the repo allows (an unusable or disallowed answer falls back to **task**; with only one allowed workflow there is no engine call).

| Workflow | What runs |
|---|---|
| `bugfix` | one engine call following the repo's bugfix skill if it has one (spec-aware repos: class A-D; others: A or D); needs a changed test file; class D, or a class B/C whose spec change is wide (the agent ends with `ESCALATE: amend`), hands the ticket back with no code |
| `feature` | `specify` -> `plan` -> `tasks` -> `implement` into a new `specs/<next number>-<short-name>/` (the summary without its `BE x.y` / `FE x.y` story tag, cut at a whole word within 40 characters); each stage's artifact is verified before the next |
| `amend` | `spec` -> `plan` -> `tasks` -> `implement` on the existing spec folder; new tasks are tagged `[KEY]` and only those are implemented |
| `task` | the original single-shot minimal change |

An amend with no resolvable spec is handed back to the ticket with a question instead of guessing. A bugfix that escalates is handed back too: the comment explains why and asks for the `bot-amend` label plus the spec folder, so a human decides before a wide spec change is made.

Tasks that only run tests, lint or typecheck (for example "Run quality gates (`npm run lint`)") never block the `implement` stage. The bot runs `check_commands` itself afterwards, and the prompts tell the agent not to write such tasks. When a stage is incomplete the engine's reply is logged as a warning.
Feature/amend runs may also write `spec_dir` and use `spec_max_diff_lines`; they then share the normal setup, checks, repair rounds, commit and draft PR.

## Editing prompts
Every engine prompt is a Jinja template in `src/dev_bot/prompts/` (`task.md`, `bugfix.md`, `routing.md`, `stages/*.md`, ...); `prompt.py` only passes in variables. Shared pieces (including the repo-skills block) are in `_partials.md`, and the Spec Kit stages extend `stages/_base.md`. Undefined variables raise instead of rendering blank. Tests and the fake engine identify prompts by their first words (`REPAIR`, `BUGFIX`, `SPECKIT PLAN`, ...), so keep those.

## Engines
- `antigravity`: `agy --mode accept-edits --sandbox --output-format json -p ...` (verified headless; needs AI credits).
- `claude`: `claude -p ... --permission-mode acceptEdits`, plus `--allowedTools Bash,PowerShell` in a ticket worktree, with `git push` and `gh` denied. Reviews get `--tools Read,Grep,Glob` instead.

Set `fallback_engine` to carry on when `engine` runs out of credits. The failed call is repeated on the fallback, in the same worktree, and the rest of the run stays there; the next run tries `engine` first again. Each engine uses its own `[models.<engine>]` table. Other failures (timeouts, failed checks, budget caps) do not switch. The messages that count as "out of credits" are listed in `src/dev_bot/engine/fallback.py`.

**Commands are not confined to the worktree.** The engine reads ticket text, which anyone who can edit the ticket controls, and its commands run as your user. The bot's tokens are removed from its environment, but files such as `.env` and your stored git/`gh` logins remain reachable, and the diff guardrails do not see anything done outside the worktree. Run the bot under a dedicated account or in a VM if ticket authors are not fully trusted.
