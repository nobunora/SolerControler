# AGENTS.md

Read this first. Keep work evidence-based, small, and reviewable.

## Defaults

- Use PowerShell 7 (`pwsh`) unless it fails.
- Start with `git status --short`, shallow listings, and `rg`.
- Before considering or proposing any implementation, query the CodebaseMemory index for the relevant symbols, call paths, dependencies, and architecture. Confirm the index is `ready`; refresh it when repository changes are not yet reflected. Use focused file reads and `rg` to verify CodebaseMemory findings, especially for files reported as partially parsed or excluded.
- Before deleting an unused candidate, changing a low-confidence call edge, or consolidating similar code reported by CodebaseMemory, read `docs/current/agent/codebase_memory_triage_and_maintenance_ja.md`. A graph result is a lead, not permission to edit. Do not change readable production code merely to increase graph confidence, and do not consolidate intentional domain/backend/standalone/test boundaries based on similarity alone.
- When `.codebase-memory/graph.db.zst` is present, read `docs/current/agent/codebase_memory_shared_graph_usage_ja.md` before refreshing or committing the shared graph. Use it as the common exploration baseline when it is fresh for the current source-bearing state. Do not re-index solely because committing the generated artifact advanced `HEAD`, and never hand-edit the binary graph.
- Open only the files and line ranges needed for the task.
- Do not scan all docs, all source, generated files, caches, logs, or artifacts.
- Prefer focused tests near the changed code.
- Before running any tests, invoke the `code-quality-audit` Skill and complete the applicable mandatory checks fixed in `docs/current/ops/QUALITY_GATE_JA.md` and `scripts/pre_release_local.ps1`. Python typing uses mypy; exploratory ty/deptry/ad-hoc tsc and the proposed energy-plan boundary are excluded from the release gate for the documented reasons. Triage findings before test execution; fix only verified issues.
- Ruffはlint（`python -m ruff check .`）だけに使用する。formatterの実行、format checkの追加、Ruffによる一括整形は行わない。

## CodebaseMemory Lifecycle

- CodebaseMemory is on-demand only. Keep its Codex MCP registration disabled. Use `C:\tools\nodejs\codebase-memory-mcp.cmd cli` for necessary queries; batch related queries in one short operation when supported.
- Keep `auto_index=false`, `auto_watch=false`, `watcher_enabled=false`, `watch_non_git=false`, and `ui_enabled=false`. Do not start idle servers, automatic indexing, watchers, or persistent background daemons. A temporary daemon started by a necessary CLI call is allowed only for that operation and must be stopped afterward.
- The approved roots are `C:\VSC\SolerControler` and `C:\VSC\SolerControler-hems-mock`. Respect native `allow-root` and each root's `.cbmignore`; do not register their parent directory or unrelated repositories. Preserve implementation, entry points, directly related tests, and current contracts within the selected scope.
- Check daemon/session ownership before use and serialize operations across sessions. If another task is using CodebaseMemory, wait. Do not restart it merely because an MCP connection closed.
- Confirm `index_status=ready` and freshness before relying on a graph. After implementation, test, active-rule, or `.cbmignore` changes, explicitly refresh the affected approved index; automatic refresh is disabled. Verify the relevant symbols, CLI, and tests are present. Follow the shared-graph rules above and do not refresh again solely because an artifact-only commit advanced `HEAD`.
- After the operation, stop only CodebaseMemory processes created by that operation, including any daemon it started. Preserve processes owned by another active task and confirm the owned processes have exited.
- If the tool is unavailable or the target is outside the approved roots, record the tool/scope gap and continue with targeted `rg` and source reads. Do not enable persistent MCP registration, a background server, or broader roots as a workaround.
- Detailed scope and shared-artifact handling: `docs/current/agent/codebase_memory_shared_graph_usage_ja.md`.

## Change Style

