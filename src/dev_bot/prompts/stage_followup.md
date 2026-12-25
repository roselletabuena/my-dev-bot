{% from "_partials.md" import rules, repo_rules %}
STAGE FOLLOW-UP. Your earlier work on the {{ stage }} stage for Jira ticket {{ issue.key }} ({{ issue.summary }}) is already in this working tree. The bot checked it and found it incomplete:

<problem>
{{ problem | trim }}
</problem>

Finish only what the problem names, in the files that are already here. Do not start over, do not undo or rewrite what you already wrote, and do not touch anything the problem does not mention. A missing spec artifact is not optional: write it from the real feature, following the repo's own spec workflow for that artifact; do not leave a placeholder.
{% set repo_text = repo_rules(repo) | trim %}
{% if repo_text %}
{{ repo_text }}
{% endif %}
Rules:
{{ rules(repo) }}
- Finish with the same closing lines your first reply ended with (for example `SKILLS READ:` and `TRACK:`), then a short plain-text summary of what you added.
