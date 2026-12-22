"""argparse wiring for the meow command-line interface."""

import argparse
import re
import sys
from importlib.metadata import version
from urllib.parse import parse_qs, urlparse

from meow.cli.catalog_cli import add_catalog_parsers
from meow.cli.hooks_cli import add_hooks_parser
from meow.cli.kits_cli import add_kits_parser
from meow.cli.mcp_cli import add_mcp_parser
from meow.cli.migrate_cli import add_migrate_parser
from meow.cli.onboard_cli import add_onboard_parser
from meow.cli.schedule_cli import add_schedule_parser
from meow.cli.skills_cli import add_skills_parser
from meow.cli.sync_cli import add_sync_parser
from meow.native.native_cli import add_native_parser
from meow.ui import DEFAULT_PORT

_VISIBLE_COMMANDS = (
    "run",
    "review",
    "plan",
    "status",
    "cancel",
    "worktree",
    "cleanup",
    "resume",
    "ipython",
    "workflows",
    "agents",
    "skills",
    "hooks",
    "sync",
    "migrate",
    "kits",
    "ui",
    "schedule",
    "onboard",
    "mcp",
    "autopilot",
)


# Shortcut -> argv replacing it. `l` has no subcommand of its own; it is
# `run --lint-fix`.
_SHORTCUTS = {
    "r": ("run",),
    "p": ("plan",),
    "rv": ("review",),
    "l": ("run", "--lint-fix"),
    "s": ("status",),
    "x": ("cancel",),
    "c": ("resume",),
    "q": ("queue",),
    "w": ("worktree",),
    "i": ("ipython",),
}

# Easter egg: always parseable, only listed by `--help --fun`.
_FUN_SHORTCUTS = {
    "pounce": ("run",),
    "hunt": ("run",),
    "sniff": ("plan",),
    "stalk": ("plan",),
    "purr": ("review",),
    "lick": ("review",),
    "groom": ("run", "--lint-fix"),
    "scratch": ("run", "--lint-fix"),
    "peek": ("status",),
    "hiss": ("cancel",),
    "wake": ("resume",),
    "herd": ("queue",),
    "nest": ("worktree",),
    "lab": ("ipython",),
}


def _format_shortcuts(shortcuts: dict[str, tuple[str, ...]]) -> str:
    return "  ".join(f"{k}={' '.join(v)}" for k, v in shortcuts.items())


def expand_shortcuts(argv: list[str]) -> list[str]:
    """Rewrite a leading shortcut command into its canonical argv."""
    if argv and not argv[0].startswith("-"):
        target = _SHORTCUTS.get(argv[0]) or _FUN_SHORTCUTS.get(argv[0])
        if target:
            return [*target, *argv[1:]]
    return argv


class _MeowParser(argparse.ArgumentParser):
    """Root parser: expands command shortcuts and the hidden `--help --fun`."""

    def parse_known_args(self, args=None, namespace=None):
        argv = list(sys.argv[1:] if args is None else args)
        if "--fun" in argv and ("--help" in argv or "-h" in argv):
            self.print_help()
            print(f"\ncat shortcuts:\n  {_format_shortcuts(_FUN_SHORTCUTS)}")
            self.exit()
        parsed, rest = super().parse_known_args(expand_shortcuts(argv), namespace)
        choices = [parsed.latest_pypi, parsed.beta, bool(parsed.version)]
        if any(choices) and not parsed.update:
            self.error("--latest-pypi, --beta and --version VERSION require --update")
        if sum(choices) > 1:
            self.error("--latest-pypi, --beta and --version are mutually exclusive")
        if (parsed.update or parsed.check_update) and parsed.command:
            self.error("update options cannot be combined with a command")
        if not (parsed.update or parsed.check_update or parsed.command):
            self.error("a command or --update is required")
        return parsed, rest


class _Version(argparse.Action):
    """`--version` prints the version; `--version X` names a release to install."""

    def __call__(self, parser, namespace, values, option_string=None):
        if values is None:
            print(f"meow {version('meow-harness')}")
            parser.exit()
        setattr(namespace, self.dest, values)


_JIRA_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")


