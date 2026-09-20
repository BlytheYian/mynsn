# Tqdm-4 full-project historical replay

The fixed and buggy commits are executed in separate Git worktrees.

| Version | Commit matches | Result |
| --- | --- | --- |
| Fixed | True | pass |
| Buggy | True | fail |

Input: `tqdm.format_meter(0, None, 1.0, unit_scale=2)`.
The fixed version returns normally; the buggy version raises `TypeError` while scaling `None`.
This is retrospective evidence from a known patch, not a sealed evaluation of test-generation effectiveness.
