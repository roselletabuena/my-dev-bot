{% from "_partials.md" import ticket_note, ticket, review_rules, product_bar %}
READINESS CHECK for Jira ticket {{ issue.key }}.
CRITICAL FORMAT RULE: DO NOT write markdown summaries, HTML badges, analysis, or headings. Once you have read the code, your entire final reply must be ONLY a single JSON object.
{{ review_rules() }}
{{ ticket_note() }}

{{ ticket(issue) }}
{% if epic_context %}

This ticket is one story of an Epic. The whole Epic has already been reviewed and judged ready, and the other stories are implemented by their own runs. What that review decided is below.
{{ epic_context | trim }}

The code you see already holds the stories built before this one. So do not ask about anything the contracts and resolutions above decide, or anything that belongs to another story.
{% endif %}

{% if epic_context %}
Decide whether a product decision is missing. {{ product_bar() }} When in doubt after reading the code, the ticket is ready.
{% else %}
Decide whether this ticket, together with the code, has enough detail (clear expected behavior, where it applies, acceptance criteria) for a developer to implement without guessing.
{% endif %}
Reply with ONLY a raw JSON object, starting with { and ending with }:
{"ready": true, "questions": []}
or
{"ready": false, "questions": ["specific question", ...]}

If ready is true, questions must be empty. Read the code first, then output the raw JSON object. Do not output greetings, commentary, markdown headings, or conversational text.
CRITICAL: Output ONLY the raw JSON object starting with { and ending with }. Absolutely no other text, markdown formatting, or headings.