- Make the smallest meaningful change that fixes the verified cause.
- Keep one logical unit per patch: do not mix fixes, refactors, formatting, and cleanup.
- Follow existing names, boundaries, data fields, env keys, and error handling.
- Do not add dependencies or change external contracts without user approval.
- Leave no debug code, temporary bypasses, or commented-out code.

## Performance-Sensitive Read Paths (Mandatory)

For dashboard, API, reporting, history, and other user-facing read paths:

- Before implementation, write down the end-to-end request/data path (browser or caller -> HTTP endpoint -> service -> storage). Check the whole page/workflow, not only the edited function.
- Treat request count, backend reads, serialized bytes, and cache behavior as part of correctness. A functionally correct change that duplicates the same payload or scans unnecessary history is not complete.
- Initial/default views must fetch only the data required to render that view. Do not synchronously load all history when history can be loaded after explicit navigation.
- Do not both embed and fetch the same bootstrap payload unless the design explicitly requires revalidation, the embedded copy is rendered before the fetch completes, and a regression test proves there is no redundant blocking transfer.
- Separate bootstrap/current data from historical/bulk data when their access patterns differ. Prefer precomputed/materialized read models for data that changes on scheduled jobs but is read frequently.
- Static assets must use a resource-appropriate cache policy. Do not apply HTML/API `no-store` policy to versioned JS/CSS. Version immutable assets and test their ETag/cache behavior.
- Any fallback that reads the primary database must be bounded and observable. Never hide an unbounded history scan behind a normal bootstrap endpoint.
- For dashboard/read-path PRs, add or update regression tests for the relevant performance contract. At minimum, test initial request count and lazy history behavior when those paths are changed; test ETag/cache behavior when caching is changed; test that precomputed fast paths do not hit the database when an artifact is present.
- In the PR description, report the before/after request path and identify expected changes in request count, compressed transfer size, backend reads, and cache hits. If production-only measurements are required, record them as a deployment validation task rather than guessing.
- If historical or bulk source data can be rewritten outside the normal recent-data window, document how the materialized history is invalidated or rebuilt. Incremental snapshots must not silently make older corrected data permanently stale.
- Before adding or changing a dashboard card, read `docs/current/architecture/DASHBOARD_CARD_FORMAT_JA.md`.

## Historical Failure Protected Regions (Mandatory)

- Before changing a symbol or constant listed in `docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md`, read that document and the cited commit evidence.
- Comments containing `HISTORICAL_FAILURE_LOCK` are operational constraints. Do not refactor, simplify, rename, or change the behavior below the comment without explicit user approval and a regression test for the historical failure.
- If a requested change touches a protected region, record the affected lock, the historical failure it prevents, and the additional validation in the change description before editing.
- Do not remove a lock comment because the current tests pass. Update the protection document and its guard test only when the protected contract is intentionally retired or replaced.

## Production Operations (Mandatory)

- Before each release or recovery, read `docs/current/ops/DEPLOYMENT_FAILURE_RULES_JA.md` and use the `solar-production-deployment` Skill. The canonical gate displays these rules, records their hash, and checks isolated Python prerequisites. Never promote skipped checks or unperformed browser acceptance to PASS.