def jira_issue_key(value: str) -> str:
    """An issue key from a key or a Jira issue URL (`.../browse/PROJ-1`)."""
    value = value.strip()
    if not value:  # bare --jira: the latest issue
        return value
    if _JIRA_KEY.fullmatch(value):
        return value.upper()
    if not re.match(r"https?://", value, re.IGNORECASE):
        raise argparse.ArgumentTypeError(f"not a Jira issue key or URL: {value!r}")
    parsed = urlparse(value)
    selected = parse_qs(parsed.query).get("selectedIssue", [])
    for candidate in (*selected, *reversed(parsed.path.split("/"))):
        if _JIRA_KEY.fullmatch(candidate):
            return candidate.upper()
    raise argparse.ArgumentTypeError(f"no Jira issue key in URL: {value!r}")


def web_link(value: str) -> str:
    """An http(s) URL, as given."""
    if not re.match(r"https?://\S+$", value.strip(), re.IGNORECASE):
        raise argparse.ArgumentTypeError(f"not an http(s) URL: {value!r}")
    return value.strip()


class _JiraSources(argparse.Action):
    """Keys or issue URLs; a value with spaces is the run's extra instructions.

    Keep single-issue runs scalar; multiple keys select the supervisor.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        text = [value for value in values if re.search(r"\s", value.strip())]
        if text:
            if getattr(namespace, "request", None) or len(text) > 1:
                parser.error("give the request text once")
            namespace.request = text[0]
        try:
            keys = [jira_issue_key(value) for value in values if value not in text]
        except argparse.ArgumentTypeError as exc:
            parser.error(f"argument {option_string}: {exc}")
        setattr(namespace, self.dest, keys if len(keys) > 1 else next(iter(keys), ""))


class _Request(argparse.Action):
    """Keep request text an earlier `--jira` value supplied."""

    def __call__(self, parser, namespace, values, option_string=None):
        if values is None and getattr(namespace, self.dest, None) is not None:
            return
        setattr(namespace, self.dest, values)


class _InPlaceDelivery(argparse.Action):
    """Select the checkout and whether its verified commit should be pushed."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace.no_worktree = True
        setattr(namespace, self.dest, self.const)


def _add_common_args(parser: argparse.ArgumentParser):
    parser.add_argument(
        "--work-dir",
        "-d",
        dest="working_dir",
        default=".",
        help="Working directory for the harness (default: current directory).",
    )


def _add_feature_args(parser: argparse.ArgumentParser, *, delivery: bool = False):
    parser.add_argument(
        "--name",
        "-f",
        dest="feature_name",
        default=None,
        help=(
            "Feature name used for generated files and as the worktree name "
            "when worktrees are enabled; defaults to a short request name. "
            "Meaningless (and "
            "rejected) with --jira/--lint-fix/--orchestrate, which derive their own "
            "worktree names."
        ),
    )
    worktree = parser.add_mutually_exclusive_group()
    worktree.add_argument(
        "--no-worktree",
        "-n",
        dest="no_worktree",
        action="store_true",
        help="Run in the selected checkout without committing or pushing.",
    )
    if delivery:
        for flag, long_flag, push, description in (
            ("-nc", "--no-worktree-commit", False, "commit without pushing"),
            ("-np", "--no-worktree-push", True, "commit and push"),
        ):
            worktree.add_argument(
                flag,
                long_flag,
                dest="push",
                action=_InPlaceDelivery,
                nargs=0,
                const=push,
                default=None,
                help=(
                    f"Run in the selected checkout and {description} "
                    "after verification."
                ),
            )
    parser.add_argument(
        "--from",
        "-b",
        dest="source_branch",
        default=None,
        help=(
            "Start a fresh worktree from this branch. Requires the main "
            "checkout with worktrees enabled. Does not choose the MR target."
        ),
    )

    if delivery:
        parser.add_argument(
            "--target",
            dest="target_branch",
            default=None,
            help=(
                "PR/MR target branch (default: [delivery].target_branch). "
                "Independent of --from."
            ),
        )


def _add_manual_approval_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--manually-approve-plan",
        "-m",
        dest="manually_approve_plan",
        action="store_true",
        help=(
            "Show the plan after the planner writes it and ask for "
            "approval before the generator implements it. Declining exits "
            "without running the generator. Plain build mode and --jira "
            "only."
        ),
    )


