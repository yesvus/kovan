# Pre-PR review

Review the branch diff below against the job scope for concrete correctness, security, and scope findings only.

Rules:
- Report only concrete bugs, security issues, missing edge-case handling, broken tests/validators, or scope violations introduced by this diff.
- Ignore style nits, speculative refactors, and pre-existing issues outside the diff.
- Do not edit any files or run git write commands.
- For each finding, output one bullet in the format:
  `- <file>:<line>: <concise problem and fix>`
- If there are no concrete findings, output the single word `NONE` and nothing else.
