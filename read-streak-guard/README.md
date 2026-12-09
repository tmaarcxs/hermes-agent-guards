# read-streak-guard

Tracks consecutive single-call read-only `terminal` turns per session and appends
a one-line batching reminder to the tool output at streaks of 3, 6, 9, and so on.

## Reset conditions

- Parallel tool calls emitted in the same `api_request_id`
- Compound shell commands (`&&`, `||`, `;`, heredocs, multi-line scripts)
- Batch CLIs (`repo-read`, `gh-ctx`)
- Non-read-only commands, writes (`>`, `>>`, `sed -i`), non-terminal tools, background commands, or non-zero exits
- Any malformed payload (fails open and returns `None`)
