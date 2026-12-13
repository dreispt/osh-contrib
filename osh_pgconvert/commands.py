"""``osh db dump-convert`` handler."""

from pathlib import Path

import click
from osh.cli_utils import handler_command
from osh.common import find_project_root
from osh.db import resolve_db_name
from osh.handlers import CommandHandler

from . import core


class DbDumpConvert(CommandHandler):
    """Convert a PostgreSQL dump to a different server major version.

    Rewrites the dump's SQL for the target PostgreSQL version (via the
    ``pgdump-convert`` package) and repacks it as an Odoo-format zip
    backup (``dump.sql`` plus optional ``filestore/`` and
    ``manifest.json``) that Odoo.sh and ``osh db restore`` accept.

    The source can be a backup zip, a plain ``pg_dump -Fp`` .sql file
    (plain or gzip-compressed), stdin (``-``), or a database: pass
    ``--from-db NAME``, or run inside an osh project with no file
    argument to export the project's database. ``--output PATH`` (or
    ``-`` for stdout) picks the destination; without it the name derives
    from the source. By default the result is not validated against a
    server; ``--docker-test`` / ``--docker-import`` optionally load the
    converted SQL into a throwaway ``postgres:<major>`` container —
    SQL only, the filestore is not exercised there.

    \b
      osh db backup db://mydb ./backup.zip --format zip
      osh db dump-convert backup.zip --to 16 --output backup-pg16.zip
      osh db restore backup-pg16.zip    # in the target project; restore
                                       # defaults to the branch database

    ``--filestore`` bundles the project filestore for either database
    source (``--from-db`` or the implicit project database) and fails
    when the runtime cannot provide one.
    """

    _cli_name = "db.dump-convert"

    input = None
    output = None
    output_path = None
    to = 16
    image = None
    db_name = None
    from_db = None
    filestore = False
    docker_test = False
    docker_import = False
    dry_run = False
    allow_restore_errors = False
    force = False

    @click.argument(
        "input",
        required=False,
        type=click.Path(dir_okay=False),
    )
    @click.argument(
        "output",
        required=False,
        type=click.Path(dir_okay=False),
    )
    @click.option(
        "--to",
        default=16,
        type=click.IntRange(min=10),
        metavar="MAJOR",
        help="Intended PostgreSQL major version (default: 16).",
    )
    @click.option(
        "--image",
        default=None,
        metavar="IMAGE",
        help="Full container image to use instead of postgres:<to>.",
    )
    @click.option(
        "--container-db",
        "db_name",
        default=None,
        help="Database name inside the throwaway container (default: odoo).",
    )
    @click.option(
        "--from-db",
        "from_db",
        default=None,
        metavar="NAME",
        help=(
            "Dump database NAME from the project's PostgreSQL environment "
            "instead of reading INPUT (requires an osh project)."
        ),
    )
    @click.option(
        "--filestore",
        is_flag=True,
        help=(
            "Include the database filestore via the project runtime. "
            "Fail if it cannot be exported."
        ),
    )
    @click.option(
        "--docker-test",
        is_flag=True,
        help=(
            "Test the converted dump by restoring it into a throwaway "
            "postgres:<to> container, then remove the container "
            "(requires docker)."
        ),
    )
    @click.option(
        "--docker-import",
        is_flag=True,
        help=(
            "Import the converted dump into a postgres:<to> container "
            "and leave it running for inspection (requires docker)."
        ),
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Report what would run without doing it.",
    )
    @click.option(
        "--allow-restore-errors",
        is_flag=True,
        help=(
            "Continue past SQL statement errors in Docker "
            "(default: stop at the first error)."
        ),
    )
    @click.option(
        "--output",
        "output_path",
        type=click.Path(dir_okay=False),
        metavar="PATH",
        help="Write the converted ZIP to PATH (use - for stdout).",
    )
    @click.option(
        "--force",
        is_flag=True,
        help="Replace an existing output file.",
    )
    def run(self):
        if self.docker_test and self.docker_import:
            raise click.UsageError(
                "--docker-test and --docker-import are mutually exclusive"
            )
        docker = (
            "test" if self.docker_test else "import" if self.docker_import else None
        )
        if not docker and (
            self.image is not None
            or self.db_name is not None
            or self.allow_restore_errors
        ):
            raise click.UsageError(
                "--image, --container-db and --allow-restore-errors require "
                "--docker-test or --docker-import"
            )
        base = find_project_root()
        src = None if self.from_db else self.input
        from_db = self.from_db
        positional_output = self.output
        if from_db:
            # No input is read, so the first positional is the OUTPUT.
            if self.output is not None:
                raise click.UsageError("with --from-db only one output path is allowed")
            positional_output = self.input
            if base is None:
                raise click.ClickException(
                    "--from-db requires an osh project (run 'osh init' "
                    "first or cd into the project)."
                )
        elif src is None:
            if base is None:
                raise click.ClickException(
                    "Nothing to convert: pass a backup file or "
                    "--from-db NAME, or run inside an osh project to "
                    "export its database."
                )
            from_db = resolve_db_name(base, verbose=False)
            if not from_db:
                raise click.ClickException(
                    "Could not resolve this project's database; pass "
                    "--from-db NAME explicitly."
                )
        elif src != "-" and not Path(src).is_file():
            raise click.ClickException(f"{src} is not a file")
        if self.filestore and from_db is None:
            raise click.UsageError(
                "--filestore only applies to a database source "
                "(--from-db or the project's database)"
            )
        if positional_output is not None and self.output_path is not None:
            raise click.UsageError(
                "Specify the output only once (positional OUTPUT or --output)."
            )
        output = self.output_path or positional_output
        if output is None:
            if from_db is not None:
                output = Path.cwd() / f"{from_db}-pg{self.to}.zip"
            elif src == "-":
                output = "-"
            else:
                path = Path(src)
                stem = path.name[:-7] if path.name.endswith(".sql.gz") else path.stem
                output = path.with_name(f"{stem}-pg{self.to}.zip")
        options = dict(
            image=self.image or f"postgres:{self.to}",
            db_name=self.db_name or "odoo",
            docker=docker,
            target_version=self.to,
            dry_run=self.dry_run,
            allow_restore_errors=self.allow_restore_errors,
            force=self.force,
        )
        if from_db is not None:
            core.convert_db(
                self.ctx,
                base,
                from_db,
                output,
                include_filestore=self.filestore,
                **options,
            )
        else:
            core.convert(src, output, **options)


dump_convert = handler_command("dump-convert", DbDumpConvert)
__all__ = ["DbDumpConvert", "dump_convert"]