- **Human approval gate:** do not merge a PR or execute any production deployment/mutation until the user explicitly approves that action in the current conversation. A PR body, TODO, prior approval, Codex comment, successful validation, or instruction to "check/prepare" is not deployment approval. Validation and read-only inspection may proceed when requested, but stop before the mutating step.
- Before every production deployment, read and follow `docs/current/ops/PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md` in full. Its validation, safe-resume, verification, and stop conditions are mandatory; do not rely on memory or a previous run.
- Follow the fixed execution paths and prohibited procedures in section 0 of that runbook before generating deployment commands. Preserve the runtime layout and explicitly choose the approved scope; never escalate a dashboard/forecast request to a full/control deployment to bypass a rejected command.
- Do not handcraft build commands, reuse a mutable `latest` tag as deployment evidence, or combine manual build/job/import/backup skip flags for recovery. Use the canonical wrapper with the original `-StatePath` and `-Resume` after read-only reconciliation. `-SkipPreRelease` requires a passed same-commit preflight with all mandatory checks successful, or a successful same-state pre-release stage.
- An outer timeout, a local quoting/parsing error, or a failed SOC read is not permission to repeat a running build, data mutation, or physical settings round-trip. Verify the exact cloud execution and restoration first; repair the failing boundary without adding blind retries.
- For production deployment or interrupted-deployment recovery, use the `solar-production-deployment` Skill; its judgment boundaries are part of this repository's operating procedure.
- For every production deployment, validation, data import, backup, or Cloud Run Job execution, use the repository scripts below. Do not reconstruct equivalent `gcloud` or credential-bearing commands ad hoc.
- Before a production deployment, run `pwsh -NoProfile -File scripts/deploy_production_from_env.ps1 -ValidateOnly`.
- Prefer `pwsh -NoProfile -File scripts/production_deployment_gate.ps1 -RunPreRelease` as the single pre-deployment gate; it creates a local backup, runs security/validation checks, and records non-sensitive results under `artifacts/deployment_state/`.
- Deploy with `pwsh -NoProfile -File scripts/deploy_production_from_env.ps1` only after validation and relevant tests pass.
- Pass `-StatePath artifacts/deployment_state/production-<timestamp>.json` to the deployment wrapper. On interruption, resume with the same path and `-Resume`; only stages explicitly marked `success` may be skipped. `running` is inconclusive, not success.
- Import KP-NET data with `scripts/run_kpnet_import_from_env.ps1`, run Drive backup with `scripts/run_drive_backup_cloud_from_env.ps1`, and execute a production job with `scripts/run_cloud_job_from_env.ps1`.
- For a daily actual-versus-forecast review, run `scripts/run_kpnet_import_from_env.ps1` first, then `scripts/run_kpnet_soc_gap_report.ps1 -SkipDownload`. Do not rebuild this workflow with direct credential or cloud commands.
- For the monthly comparison with TEPCO bills, use the `solar-tepco-bill-comparison` Skill (`skills/solar-tepco-bill-comparison/SKILL.md`). After the month's bill has been entered in the spreadsheet, run `pwsh -NoProfile -File scripts/run_tepco_bill_comparison_from_env.ps1` once (about 20 seconds, read-only). If it reports that the bill is not in the sheet yet, rerun after the bill is entered; do not schedule it automatically.
- Read project IDs, regions, resource IDs, account identifiers, and other deployment settings from the Git-ignored `.env` through `scripts/production_env.ps1`. Keep credentials and sensitive identifiers out of commands, tracked files, reports, and chat output.
- Run `python scripts/security_check.py` before committing or pushing production-operation changes. Confirm `.env` remains ignored and unstaged.
- Lower-level scripts and direct cloud commands are for focused diagnosis only. Do not use them for a production mutation unless the canonical wrapper cannot perform the task; record the reason and preserve the same `.env`/secret-handling rules.

## Local Keys and Credentials (Do Not Delete)

- The Git-ignored keys and credentials below are in active use. Never delete, move, rename, regenerate, or "clean up" them, even when they look like old diagnostics or verification data: `.env`, everything under `artifacts/private/`, and everything under `artifacts/analysis/iphone_soc_proxy/` (certificates, private keys, VPN keys/config including the QR image, SOC API credentials).
- A folder that contains `DO_NOT_DELETE.txt` is protected together with its whole subtree. Read the marker before any cleanup of `artifacts/`. `scripts/cleanup_artifacts.py` skips these folders (`app/backup/artifacts.py`); do not remove that exclusion.
- They cannot be restored from Git. Keep their contents out of commands, tracked files, reports, and chat output.

## Trouble Response

