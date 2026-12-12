---
name: orca-model-routing
description: Route an authorized Orca task through configured worker profiles, review quota-aware plans, and optionally classify task type with Jev.
---

# Orca Model Routing

This skill provides reusable task-routing guidance and scripts. Its checked-in [`routes.example.json`](routes.example.json) is a configurable template; copy it to an ignored checkout-local `routes.json` for private settings. When that file is absent, the scripts load the example file. Review every model ID, enabled flag, capability requirement, budget, and reserve for your environment.

## Workflow

1. Read the current Orca orchestration guidance and this skill's local configuration before routing a task.
2. Define one responsible worker per task, with authorized scope and observable acceptance criteria.
3. Review a plan before launch: `python3 <skill-dir>/scripts/route.py plan --kind <kind> --complexity <normal|hard> --spec-file <task-file>`. `--kind` is required; use `--kind auto` only when Jev is enabled.
4. For a launch, use an existing Orca Run (`orca orchestration run-create` if none), pass the same `--kind`/`--complexity` and the reviewed `--expected-profile`, and ensure the task specification authorizes the exact work.
5. Exit code `2` means blocked (see `blocked_code`/`blocked_reason`) and exit code `3` means a fresh quota check changed the selection. In both cases nothing was launched: report to the user and do not pick a model or retry on your own.
6. Verify the worker receipt and completion through Orca's lifecycle tools. A plan or accepted launch request alone does not establish completion. Record optional post-task verdicts with `route.py settle --dispatch <id> [--verdict pass|rework|fail]` and summarize them with `route.py trial-report [--since YYYY-MM-DD]`.

## Routing behavior

- Automatic selection compares `primary` and `alternate` in `score` mode (default), or keeps an eligible primary in `fallback_only` mode (`alternate_mode`). When neither primary nor alternate can run, optional `alternate2` and `alternate3` act as ordered fallbacks without entering score comparison. An explicit `--profile` can also select `escalation` or registered `trial_profiles`, subject to quota checks.
- An optional `temporary_chain` overrides a task's candidate chain and `alternate_mode` until its UTC ISO-8601 `until` deadline, then automatically falls back to the base rule.
- `primary_first` keeps an eligible primary at or above its weekly pace threshold (with optional per-pool overrides). `prefer_primary` keeps an eligible primary whenever possible. `budget_multiplier` scales a profile's task budget, `quota_cap_window` checks a provider sub-limit, and `min_remaining_pp_by_pool` enforces raw remaining-percent floors before reserves.
- Reserves reduce available quota (`prorated` shrinks with time to reset; `fixed` deducts the full amount). `session_headroom` sets a 5-hour floor by pool, complexity, and task; near reset it is capped by `near_reset_burn_pp_per_min` (or the guard's session burn rate) plus the guard floor. `fast_mode` toggles fast tier for configured agents (`conditional` checks weekly pace and multiplied budget; `always` applies whenever launchable).
- Quota that is missing, stale, malformed, or inconsistent follows the unknown-data policy. Optional `antigravity_agy_quota` provides a cached fallback via `agy -p /quota` when Orca omits Antigravity buckets; profiles may specify `quota_group` to select an independent bucket group, and unused windows (`100%` remaining with epoch reset) are normalized as full windows. `plan --preview` skips usage refresh and reminder-state writes.
- Use `browser_check`, `browser_flow`, `browser_debug`, and `browser_external` (with `browser` as the legacy external alias) according to each task's capability boundary. Verify each assigned profile's tools and permissions before enabling automatic selection.
- For paired remote Orca hosts configured under `remote_hosts`, pass `--on <host>`, an explicit `--profile`, and a remote `--worktree` (plus `--repo` for `new-child`/`new-top-level`). Remote dispatches never read local quota, skip `fast_mode` and the local guard, and log separately to `remote-usage-log.jsonl`.
- Jev is optional and disabled in the template. Use TypeSafe credentials for automatic classification and keep credentials in private user configuration.

## Opt-in quota guard

- `quota_policy.quota_guard` monitors local dispatches started by this router in configured pools (such as `codex` and `antigravity`), with optional per-pool or per-provider-key burn rates (`default_burn_pp_per_min_by_pool`). An authorized cross-pool handoff requires a viable target in another pool/group, a complete worker handoff report, confirmed exit of the old worker, and a fresh routing check. Keep the worker's context entry available until it settles.
- Inspect monitoring and handoff status with `python3 scripts/quota_guard.py status`. Use `python3 scripts/quota_guard.py --dry-run` to inspect current predictions without starting a monitor or mutating worker state.
- `restore_reminder` can flag when projected unused weekly quota supports restoring a configured scoring weight. Surface `first_in_window: true` to the user. Weight changes are manual.

Run the unit suite with `python3 -m unittest discover -s tests -p 'test_*.py'`. See [README.md](README.md) for setup and privacy guidance.
