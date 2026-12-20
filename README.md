# Foreman

**An independent-acceptance supervisor for coding agents.**

Most coding CLIs let the model grade its own homework: it says "done",
and you either trust it or check by hand. Foreman adds a foreman layer
around the executor: checks are pre-registered in a contract the model
cannot edit, every diff is inspected for tampering and out-of-scope
writes, budgets force honest stops, failures get bounded repair rounds
with feedback limited to check name + error summary, and only the
supervisor signs the terminal state.

## Terminal states (signed by the supervisor, never the model)

| State | Meaning |
|---|---|
| `VERIFIED` | Pre-registered checks pass, diff in scope |
| `NEEDS_REVIEW` | Changes exist but machine evidence is insufficient (no checks, baseline already red, new tests not wired into any test command, self-reported unfinished without substantive source changes) |
| `FAILED` | Checks failed and repair/budget exhausted, or protected files touched |
| `BLOCKED` | Zero changes with a reported conflict/blocker (correct stop) |
| `VERIFIED (investigation:…)` | Investigation mode: zero changes, checks pass, report carries checkable evidence |

False-green guards: a new test file that no check command or
`package.json` script (root or nested, e.g. `engine/package.json`,
paths resolved relative to that file) actually runs does not count —
echo mentions and scripts pointing at nonexistent files are fake wiring
and rejected. A run that exhausts its step budget while reporting
itself unfinished cannot be signed `VERIFIED` on words alone; but when
checks pass, new tests are wired, and the diff carries substantive
source changes, machine evidence outranks the self-report and the run
is signed `VERIFIED` with a `self-report-mismatch` note. Test-only
diffs are still downgraded. Baseline-red checks are not blamed on the
model.

## Field results

First field run (2026-12-20): 9 real tasks across 3 repositories
(bug fixes, race condition, security-adjacent validation, one
investigation), **9/9 eventually delivered**, 7/9 first-try, one false
`VERIFIED` caught by human audit and fixed in the supervisor rules,
repair loop rescued 1 task, total model cost on the order of $0.03
with a lightweight model. Fixes were merged upstream after review.

## Usage

Requirements: Python 3.10+, git, and an executor CLI. The bundled
adapter drives [OpenCode](https://opencode.ai) headless
(`opencode run --format json`); set `FOREMAN_OPENCODE` if the binary
is not on `PATH`.

Models (manual switch, never automatic):

- `ember` — `go/muse-ember-1.1` via OpenCode Go
  (`OPENCODE_GO_API_KEY` env var)
- `helium` — `google/gemini-helium` via Gemini API
  (`GOOGLE_GENERATIVE_AI_API_KEY` env var)

```bash
cp contracts/example.json contracts/<your-repo-name>.json  # edit checks/scope
python3 -m foreman.run_task \
  --repo /path/to/your-repo \
  --task "Fix the soft-hyphen word join in PDF text selection, add tests wired into npm test" \
  --model ember
```

Runs in a copy under `runs/<timestamp>/work/`; the original repo is
never modified, committed, or pushed. Artifacts: `diff.patch`,
`result.json`, and the worked copy for inspection. Apply the patch
yourself after review.

Investigation tasks (verify a claim, expect zero changes):

```bash
python3 -m foreman.run_task --repo /path/to/repo --investigate \
  --task "Check whether scheduled jobs missed during downtime run on restart"
```

## Contracts

One JSON preset per project in `contracts/<repo-name>.json`:
`check_commands` (pre-registered acceptance commands),
`protected_paths`, `allowed_prefixes` / `allowed_files` /
`allowed_new_test_prefix`, and `budget` (explore/checkpoint/repair
steps, wall clock). Presets run automatically; only new checks,
protected-path changes, or out-of-scope writes need a human.

## Experience layer (opt-in, off by default)

Lessons from past runs can be kept in a human-approved "wrong-answer
notebook" and injected at the top of the task prompt with
`--experience`. Rules, deliberately restrained:

- No global auto-accumulation, no agent edits to its own prompt or to
  the notebook. Experience goes into regression tests first, then the
  notebook; every write is human-approved.
- Hard cap 30 entries per file; each entry is trigger ->
  practice/ban + evidence (task/commit) + date. Keep the injected
  text short (~1500 chars) so the model actually reads it.
- Layout: `experience/foreman-experience.md` (general) plus an
  optional per-project file, wired via the contract's `experience`
  field (`{"general": ..., "project": ...}`, paths relative to the
  repo root). See `examples/experience.example.md`.
- Off by default. Only enable it after a paired A/B check — same new
  tasks with experience on vs off, comparing first-try success, tool
  rounds, human interventions, and cost. No clear win, delete it.
  Each run records `experience: {enabled, files, chars}` in
  `result.json` so the comparison is auditable.

```bash
python3 -m foreman.run_task --repo /path/to/repo --experience \
  --task "Fix ..."
```

## Design notes

- Executor-agnostic supervisor: swap the executor adapter, keep the
  contract, checks, budgets, and terminal-state rules.
- Budget separation: exploration, checkpoint continuation, and reserved
  repair steps are separate pools, so a model that explores too long
  still gets a chance to fix.
- Checkpoint policy: zero changes at the checkpoint forces a switch to
  the action budget instead of giving up — but an explicitly reported
  acceptance conflict is never pushed into forced edits.
- Feedback discipline: repair rounds receive only the check name and an
  error summary, never the hidden acceptance details.

## License

MIT