- Before investigating a failure (weather forecast unavailable, KP-NET not responding, missing plan, SOC read failure, Firestore/GCS outage, and similar), changing failure handling, or answering whether the system continues or stops, read `docs/current/ops/TROUBLE_RESPONSE_JA.md`. It lists the current automatic reaction, effect, and recovery for each trouble.
- When a change alters any reaction, retry count, or schedule listed there, update that document in the same change.
- Do not add a lock, gate, or stop condition that has no automatic release, and do not stop a whole job for a minor or partial failure (user instruction, 2026-12-26). Prefer degrade-and-continue with a log line. Give every lock an expiry tied to a real bound such as the job timeout. A retry must leave the first attempt unchanged and fit inside the existing time limit. Stopping is justified only when continuing could write to the device twice or corrupt saved data; record that reason in the change.
- This rule does not authorize editing a `HISTORICAL_FAILURE_LOCK` region; those still need explicit user approval.

## Subagents

- Use subagents only when they reduce total work.
- Treat each subagent as a brilliant specialist with very short memory.
- Give each subagent a role, exact scope, files or commands to inspect, expected output, and stop condition.
- Parent must not repeat the same exploration, implementation, or verification; parent only integrates results and resolves conflicts.
- Close each subagent as soon as its task is complete.

## More Rules

- Token and exploration rules: read `docs/current/agent/codex_token_usage_rules.md` only when the task needs broad code search, MCP/tool exploration, subagents, or simulation loops.
- Design and refactor judgment: read `docs/current/agent/agent_working_rules.md` only when changing architecture, splitting work across subagents, or when a patch would touch several files.
- AI Pwsh Bridge command-generation and Markdown authoring rules: read `docs/current/agent/ai_pwsh_bridge_usage_rules.md` before generating executable bridge commands, patching Markdown through PowerShell, or handling LF/CRLF warnings.
- Skill authoring rules: read `docs/current/agent/skill_creation_rules.md` before creating or modifying a reusable Skill.
- Report template: read `docs/current/agent/report_template.md` only after the user explicitly asks for a report.
- Do not create milestone reports or files under `docs/completed/reports/` unless the user explicitly asks.

## Bounded Verification Mode

Use **Bounded Verification Mode** defined in `AGENTS.md`.

This is primarily a verification task, not an implementation or architecture task.

### Goal

Execute, test, observe, measure, diagnose, and report the current implementation.

Do not independently redesign the implementation.

### Discovery

1. Start with:
   - `git status --short`
   - `git diff --name-only`
   - relevant `git diff`
2. Identify the changed or failing symbols.
3. Use **CodebaseMemory first** as a routing map for those symbols:
   - definition
   - direct callers
   - direct callees
   - directly associated tests
   - immediate dependency boundary
4. Keep CodebaseMemory exploration to the target symbols plus **one graph hop** unless concrete failure evidence requires more.
5. Do not dump large graph neighborhoods or read the raw graph database merely for context.

### Focused source reads

There is no numeric limit on source/config files needed to investigate or implement an authorized change.

Only open an additional file when justified by evidence such as:

- failing test
- stack trace
- compiler diagnostic
- runtime error
- direct import
- direct call
- relevant CodebaseMemory edge

Use targeted ranges rather than full-file reads whenever possible.

### Evidence hierarchy

Use:

1. runtime behavior / measurements
2. test results
3. compiler / type / lint diagnostics
4. targeted source inspection
5. CodebaseMemory

CodebaseMemory is navigation evidence, not final proof.

### Modification

Do not perform:

- architecture changes
- refactoring
- cleanup
- dependency upgrades
- unrelated fixes
- formatting sweeps

unless explicitly authorized.

If a local fix is explicitly permitted, keep it minimal and rerun the failing check immediately afterward.

### Report

Return:

#### Result

`PASS`, `FAIL`, or `INCONCLUSIVE`

#### Checks performed

#### Expected

#### Observed

#### Failure evidence

#### CodebaseMemory queries

Only the relevant queries/results used for navigation.

#### Additional files read

Files beyond changed files and directly relevant tests.

#### Files modified

#### Residual risks

#### Recommended next action

Exactly the smallest useful next action.

Keep logs and quoted code to the minimum necessary to support the result.
