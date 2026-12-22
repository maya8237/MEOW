# CLI guide

Use `meow COMMAND --help` for flags. Guides: [runs](RUNS.md), [orchestration](ORCHESTRATION.md),
[UI](UI.md), [configuration](INTEGRATIONS.md), [workflows](WORKFLOWS.md).

## User commands

| Command | Purpose |
|---|---|
| `meow run` | Plan, implement, verify, review, and deliver a feature |
| `meow plan` | Plan without implementation |
| `meow review` | Review existing code; `--fix` enables fixes |
| `meow status [ID]` | Inspect the latest or named run; `--verbose` includes evidence, `--json` the [retry contract](RUNS.md#managed-runs) |
| `meow resume [ID]` | Inspect; `--continue` resumes (`--note TEXT`, repeatable, redirects its next step), `--repair` re-baselines blocked gates, `--parked` continues every parked run (JSON summary; exit 0 settled, 75 pending, 1 blocked or retries exhausted) |
| `meow cancel ID` | Cooperatively stop a run, preserving recovery state |
| `meow autopilot` | [Run until success](RUNS.md#autopilot); `loop`, `stop`, `status`, `resume` |
| `meow worktree` | List, inspect, or safely clean owned worktrees |
| `meow cleanup [ID]` | [Keep results and remove integrated task artifacts](CLEANUP.md) |
| `meow detach [--log FILE] -- CMD...` | Detach a command; returns PID and log JSON |
| `meow queue ["request"]` | Add a request, or process pending requests serially |
| `meow workflows` / `meow agents` / `meow kits` | Inspect, eject, validate, diff, or explicitly migrate TOML definitions (`migrate --check` previews); `kits` installs [git-hosted ones](KITS.md) |
| `meow skills sync`, `hooks sync`, `sync` `[--scope S] [--check]` | Register custom skills, [hooks](HOOKS.md), agents, and JS workflows with Claude Code; `--check` only reports; the plugin runs `sync --auto` [at startup](CUSTOM.md#claude-code-registration) |
| `meow migrate [--check]` | [Migrate all remembered projects and user customizations](CUSTOM.md#migration); `--check` previews |
| `meow ui` | Read-only catalog, session history, and docs |
| `meow schedule` | Add, list, edit, or cancel a one-shot trigger |
| `meow onboard` | [Configure a project without prompts](ONBOARDING.md); optional integration/feature flags |
| `meow mcp PROVIDERS` | Register user-scope MCP servers without changing project configuration |
| `meow ipython` | Interactive command session |

`mw` aliases `meow`. Shortcuts: `r` run, `p` plan, `rv` review, `l` lint (`run --lint-fix`),
`s` status, `x` cancel, `c` resume, `q` queue, `w` worktree, `i` ipython.

## Common options

All public commands accept `--work-dir PATH` (`-d`); native helpers also accept
`--working-dir`. Artifacts default to `.meow/plans/` unless `docs_dir` is set.

`meow --update` (`-u`) is the recommended way to update an installed MEOW
setup. It installs the newest stable release on PyPI, never a branch tip
(`--latest-pypi`: newest beta or stable; `--beta`: newest beta;
`--version X.Y.Z[bN]`: exactly that version, even older; at most one); it
cannot accompany a project command. It installs that version's
checksum-verified wheel from the package index into a venv built by the newest
Python 3.12+ found. The installer registers the plugin before switching
launchers in `~/.meow/bin`; config, caches, and earlier runtimes are retained.
By contrast, `pip install -U meow-harness` upgrades only the Python environment
that pip targets and does not update the managed runtime or launcher.
Failures return nonzero. Keep runtimes used by workers/schedules. Rerun the installer
for setup prompts or editable-install migration; remove obsolete launchers shadowing PATH.
After installing, it lists the onboarding options added since the previous
version, read from the new release, and suggests `/meow:onboard` in each project.
It checks no project, so options already configured are still listed. Listing is
best-effort and skipped for checkout installs. In a terminal it then offers Bun's
shared dependency store once and migrates registered repos in the background.
Public commands warn on stderr when PyPI has a newer version (betas count only when a beta is installed), silently ignoring network failures; `--check-update` also reports the installed version when it is current.
Internal workers skip this check.

## Build and plan

```bash
meow run "Add a dark mode toggle" --name dark-mode
meow plan "Add a dark mode toggle" --name dark-mode
```

Normal runs use a worktree and commit/push after verification.
`-n` / `--no-worktree` uses the selected checkout without committing or pushing;
`-nc` / `--no-worktree-commit` commits without pushing; `-np` / `--no-worktree-push` commits/pushes. These options are exclusive.
Omit `--name` to derive a short request name. `--from BRANCH` (`-b`) selects the starting branch.
`--from` chooses the start in a new worktree. An existing linked worktree selected with `-d PATH` is used directly, without `--from`. `--target` overrides `[delivery].target_branch` (auto-onboarded to existing `dev`, otherwise `master`). Targets survive resume; [MR/pipeline options](PIPELINE.md).
`--plan PATH` supplies a plan; `--resume-at review` reviews existing work first.
`--manually-approve-plan` (`-m`) pauses before implementation; plan-only rejects it.
[`--jira KEY|URL`, `--gitlab URL`, `--github URL`](RUNS.md#fetched-sources-and-lint-fix) build an issue/MR/PR; request text adds instructions.
`--background` detaches a run and rejects manual approval and lint-fix. First use onboards the
project; checks and review precede commits and pushes. See [runs and recovery](RUNS.md), [test selection](VERIFICATION.md).

## Multi-sprint runs

```bash
meow run --orchestrate "Add SSO and audit logs" --max-parallel 3
meow run --jira PROJ-1 PROJ-2 "Share one migration"
meow run --jql "project = PROJ"
meow run --tasks tasks.toml --dry-run
meow resume ID --continue --note "Use the v2 API"
meow resume ORCH_ID --continue --task T --request "Updated request"
```

Task files, JQL, and multiple Jira keys select orchestration automatically; request text beside
any source adds instructions. `-o` selects it explicitly; `--max-parallel N` limits concurrent
sprints, `--dry-run` saves the decomposition, and `--no-mr` skips opening an MR.
Local edits require explicit `--from BRANCH`; execution uses an isolated worktree.
See [ORCHESTRATION.md](ORCHESTRATION.md) for sources, flags, delivery gates, and recovery.
Exit code 3 means delivered but `MR not opened` (manual link in output); 0 settled,
75 parked or retryable (`MEOW_RETRY`), 1 blocked or retries exhausted (`MEOW_BLOCKED`),
130 interrupted. `meow status ID --json` and `meow resume --parked` drive unattended
continuation ([managed runs](RUNS.md#managed-runs)); `[run]` keys: [INTEGRATIONS.md](INTEGRATIONS.md#run-retry-ladder).

## Review

Select one source: prompt, `--jira [KEY|URL]`, `--gitlab URL`, `--github URL`,
`--branch BRANCH --target TARGET`, `--plan PATH`, `--review-file PATH`, or `--ci`;
prompt text beside another (not `--ci`) adds focus. None: latest plan, else diff/project.

Reviews are report-only unless `--fix` is given; remote MR and CI sources
reject fixes. Fix loops stop at `max_rounds`. Branch reviews use a worktree;
`--no-worktree` requires the branch already checked out. Other sources review
the selected checkout and permit pending changes.

`--scope project` covers every inventoried area, including frontend/backend,
despite pending changes or an existing plan. Prompt/Jira reviews also accept
`diff` or `auto`; whole-project wording such as "from 0" selects project scope.
Project verdicts require grounded, current `COVERAGE:` records; local PASS also needs
current lint/test/build evidence (remote reviews use their diff only).

`--review-file PATH` (`-r`) always resumes fixes for prompt/plan reviews.
Pass the original prompt for prompt reviews; rerun remote/branch sources instead.
A new focus requires fresh review; project wording widens an earlier diff scope.
Explicit `--plan PATH --test` enables tester mode; other review sources reject it.
Reports use helper-generated paths: plan reviews are `<plan>-review.md`;
others are `<flavor>.<8-hex-id>.review.md`.

### Scheduling a run

```bash
meow schedule add --at "2026-12-01T09:00:00+02:00" -- run "Add a dark mode toggle" --name dark-mode
meow schedule list --work-dir /project
meow schedule edit ID --at "10:00" --work-dir /project
meow schedule cancel ID --work-dir /project
```

Times must be future; `HH:MM` is the next local one. Windows Task Scheduler needs
login; Linux uses systemd if available. Else (or `MEOW_SCHEDULER=process`) a waiter
process fires it; reboot/logout loses it (`edit` re-arms). Missed OS triggers run late.
Keep the registered project/runtime paths and scheduler credentials available.

Only `run` may follow `--`; scheduling rejects manual approval, lint-fix,
background, and source-branch selection. In-place options retain their usual
commit/push behavior.
State and logs live in `.meow/schedules/`. Editing preserves the frozen recipe
and ID; only pending schedules are editable, with rollback on OS-update failure.
Cancellation removes the trigger; stop an already-started run via run/session controls.
`/meow:schedule` uses this helper.

## Definitions and checks

Select workflows with `--workflow NAME`; repeated `--input name=value` supplies
strings (last value wins). Default selection, scopes, schemas, catalog commands,
and resume rules are in [WORKFLOWS.md](WORKFLOWS.md).

Quality concerns cite paths, evidence, impact, and follow-up; they are advisory,
deduplicated per run, and visible in verbose status. There is no numerical score.
Browser checks and server lifecycle are [configured separately](INTEGRATIONS.md#browser-tester-providers).

## Native and CLI skill modes

`/meow:run` defaults to CLI; plan/review/lint default to native.
Orchestrator task sprints remain detached CLI workers. Native integrations use
session-connected MCP tools; CLI uses configured launchers.
Named workflow trees execute through CLI. Onboard/customize configure
the project rather than provide execution engines.

Native `review-checks --background` starts durable verification; `--status`
returns evidence/log paths. `native verdict` enforces checks and scope coverage.
`prompt`, `custom`, and `run review` accept `--host codex` (or actual
host) and repeated `--available-model ID`. Unsupported models return null to
inherit the host model, with fallback metadata. See the [native protocol](../skills/_shared/native-mode.md).

## CI review

`meow review --ci` reviews a detached checkout matching `CI_COMMIT_SHA` against
`refs/remotes/origin/<target>` (`[delivery].target_branch`, existing `dev` or `master`).
Review uses local Git history without MCP and defaults to report-only.
Use [the template](../templates/gitlab-ci-review.yml) for detached MR pipelines and
non-target branch pushes. Fetch full history and the target without moving HEAD.
Merged-result/tag/other pipelines, `--fix`, `--test`, and `--no-worktree` are rejected.
MR descriptions supply the brief; pushes review the diff. Supply masked SDK credentials.
`--target-ref REF`, `--artifact-dir PATH`, and an existing `--plan PATH` are supported.
Upload `.meow/ci-artifacts/review.md` and `verdict.json` even on failure.
Exit: 0 PASS, 1 FAIL, 2 infrastructure/unverified.

Add `--post-comments gitlab` with masked `MEOW_GITLAB_TOKEN` (`api` scope and comment
access), or `--post-comments github` with `MEOW_GITHUB_TOKEN` (Pull requests write). See
[the integration skill](../skills/integrate-ci-review/SKILL.md) for CI variables.
Posting mode requires an MR event and validates added/deleted-line locations and remote revisions. Existing comments inform the review; matching inline notes
(reworded, or open with a moved line) are skipped on reruns. Open threads meow
started (marked `<!-- meow-review -->`) that the reviewer finds fixed are resolved
with a "Resolved: reason" reply, or "✅ Solved: reason" if resolving is refused.
Unreadable history or a moved PR/MR head exits 2. Other publishing failures keep the PASS/FAIL exit code and appear as
`comments_error` in `verdict.json`; partial publishes can leave notes posted.

## Maintainer and internal commands

- `meow docs-update`: prose updates on a clean delivery target branch. First use
  `--since REF`, then commit docs and `docs/.meow-docs-update.json` together;
  later runs use that baseline. It reports changes without committing/pushing.
- `meow native`: deterministic JSON helpers for skill authors/debugging.
- `meow evaluate`: read-only harness evaluation over saved runs.
- `meow _worker`: private implementation detail for automatic background runs.
- `meow _orchestrator-task`, `meow _scheduled ID`: private task and schedule workers.