def _add_hidden_parser(
    subparsers: argparse._SubParsersAction, name: str
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=argparse.SUPPRESS)
    subparsers._choices_actions = [
        action for action in subparsers._choices_actions if action.dest != name
    ]
    return parser


def _build_arg_parser() -> argparse.ArgumentParser:  # ruff: ignore[too-many-statements, too-many-locals]
    parser = _MeowParser(
        prog="meow",
        epilog=f"shortcuts:\n  {_format_shortcuts(_SHORTCUTS)}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        nargs="?",
        action=_Version,
        metavar="VERSION",
        help=(
            "Print the installed version; with --update, install exactly that "
            "stable (X.Y.Z) or beta (X.Y.ZbN) version."
        ),
    )
    updates = parser.add_mutually_exclusive_group()
    updates.add_argument(
        "--update",
        "-u",
        dest="update",
        action="store_true",
        help="Install the latest published MEOW release.",
    )
    updates.add_argument(
        "--check-update",
        action="store_true",
        help="Check for an update and report when the installed version is current.",
    )
    parser.add_argument(
        "--latest-pypi",
        action="store_true",
        help=(
            "With --update, install the newest PyPI release, whether beta or "
            "stable (default: the newest stable)."
        ),
    )
    parser.add_argument(
        "--beta",
        action="store_true",
        help="With --update, install the newest beta release.",
    )
    subparsers = parser.add_subparsers(
        parser_class=argparse.ArgumentParser,
        dest="command",
        required=False,
        metavar="{" + ",".join(_VISIBLE_COMMANDS) + "}",
    )

    _add_run_parser(subparsers)
    add_onboard_parser(subparsers)
    add_mcp_parser(subparsers)
    add_schedule_parser(subparsers)
    scheduled = _add_hidden_parser(subparsers, "_scheduled")
    scheduled.add_argument("schedule_id")
    scheduled.add_argument("--wait", metavar="TOKEN")
    _add_common_args(scheduled)
    add_catalog_parsers(subparsers)
    add_skills_parser(subparsers)
    add_hooks_parser(subparsers)
    add_sync_parser(subparsers)
    add_migrate_parser(subparsers)
    add_kits_parser(subparsers)
    ui_parser = subparsers.add_parser(
        "ui", help="Browse workflows, agents, and skills in a local page."
    )
    ui_parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    ui_parser.add_argument("--no-browser", action="store_true")
    _add_common_args(ui_parser)
    for hidden in ("_worker", "_drive"):
        worker_parser = _add_hidden_parser(subparsers, hidden)
        worker_parser.add_argument("run_id")
        worker_parser.add_argument("--nonce", required=True)
        _add_common_args(worker_parser)
    orchestrator_task_parser = _add_hidden_parser(subparsers, "_orchestrator-task")
    orchestrator_task_parser.add_argument("orchestrator_id")
    orchestrator_task_parser.add_argument("task_id")
    orchestrator_task_parser.add_argument(
        "--resume-at",
        dest="resume_at",
        choices=["generate", "review"],
        default="generate",
    )
    orchestrator_task_parser.add_argument("--plan", default=None)
    orchestrator_task_parser.add_argument(
        "--force-disable-tests",
        action="store_true",
        help="Disable tester/test/browser checks; keep lint and build.",
    )
    orchestrator_task_parser.add_argument("--test", action="store_true")
    orchestrator_task_parser.add_argument("--preexisting", action="store_true")
    _add_common_args(orchestrator_task_parser)
    _add_review_parser(subparsers)
    _add_plan_parser(subparsers)
    status_parser = subparsers.add_parser("status", help="Inspect a saved run.")
    status_parser.add_argument("run_id", nargs="?")
    status_parser.add_argument("--verbose", "-v", action="store_true")
    status_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print the retry contract (phase, retryable, next_command) as JSON.",
    )
    _add_common_args(status_parser)
    cancel_parser = subparsers.add_parser(
        "cancel", help="Request a running sprint to stop."
    )
    cancel_parser.add_argument("run_id")
    _add_common_args(cancel_parser)
    cleanup_parser = subparsers.add_parser(
        "cleanup", help="Keep completed results and remove integrated task artifacts."
    )
    cleanup_parser.add_argument("run_id", nargs="?")
    _add_common_args(cleanup_parser)
    worktree_parser = subparsers.add_parser(
        "worktree", help="Inspect and safely clean run worktrees."
    )
    worktree_sub = worktree_parser.add_subparsers(
        dest="worktree_command", required=True
    )
    list_parser = worktree_sub.add_parser("list", help="List saved run worktrees.")
    _add_common_args(list_parser)
    for action in ("inspect", "clean"):
        child = worktree_sub.add_parser(
            action, help=f"{action.title()} a run worktree."
        )
        child.add_argument("run_id")
        _add_common_args(child)
    evaluate_parser = _add_hidden_parser(subparsers, "evaluate")
    evaluate_parser.add_argument("run_id", nargs="?")
    evaluate_parser.add_argument("--compare", action="append", default=[])
    evaluate_parser.add_argument("--verbose", "-v", action="store_true")
    _add_common_args(evaluate_parser)
    resume_parser = subparsers.add_parser(
        "resume", help="Inspect or continue a saved run."
    )
    resume_parser.add_argument("run_id", nargs="?")
    resume_parser.add_argument("--continue", dest="continue_run", action="store_true")
    resume_parser.add_argument(
        "--task",
        dest="task_id",
        help="Blocked orchestration task to reset; requires --continue.",
    )
    resume_parser.add_argument(
        "--request",
        metavar="TEXT",
        help=(
            "Clarified request for a blocked orchestration task; requires --continue."
        ),
    )
    resume_parser.add_argument(
        "--note",
        dest="notes",
        action="append",
        metavar="TEXT",
        help=(
            "Guidance for a paused sprint run, followed from its next step "
            "(repeatable); requires --continue."
        ),
    )
    resume_parser.add_argument(
        "--repair",
        action="store_true",
        help=(
            "Re-baseline resume gates that block a run: adopt the current plan, "
            "config, branch, and workflow, relocate a moved worktree, and "
            "start fresh sessions for missing Claude session references."
        ),
    )
    resume_parser.add_argument(
        "--parked",
        action="store_true",
        help=(
            "Continue every parked run within its retry limit, one after "
            "another, requeue parked queue items, and print a JSON summary."
        ),
    )
    _add_common_args(resume_parser)
    autopilot_parser = subparsers.add_parser(
        "autopilot",
        help="Keep a MEOW run (or any command) going until it succeeds.",
        add_help=False,
    )
    autopilot_parser.add_argument("autopilot_argv", nargs=argparse.REMAINDER)
    detach_parser = _add_hidden_parser(subparsers, "detach")
    detach_parser.add_argument("--log", metavar="FILE", default=None)
    detach_parser.add_argument("detach_argv", nargs=argparse.REMAINDER)
    _add_common_args(detach_parser)
    queue_parser = subparsers.add_parser(
        "queue", help="Queue a task or run queued tasks serially."
    )
    queue_parser.add_argument("request", nargs="?", default=None)
    queue_parser.add_argument("--name", dest="feature_name", default=None)
    _add_common_args(queue_parser)
    docs_update_parser = _add_hidden_parser(subparsers, "docs-update")
    docs_update_parser.add_argument("--since", metavar="REF")
    _add_common_args(docs_update_parser)
    add_native_parser(subparsers, help=argparse.SUPPRESS)
    subparsers._choices_actions = [
        action for action in subparsers._choices_actions if action.dest != "native"
    ]
    subparsers.add_parser("ipython", help="Open the interactive MEOW IPython session.")

    return parser


