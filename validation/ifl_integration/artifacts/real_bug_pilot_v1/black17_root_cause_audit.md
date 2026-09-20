# Black-17 root-cause audit

## Fixed-side evidence

The BugsInPy metadata identifies `tests.test_black.BlackTestCase.test_empty` as the
historical reproduction. That test defines `fs = partial(black.format_str,
line_length=88)` and invokes `fs("")`. The fixed behavior is a normal return equal to
the empty input; no expected exception is part of this Oracle contract.

The historical patch changes two internal functions:

- `decode_bytes(bytes)` returns early for an empty byte stream. This covers file and
  stdin entry paths.
- `lib2to3_parse(str)` replaces `src_txt[-1]` with the empty-safe slice
  `src_txt[-1:]`. This is the failing internal operation reached by `format_str("")`.

Therefore the historical test's formal callable is `black.format_str`. The immediate
fault location for that test is `lib2to3_parse`; `decode_bytes` is a second patched
internal path and is not invoked by `test_empty`.

## Record mismatch

| Record | Target |
| --- | --- |
| Feasibility screening | `black.decode_bytes` |
| v1.0 registry, adapter and frozen manifest | `black.lib2to3_parse` |
| Historical test | `black.format_str` |

The v1.0 target was therefore wired incorrectly. The aborted v1.0 execution remains
an `INFRASTRUCTURE_ERROR` in the experiment protocol and is not a method result.

## Fixed contract and input domain

For the historical empty-source case, fixed `format_str` must return normally. The
target accepts Python source text. Candidates that are not syntactically valid Python
source are outside the v1.1 input domain; they must be rejected before container
execution. The validator is based only on the fixed-side callable contract and Python
syntax. It does not inspect buggy output or encode the historical empty-string witness.

Black-17 has no allowlisted expected exception. The generic assertion machinery may
accept an exception only when its type is present in a pair's frozen
`expected_exceptions` contract.

## v1.1 protocol changes

- Target `black.format_str(content, line_length=88)`.
- Apply `python-source-v1` validation before execution.
- Append `SEED_STARTED` to an fsynced JSONL journal before every seed.
- Classify an empty fixed-valid suite as `METHOD_NO_VALID_BASELINE` and continue with
  later seeds.
- Abort the batch on adapter, contract, container, import or timeout errors.
- Do not reuse or amend `pilot-v1.0`; create a new commit, manifest, checksum and tag
  before any v1.1 pilot.

No evaluation-pair Loop A or Loop B execution was performed during this audit.
