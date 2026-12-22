"""One-command customization migration across all known MEOW projects."""

from meow.project.custom.migration import migrate_all


def migrate_command(args, project_dir):
    raise SystemExit(migrate_all(project_dir, check=args.check))


def add_migrate_parser(subparsers):
    parser = subparsers.add_parser(
        "migrate", help="Migrate all remembered MEOW projects and user customizations."
    )
    parser.add_argument(
        "--check", action="store_true", help="Preview without changing files."
    )
    parser.add_argument("--work-dir", "-d", dest="working_dir", default=".")