def _add_run_parser(subparsers: argparse._SubParsersAction) -> None:
    run_parser = subparsers.add_parser(
        "run",
        help=(
            "Plan, implement, and review a request. Use --orchestrate/-o for "
            "complete sprints delivered in one PR, --jira/--gitlab/--github "
            "for issues (plus optional instructions), or "
            "--lint-fix for lint."
        ),
    )
    run_parser.add_argument(
        "--workflow", help="Workflow name (overrides [workflow].default)."
    )
    run_parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Workflow input; repeat for multiple values.",
    )
    run_parser.add_argument(
        "request",
        nargs="?",
        default=None,
        action=_Request,
        help=(
            "Request text (or select --jira, --jql, or --tasks as the source); "
            "with one --jira issue, extra instructions for it."
        ),
    )
    run_parser.add_argument(
        "--plan",
        "-p",
        dest="plan",
        default=None,
        help="Use an existing plan file instead of generating a new one.",
    )
    run_parser.add_argument(
        "--resume-at",
        dest="resume_at",
        choices=["generate", "review"],
        default="generate",
        help=(
            "Plain build mode only. Where to resume the round loop when a "
            "plan already exists (via --plan, or auto-detected in "
            "docs_dir when not given): 'generate' (default) starts with "
            "the generator, same as a fresh sprint. 'review' skips "
            "straight to reviewing the existing code first, and only runs "
            "the generator if the review finds something to fix -- for "
            "continuing a sprint that was interrupted after the generator "
            "already produced code, without re-running it on code that's "
            "already there."
        ),
    )
    run_parser.add_argument(
        "--jira",
        nargs="*",
        action=_JiraSources,
        default=None,
        metavar="KEY|URL",
        help=(
            "Fetch this Jira issue by key or URL (omit KEY for the latest in "
            "[jira].project_key) and build it end to end in a pushed "
            "worktree branch; request text adds instructions. Multiple keys "
            "select orchestration."
        ),
    )
    for provider, label, item in (
        ("gitlab", "GitLab", "issue or merge request"),
        ("github", "GitHub", "issue or pull request"),
    ):
        run_parser.add_argument(
            f"--{provider}",
            type=web_link,
            default=None,
            metavar="URL",
            help=(
                f"Fetch the {label} {item} at URL and build it like --jira; "
                "request text adds instructions. With --orchestrate it is "
                "the objective."
            ),
        )
    run_parser.add_argument(
        "--background",
        action="store_true",
        help="Continue a run in a detached local worker.",
    )
    run_parser.add_argument(
        "--force-disable-tests",
        action="store_true",
        help="Disable tester/test/browser checks; keep lint and build.",
    )
    run_parser.add_argument(
        "--test",
        action="store_true",
        help="Run tests after review, in each sprint when orchestrating.",
    )
    run_parser.add_argument(
        "--lint-fix",
        dest="lint_fix",
        action="store_true",
        help="Run every configured lint command and fix what it finds.",
    )
    run_parser.add_argument(
        "--report-only",
        dest="report_only",
        action="store_true",
        help=(
            "--lint-fix mode only: only run the configured lint commands "
            "and report failures -- apply no fixes and run no agent. Used "
            "by the lint-fix skill wrapper, which fixes what's reported "
            "itself."
        ),
    )
    _add_common_args(run_parser)
    _add_feature_args(run_parser, delivery=True)
    _add_manual_approval_arg(run_parser)
    _add_orchestration_args(run_parser)


