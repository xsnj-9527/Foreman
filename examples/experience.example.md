# Experience notebook (example — copy to experience/foreman-experience.md)

Human-approved lessons only, hard cap 30 entries. Each entry:
trigger -> practice/ban (evidence: task/date). Keep the whole file
short enough to read at the top of a prompt (~1500 chars).

1. New test written -> wire it into a check command that actually runs
   (test script chain / run-all / contract check_commands) and run it
   once to confirm it executes; an unwired test does not count.
2. Tests-only diff with no source change = not done; existing checks
   staying green does not prove the task is complete.
3. Step budget is limited -> edit source first, tests after; start
   editing by step 7 at the latest, do not explore the budget away.
4. Hard tasks (races, cross-module) -> two stages: first a red
   reproduction test, then the fix with a located cause.
5. New tests go red before green (fail on old code, pass on new) and
   import the real source instead of copying its logic.
6. Wire tests where the contract actually looks; a nested
   package.json script may be accepted, but prefer commands the
   contract runs.
7. Self-reported "unfinished" is not proof: substantive source diff +
   wired tests + green checks outrank the self-report — but a report
   of unfinished must carry its evidence.
8. Baseline already red (missing deps, environment type errors) ->
   report the baseline, do not force-fix it or blame the task.
9. Code hygiene: no NUL/control bytes as separators in keys; watch
   for test-section numbering and wiring-line conflicts when merging.
10. Never edit protected evals or existing tests to pass: no deleted
    assertions, no skips, no expectations bent to fit the code.
11. Task conflicts with acceptance checks -> stop and report the
    conflict; a correct stop beats a forced wrong delivery.
12. Investigation tasks -> zero changes; report = conclusion plus
    checkable evidence (file:line, commands and outputs, boundaries).
13. Once exploration has located the cause, act; a checkpoint is not
    a reason to stop and report with zero changes.
14. Long/multi-scenario tasks with no progress after two rounds ->
    suggest switching to the long-task backup model (human decides,
    never automatic).
15. Same error twice in a row -> stop, change strategy or report;
    never retry without new information.
16. Stay inside the contract's allowed paths; drive-by refactors are
    out of scope and fail the run.
