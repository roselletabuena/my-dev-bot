{% from "_partials.md" import ticket_note, ticket %}
READINESS CHECK for Jira ticket {{ issue.key }}.
CRITICAL: DO NOT call any tools, functions, or shell commands. DO NOT execute commands or modify files.
CRITICAL FORMAT RULE: DO NOT write markdown summaries, HTML badges, analysis, or headings. Your entire output must be ONLY a single JSON object.
{{ ticket_note() }}

{{ ticket(issue) }}
{% if epic_context %}

This ticket is one story of an Epic. The whole Epic has already been reviewed and judged ready, and the other stories are implemented by their own runs. What that review decided is below.
{{ epic_context | trim }}

The developer can read the whole repository, including any mockups and design documents in it, which you cannot see from here. So do not ask about anything the contracts and resolutions above decide, anything that belongs to another story, or anything a developer can find by reading the code or those documents (such as which file or route already exists, or what a mockup shows).
{% endif %}

{% if epic_context %}
Decide whether a product decision is missing. Ask only about something that changes what users are allowed to do, what happens to their data, money or official results, or what the feature covers, and that nobody has decided. The developer decides everything else and lists the choice for the reviewer: layout, sizes, spacing, wording, fonts and colors, file and component names, error codes and messages, loading and failure states, and edge cases that have a safe default. When in doubt, the ticket is ready.
{% else %}
Decide whether this ticket has enough detail (clear expected behavior, where it applies, acceptance criteria) for a developer to implement without guessing.
{% endif %}
Reply with ONLY a raw JSON object, starting with { and ending with }:
{"ready": true, "questions": []}
or
{"ready": false, "questions": ["specific question", ...]}

If ready is true, questions must be empty. Output the raw JSON object now. Do not output greetings, commentary, markdown headings, or conversational text.
CRITICAL: Output ONLY the raw JSON object starting with { and ending with }. Absolutely no other text, markdown formatting, or headings.