def _add_review_parser(subparsers: argparse._SubParsersAction) -> None:
    review_parser = subparsers.add_parser(
        "review",
        help=(
            "Review existing code (and, with --fix, fix it) from a "
            "prompt, --ci, --jira, --gitlab, --github, --branch, or a plan file."
        ),
    )
    review_parser.add_argument(
        "--scope",
        choices=("auto", "project", "diff"),
        default="auto",
        help=(
            "Prompt/Jira scope; project inventories every code area "
            "and skips plan discovery."
        ),
    )
    review_parser.add_argument(
        "--ci",
        action="store_true",
        help="Review the exact GitLab pipeline checkout and emit CI artifacts.",
    )
    review_parser.add_argument(
        "--post-comments",
        choices=("github", "gitlab"),
        help="CI only: post findings using MEOW_GITHUB_TOKEN or MEOW_GITLAB_TOKEN.",
    )
    review_parser.add_argument(
        "--target-ref",
        default=None,
        help=(
            "CI target Git ref (default: refs/remotes/origin/<[delivery]."
            "target_branch>, default: existing dev, otherwise master)."
        ),
    )
    review_parser.add_argument(
        "--artifact-dir",
        default=None,
        help="CI artifact directory (default: .meow/ci-artifacts).",
    )
    review_parser.add_argument(
        "request",
        nargs="?",
        default=None,
        help=(
            "Free-text review prompt/basis. Optional -- with no other "
            "source either, falls back to the latest plan in docs_dir, "
            "then to the git diff/whole project."
        ),
    )
    review_parser.add_argument(
        "--plan",
        "-p",
        dest="plan",
        default=None,
        help=(
            "Review (and, with --fix, loop-fix) this plan's implementation "
            "instead of auto-discovering the latest one."
        ),
    )
    review_parser.add_argument(
        "--jira",
        nargs="?",
        const="",
        default=None,
        type=jira_issue_key,
        metavar="KEY|URL",
        help=(
            "Fetch this Jira issue by key or URL (omit KEY for the latest in "
            "[jira].project_key) and review the current code against what "
            "it asked for."
        ),
    )
    review_parser.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Loop review and fixes to max_rounds (raising if it never "
            "passes) instead of a single report-only pass. Implied when "
            "--review-file is given."
        ),
    )
    review_parser.add_argument(
        "--force-disable-tests",
        action="store_true",
        help="Disable tester/test/browser checks; keep lint and build.",
    )
    review_parser.add_argument(
        "--test",
        action="store_true",
        help="Run tests after an explicit plan review.",
    )
    review_parser.add_argument(
        "--gitlab",
        dest="gitlab",
        default=None,
        metavar="MR-LINK",
        help=(
            "Grade a GitLab merge request's diff. Always read-only -- "
            "there is no local checkout to fix, so this can't be combined "
            "with --fix."
        ),
    )
    review_parser.add_argument(
        "--github",
        dest="github",
        default=None,
        metavar="PR-LINK",
        help=(
            "Grade a GitHub pull request's diff. Always read-only -- "
            "there is no local checkout to fix, so this can't be combined "
            "with --fix."
        ),
    )
    review_parser.add_argument(
        "--branch",
        dest="branch",
        default=None,
        help="Review this local branch's diff against --target.",
    )
    review_parser.add_argument(
        "--target",
        dest="target",
        default=None,
        help="Target branch for --branch (required together with it).",
    )
    review_parser.add_argument(
        "--review-file",
        "-r",
        dest="review_file",
        default=None,
        help=(
            "Resume fixing this existing review file instead of running a "
            "fresh review (auto-detects its flavor; implies --fix)."
        ),
    )
    review_parser.add_argument(
        "--no-worktree",
        "-n",
        dest="no_worktree",
        action="store_true",
        help=(
            "--branch source only: fix in place instead of an isolated "
            "worktree (requires the branch already checked out)."
        ),
    )
    _add_common_args(review_parser)


