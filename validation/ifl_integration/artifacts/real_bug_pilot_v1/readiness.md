# Real Bug Pilot v1 readiness

- Status: `DRAFT_BLOCKED`
- Tqdm-9 smoke test: `PASS`
- Tool commit: `41dbf97f89627c6084621084b644cec85298d108`
- Dirty worktree changes: 7
- Eligible unobserved pairs: 3

- Eligible pairs: black-17, youtube-dl-7, httpie-3
- Rejected/excluded: ansible-8, ansible-9, fastapi-6, tornado-9

No new pair was executed with Loop A or Loop B. Existing local pairs are excluded from the new pilot because their IFL results were already observed.

The dependency environment is locked. The manifest can be frozen only after the tool state is committed in a final freeze commit and its manifest checksum is recorded.