def _add_plan_parser(subparsers: argparse._SubParsersAction) -> None:
    plan_parser = subparsers.add_parser(
        "plan",
        help="Write a sprint plan for a feature request, without implementing it.",
    )
    plan_parser.add_argument("request", help="Feature request text.")
    _add_common_args(plan_parser)
    _add_feature_args(plan_parser)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be an integer >= 1")
    return number


def _add_orchestration_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--orchestrate",
        "-o",
        action="store_true",
        help="Coordinate full sprints and deliver one reviewed branch and PR.",
    )
    parser.add_argument(
        "--jql",
        default=None,
        metavar="QUERY",
        help="Resolve every Jira issue matching this JQL query.",
    )
    parser.add_argument(
        "--tasks",
        dest="tasks_file",
        default=None,
        metavar="FILE",
        help="Run the tasks listed in this TOML or JSON file; no decomposition.",
    )
    parser.add_argument(
        "--max-parallel",
        dest="max_parallel",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Orchestration sprints at once (default: [orchestrator].max_parallel).",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Orchestration only: save decomposition without executing sprints.",
    )
    parser.add_argument(
        "--no-mr",
        "--no-pr",
        dest="no_pr",
        action="store_true",
        help="Push without opening a PR/MR or verifying its pipeline.",
    )
    parser.add_argument(
        "--fix-non-meow-jobs",
        dest="fix_non_meow_jobs",
        action="store_true",
        help=(
            "Also fix failing pipeline jobs other than meow-review "
            "(never deploy/release/publish/rollback jobs)."
        ),
    )
