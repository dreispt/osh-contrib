"""Tests for the ``osh db dump-convert`` command."""

import errno
import gzip
import io
import json
import shutil
import subprocess
import tarfile
import zipfile

import pgdump_convert.core as pgc
import pytest
from click.testing import CliRunner

import osh_pgconvert.core as core
from osh_pgconvert.commands import dump_convert


def _cp(args, rc=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr=stderr)


def _fake_docker_with_server(version_num):
    """Fake ``docker`` whose throwaway PostgreSQL answers
    ``SHOW server_version_num`` with *version_num*; records every call
    so tests can assert on the docker traffic. All other commands
    succeed silently.
    """
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if "SHOW server_version_num" in args:
            return _cp(args, stdout=version_num)
        return _cp(args)

    return fake_run, calls


def _make_backup(path):
    """Write a minimal Odoo-format zip backup at *path*."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "dump.sql",
            "-- dump header\n"
            "\\restrict ABC123\n"
            "CREATE TABLE res_partner(id int);\n"
            "\\unrestrict ABC123\n"
            "-- PostgreSQL database dump complete\n",
        )
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "odoo_dump": "1",
                    "db_name": "vinha",
                    "pg_version": "18.6",
                    "version": "19.0",
                }
            ),
        )
        zf.writestr("filestore/ab/cd", "attachment-bytes")


def test_dump_convert_repackages_backup(tmp_path):
    """A user converts a PG18 Odoo backup zip for a PG16 target.

    The converted zip keeps the filestore and manifest, its dump.sql is
    the re-dumped output without \\restrict lines, and the manifest's
    pg_version reflects the target server.
    """
    src = tmp_path / "backup.zip"
    out = tmp_path / "backup-pg16.zip"
    _make_backup(src)

    result = CliRunner().invoke(dump_convert, [str(src), str(out), "--to", "16"])

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "dump.sql" in names
        assert "manifest.json" in names
        assert "filestore/ab/cd" in names
        assert zf.read("filestore/ab/cd") == b"attachment-bytes"
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["pg_version"] == "16"
        assert manifest["version"] == "19.0"
        dump = zf.read("dump.sql")
    assert b"CREATE TABLE res_partner" in dump
    assert b"\\restrict" not in dump
    assert b"\\unrestrict" not in dump


def test_dump_convert_dry_run_needs_no_docker(tmp_path, monkeypatch):
    """--dry-run reports the plan without requiring docker or running it."""
    src = tmp_path / "backup.zip"
    _make_backup(src)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: None)  # docker absent

    result = CliRunner().invoke(dump_convert, [str(src), "--to", "16", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "convert" in result.output.lower()


# --- plain SQL input -------------------------------------------------------


def test_dump_convert_accepts_plain_sql_file(tmp_path):
    """A plain pg_dump -Fp .sql file converts like a zip's dump.sql.

    The output zip carries the re-dumped SQL and no manifest/filestore,
    since a bare SQL file has neither.
    """
    src = tmp_path / "dump.sql"
    src.write_text(
        "-- plain pg_dump\n"
        "\\restrict KEY1\n"
        "CREATE TABLE res_users(id int);\n"
        "\\unrestrict KEY1\n"
    )
    out = tmp_path / "dump-pg16.zip"

    result = CliRunner().invoke(dump_convert, [str(src), str(out), "--to", "16"])

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        assert "dump.sql" in zf.namelist()
        assert "manifest.json" not in zf.namelist()
        dump = zf.read("dump.sql")
    assert b"CREATE TABLE res_users" in dump
    assert b"\\restrict" not in dump


def test_dump_convert_rejects_custom_format_dump(tmp_path):
    """A pg_dump -Fc file fails with a clear error, not a psql failure."""
    src = tmp_path / "dump.pgdump"
    src.write_bytes(b"PGDMP" + b"\x00" * 100)

    # No --dry-run: the format check lives in pgdump-convert and runs
    # before docker is needed.
    result = CliRunner().invoke(dump_convert, [str(src)])

    assert result.exit_code != 0
    assert "custom" in result.output.lower() or "plain" in result.output.lower()


def test_dump_convert_filestore_flag_rejected_for_file_input(tmp_path):
    """--filestore only makes sense for a database source, not a file."""
    src = tmp_path / "backup.zip"
    _make_backup(src)

    result = CliRunner().invoke(dump_convert, [str(src), "--filestore", "--dry-run"])

    assert result.exit_code != 0


# --- project database export ----------------------------------------------


def _make_project(tmp_path, monkeypatch, name="myproject"):
    """Create a fake osh project (.osh + .git) and chdir into it."""
    project = tmp_path / name
    (project / ".osh").mkdir(parents=True)
    (project / ".git").mkdir(parents=True)
    monkeypatch.chdir(project)
    return project


def _fake_db_backend(monkeypatch, modules=None, filestore_dir=None):
    """Stub the osh.db helpers used by DB export."""
    monkeypatch.setattr(core, "db_exists", lambda *a, **k: True)

    def fake_run_in_runtime(ctx, base, argv, **kwargs):
        if "pg_dump" in argv:
            kwargs["stdout"].write(
                b"-- pg_dump of project db\nCREATE TABLE ir_module_module(id int);\n"
            )
        return 0, "", ""

    monkeypatch.setattr(core, "run_in_runtime", fake_run_in_runtime)
    monkeypatch.setattr(
        core,
        "psql_rows",
        lambda *a, **k: (
            0,
            modules if modules is not None else [["base", "19.0.1.0"]],
            "",
        ),
    )

    def fake_export_filestore(ctx, base, db_name, dest_dir):
        """Stand-in for ``osh.db.export_filestore``: copies the fixture
        filestore into *dest_dir*, or reports it unavailable (False) when
        no fixture filestore is configured."""
        if filestore_dir is None:
            return False
        shutil.copytree(filestore_dir, dest_dir, dirs_exist_ok=True)
        return True

    monkeypatch.setattr(core, "export_filestore", fake_export_filestore)


def test_dump_convert_from_db_exports_project_database(tmp_path, monkeypatch):
    """--from-db dumps the named database through the project runtime and
    produces an Odoo zip with a synthesized manifest (incl. modules)."""
    _make_project(tmp_path, monkeypatch)
    _fake_db_backend(monkeypatch, modules=[["base", "19.0.1.0"], ["sale", "1.0"]])
    out = tmp_path / "export.zip"

    result = CliRunner().invoke(
        dump_convert, ["--from-db", "vinha", str(out), "--to", "16"]
    )

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["odoo_dump"] == "1"
        assert manifest["db_name"] == "vinha"
        assert manifest["modules"] == {"base": "19.0.1.0", "sale": "1.0"}
        assert manifest["pg_version"] == "16"
        assert "filestore/" not in " ".join(zf.namelist())
        assert b"CREATE TABLE ir_module_module" in zf.read("dump.sql")


def test_dump_convert_no_args_uses_project_database(tmp_path, monkeypatch):
    """Inside a project with no INPUT and no --from-db, the project's
    resolved database is exported; output defaults to <db>-pg<to>.zip."""
    project = _make_project(tmp_path, monkeypatch, name="myproject")
    _fake_db_backend(monkeypatch)
    monkeypatch.chdir(project)

    result = CliRunner().invoke(dump_convert, ["--to", "16"])

    assert result.exit_code == 0, result.output
    # resolve_db_name generates "<project>-<branch>"; no real git repo →
    # branch falls back to "default". Output defaults to cwd.
    expected = project / "myproject-default-pg16.zip"
    assert expected.exists(), list(project.iterdir())


def test_dump_convert_from_db_rejects_two_output_paths(tmp_path, monkeypatch):
    """With --from-db there is no input, so only one positional (the
    output path) is allowed."""
    _make_project(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        dump_convert,
        ["--from-db", "vinha", "a.zip", "b.zip", "--dry-run"],
    )

    assert result.exit_code != 0
    assert "output" in result.output.lower()


def test_dump_convert_db_mode_outside_project_errors(tmp_path, monkeypatch):
    """--from-db requires an osh project (runtime + PG config live there)."""
    monkeypatch.chdir(tmp_path)  # no .osh anywhere up the tree? ensure none
    result = CliRunner().invoke(dump_convert, ["--from-db", "vinha", "--dry-run"])
    assert result.exit_code != 0


def test_dump_convert_no_args_outside_project_errors(tmp_path, monkeypatch):
    """No INPUT, no --from-db, no project → actionable error."""
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(dump_convert, [])

    assert result.exit_code != 0
    assert "project" in result.output.lower() or "input" in result.output.lower()


def test_dump_convert_missing_database_errors_cleanly(tmp_path, monkeypatch):
    """--from-db on a nonexistent database fails before docker runs."""
    _make_project(tmp_path, monkeypatch)
    _fake_db_backend(monkeypatch)
    monkeypatch.setattr(core, "db_exists", lambda *a, **k: False)

    result = CliRunner().invoke(
        dump_convert, ["--from-db", "ghost", str(tmp_path / "o.zip")]
    )

    assert result.exit_code != 0
    assert "ghost" in result.output


def test_dump_convert_filestore_included_for_db_export(tmp_path, monkeypatch):
    """--filestore copies the project filestore into the output zip."""
    _make_project(tmp_path, monkeypatch)
    filestore = tmp_path / "filestore"
    (filestore / "ab").mkdir(parents=True)
    (filestore / "ab" / "cd").write_bytes(b"attachment-bytes")
    _fake_db_backend(monkeypatch, filestore_dir=filestore)
    out = tmp_path / "export.zip"

    result = CliRunner().invoke(
        dump_convert,
        ["--from-db", "vinha", str(out), "--to", "16", "--filestore"],
    )

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        assert zf.read("filestore/ab/cd") == b"attachment-bytes"


def test_dump_convert_filestore_errors_when_unavailable(tmp_path, monkeypatch):
    """--filestore explicitly requested but unavailable fails the export:
    no archive is produced rather than one silently missing files."""
    _make_project(tmp_path, monkeypatch)
    _fake_db_backend(monkeypatch, filestore_dir=None)  # exporter → False
    out = tmp_path / "export.zip"

    result = CliRunner().invoke(
        dump_convert,
        ["--from-db", "vinha", str(out), "--to", "16", "--filestore"],
    )

    assert result.exit_code != 0
    assert "filestore" in result.output.lower()
    assert not out.exists()


def test_dump_convert_db_dry_run_needs_no_docker(tmp_path, monkeypatch):
    """--from-db --dry-run prints the plan without docker or pg_dump."""
    _make_project(tmp_path, monkeypatch)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: None)
    monkeypatch.setattr(core, "db_exists", lambda *a, **k: True)

    result = CliRunner().invoke(
        dump_convert, ["--from-db", "vinha", "--to", "16", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "vinha" in result.output
    assert "convert" in result.output.lower()


# --- PG18 syntax downgrade -------------------------------------------------


def test_dump_convert_rewrites_pg18_not_null_constraints(tmp_path, monkeypatch):
    """A PG18 dump using named NOT NULL table constraints converts to PG16.

    PG18 dumps ``CONSTRAINT name NOT NULL col`` / bare ``NOT NULL col``
    as table elements (e.g. on ir_act_* tables inheriting ir_actions);
    PG<=17 rejects that syntax, so the converter must move the
    constraint into an ALTER TABLE after the CREATE TABLE.
    """
    src = tmp_path / "backup.zip"
    out = tmp_path / "backup-pg16.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr(
            "dump.sql",
            "CREATE TABLE public.ir_actions (\n"
            "    id integer NOT NULL,\n"
            "    name jsonb NOT NULL\n"
            ");\n"
            "CREATE TABLE public.ir_act_server (\n"
            "    CONSTRAINT ir_actions_name_not_null NOT NULL name,\n"
            "    code text\n"
            ")\n"
            "INHERITS (public.ir_actions);\n"
            "CREATE TABLE public.ir_act_window (\n"
            "    NOT NULL name,\n"
            "    view_id integer\n"
            ")\n"
            "INHERITS (public.ir_actions);\n"
            "COPY public.ir_act_server (id, name, code) FROM stdin;\n"
            "1\t{}\t-x-\n"
            "\\.\n",
        )
    monkeypatch.setattr(pgc.shutil, "which", lambda name: None)

    result = CliRunner().invoke(dump_convert, [str(src), str(out), "--to", "16"])

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        dump_in = zf.read("dump.sql")
    assert b"CONSTRAINT ir_actions_name_not_null NOT NULL name" not in dump_in
    assert (
        b"ALTER TABLE ONLY public.ir_act_server ALTER COLUMN name SET NOT NULL;"
        in dump_in
    )
    assert (
        b"ALTER TABLE ONLY public.ir_act_window ALTER COLUMN name SET NOT NULL;"
        in dump_in
    )
    # COPY payload must pass through untouched
    assert b"1\t{}\t-x-" in dump_in


# --- pgdump-convert dependency --------------------------------------------


def test_dump_convert_missing_dependency_shows_pipx_instructions(tmp_path, monkeypatch):
    """Without pgdump-convert installed, the command fails with install help."""
    src = tmp_path / "backup.zip"
    _make_backup(src)
    monkeypatch.setitem(__import__("sys").modules, "pgdump_convert", None)

    result = CliRunner().invoke(dump_convert, [str(src), "--to", "16"])

    assert result.exit_code != 0
    assert "pgdump-convert" in result.output
    assert "pipx inject osh" in result.output


def test_dump_convert_dry_run_needs_no_dependency(tmp_path, monkeypatch):
    """--dry-run reports the plan even when pgdump-convert is missing."""
    src = tmp_path / "backup.zip"
    _make_backup(src)
    monkeypatch.setitem(__import__("sys").modules, "pgdump_convert", None)

    result = CliRunner().invoke(dump_convert, [str(src), "--to", "16", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "convert" in result.output.lower()


def test_dump_convert_dash_reads_stdin(tmp_path, monkeypatch):
    """'-' as INPUT reads stdin and defaults OUTPUT to stdout ('-')."""
    monkeypatch.chdir(tmp_path)  # no project → '-' must not fall into db mode

    result = CliRunner().invoke(dump_convert, ["-", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Would convert -" in result.output


# --- CLI reliability follow-up ---------------------------------------------

# A realistic pg_dump -Fp snippet the converter passes through
# byte-for-byte (no rewrite rule matches it).
_PASSTHROUGH_SQL = (
    b"-- PostgreSQL database dump\n"
    b"SET statement_timeout = 0;\n"
    b"SET client_encoding to 'UTF8';\n"
    b"CREATE TABLE public.res_partner (id integer NOT NULL, name character varying);\n"
    b"COPY public.res_partner (id, name) FROM stdin;\n"
    b"1\tAlice\n"
    b"\\.\n"
)

# PG17+ dumps carry SET transaction_timeout, which the converter drops
# for older targets — the filtered SQL is the input minus that line.
_GZIP_SQL = (
    b"-- PostgreSQL database dump\n"
    b"SET statement_timeout = 0;\n"
    b"SET transaction_timeout = 0;\n"
    b"CREATE TABLE public.t (id integer NOT NULL);\n"
    b"INSERT INTO public.t VALUES (1);\n"
)
_GZIP_SQL_FILTERED = (
    b"-- PostgreSQL database dump\n"
    b"SET statement_timeout = 0;\n"
    b"CREATE TABLE public.t (id integer NOT NULL);\n"
    b"INSERT INTO public.t VALUES (1);\n"
)


def test_dump_convert_refuses_existing_output_without_force(tmp_path):
    """Converting onto an existing file refuses to clobber it: the command
    fails naming --force and leaves the file untouched; --force then
    writes the archive."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)
    out = tmp_path / "out.zip"
    sentinel = b"SENTINEL-EXISTING-OUTPUT"
    out.write_bytes(sentinel)

    refused = CliRunner().invoke(dump_convert, [str(src), str(out)])

    assert refused.exit_code != 0
    assert "--force" in refused.output
    assert out.read_bytes() == sentinel

    forced = CliRunner().invoke(dump_convert, [str(src), str(out), "--force"])

    assert forced.exit_code == 0, forced.output
    with zipfile.ZipFile(out) as zf:
        assert zf.read("dump.sql") == _PASSTHROUGH_SQL


@pytest.mark.parametrize("stdin", [False, True], ids=["file", "stdin"])
def test_dump_convert_accepts_gzipped_sql(tmp_path, monkeypatch, stdin):
    """A gzip-compressed plain SQL dump is accepted by content — file or
    stdin — and the archive's dump.sql is the filtered SQL."""
    out = tmp_path / "out.zip"
    payload = gzip.compress(_GZIP_SQL)
    if stdin:
        monkeypatch.chdir(tmp_path)  # keep '-' out of project-database mode
        args = ["-", "--output", str(out), "--to", "16"]
    else:
        src = tmp_path / "dump.sql.gz"
        src.write_bytes(payload)
        args = [str(src), "--output", str(out), "--to", "16"]

    result = CliRunner().invoke(dump_convert, args, input=payload if stdin else None)

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        assert zf.read("dump.sql") == _GZIP_SQL_FILTERED


def test_dump_convert_rejects_truncated_gzip(tmp_path):
    """A corrupt gzip stream fails with a clear error and writes no archive."""
    src = tmp_path / "dump.sql.gz"
    src.write_bytes(gzip.compress(_GZIP_SQL)[:12])
    out = tmp_path / "out.zip"

    result = CliRunner().invoke(dump_convert, [str(src), str(out)])

    assert result.exit_code != 0
    assert "gzip" in result.output.lower()
    assert not out.exists()


def test_dump_convert_stdout_zip_includes_filestore(tmp_path, monkeypatch):
    """The implicit project database exports with --filestore and streams
    the finished zip to stdout ('--output -')."""
    _make_project(tmp_path, monkeypatch)
    filestore = tmp_path / "filestore"
    (filestore / "ab").mkdir(parents=True)
    (filestore / "ab" / "cd").write_bytes(b"attachment-bytes")
    _fake_db_backend(monkeypatch, filestore_dir=filestore)

    result = CliRunner().invoke(
        dump_convert, ["--to", "16", "--filestore", "--output", "-"]
    )

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes.startswith(b"PK\x03\x04")
    with zipfile.ZipFile(io.BytesIO(result.stdout_bytes)) as zf:
        assert zf.read("filestore/ab/cd") == b"attachment-bytes"
        assert b"CREATE TABLE ir_module_module" in zf.read("dump.sql")


@pytest.mark.parametrize("bad_to", ["16.2", "9", "abc"])
def test_dump_convert_rejects_unsupported_to_version(tmp_path, bad_to):
    """--to must be an integer PostgreSQL major version (10 or later)."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)

    result = CliRunner().invoke(dump_convert, [str(src), "--to", bad_to, "--dry-run"])

    assert result.exit_code == 2
    assert "--to" in result.output


def test_dump_convert_dry_run_reports_postgres_target(tmp_path):
    """--dry-run names the PostgreSQL major the conversion targets."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)

    result = CliRunner().invoke(dump_convert, [str(src), "--to", "17", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "PostgreSQL 17" in result.output


def test_dump_convert_output_option_conflicts_with_positional_output(
    tmp_path, monkeypatch
):
    """The output path may be given only once: '--output' together with a
    positional output — plain or the --from-db one — is a usage error."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)

    result = CliRunner().invoke(
        dump_convert,
        [str(src), "positional.zip", "--output", "option.zip", "--dry-run"],
    )

    assert result.exit_code == 2
    assert "output" in result.output.lower()
    # Distinguish "conflicting outputs" from "--output does not exist yet".
    assert "no such option" not in result.output.lower()

    _make_project(tmp_path, monkeypatch)
    db_result = CliRunner().invoke(
        dump_convert,
        [
            "--from-db",
            "vinha",
            "positional.zip",
            "--output",
            "option.zip",
            "--dry-run",
        ],
    )

    assert db_result.exit_code == 2
    assert "output" in db_result.output.lower()
    assert "no such option" not in db_result.output.lower()


@pytest.mark.parametrize(
    "version_num,server_major",
    [
        pytest.param(b"160004\n", 16, id="matching"),
        pytest.param(b"180001\n", 18, id="mismatch"),
    ],
)
def test_dump_convert_docker_test_checks_server_version(
    tmp_path, monkeypatch, version_num, server_major
):
    """--docker-test checks the throwaway server's major against --to:
    a matching server restores and the archive is written; a mismatch
    fails naming both versions, produces no archive, removes the
    container and never reaches psql -f."""
    src = tmp_path / "backup.zip"
    _make_backup(src)
    out = tmp_path / "out.zip"
    fake_run, calls = _fake_docker_with_server(version_num)
    monkeypatch.setattr(pgc, "_run", fake_run)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: "/usr/bin/docker")

    result = CliRunner().invoke(
        dump_convert,
        [
            str(src),
            str(out),
            "--to",
            "16",
            "--image",
            "custom:16",
            "--docker-test",
        ],
    )

    if server_major == 16:
        assert result.exit_code == 0, result.output
        assert zipfile.is_zipfile(out)
        assert any("psql" in c and "-f" in c for c in calls)
    else:
        assert result.exit_code != 0
        assert "18" in result.output and "16" in result.output
        assert not out.exists()
        assert not any("psql" in c and "-f" in c for c in calls)
    # The throwaway container is removed either way.
    assert any(c and c[0] == "rm" for c in calls)


# --- review follow-up --------------------------------------------------------


def _tar_dump_bytes():
    """Minimal ``pg_dump -Ft`` tar archive as bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        payload = b"PGDMP"
        info = tarfile.TarInfo("toc.dat")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["gzip", "tar"])
def test_dump_convert_rejects_unusable_compressed_input(tmp_path, kind):
    """Only one gzip layer is peeled: a still-compressed stream or a
    tar archive inside it is rejected by content before any archive is
    published."""
    src = tmp_path / "dump.sql.gz"
    out = tmp_path / "out.zip"
    if kind == "gzip":
        src.write_bytes(gzip.compress(gzip.compress(_GZIP_SQL)))
    else:
        src.write_bytes(gzip.compress(_tar_dump_bytes()))

    result = CliRunner().invoke(dump_convert, [str(src), str(out), "--to", "16"])

    assert result.exit_code != 0
    assert kind in result.output.lower()
    assert not out.exists()


def test_dump_convert_output_needs_hardlinkable_filesystem(tmp_path, monkeypatch):
    """Without --force the archive is published by hard link; when the
    destination filesystem cannot hard-link, the command fails before
    touching input, Docker or the database and points at stdout.
    --force publishes by rename instead and still works."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)
    out = tmp_path / "out.zip"
    fake_run, calls = _fake_docker_with_server(b"160004\n")
    monkeypatch.setattr(pgc, "_run", fake_run)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: "/usr/bin/docker")

    def no_hardlink(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(core.os, "link", no_hardlink)

    result = CliRunner().invoke(
        dump_convert, [str(src), str(out), "--to", "16", "--docker-test"]
    )

    assert result.exit_code != 0
    assert "hard link" in result.output
    assert "stdout" in result.output
    assert not calls  # the check runs before Docker is even started
    assert not out.exists()

    forced = CliRunner().invoke(
        dump_convert, [str(src), str(out), "--to", "16", "--force"]
    )

    assert forced.exit_code == 0, forced.output
    with zipfile.ZipFile(out) as zf:
        assert zf.read("dump.sql") == _PASSTHROUGH_SQL


def test_dump_convert_preserves_output_created_during_conversion(tmp_path, monkeypatch):
    """A file appearing at the destination mid-conversion is never
    clobbered: publication refuses it and points at --force."""
    src = tmp_path / "backup.zip"
    _make_backup(src)
    out = tmp_path / "out.zip"
    sentinel = b"SENTINEL-CREATED-DURING-CONVERSION"
    fake_run, _calls = _fake_docker_with_server(b"160004\n")

    def racing_fake(args, **kwargs):
        result = fake_run(args, **kwargs)
        if (
            kwargs.get("stdout") is not None
            and hasattr(kwargs["stdout"], "write")
            and "psql" in args
            and "-f" in args
        ):
            # Another process wins the race while the restore runs.
            out.write_bytes(sentinel)
        return result

    monkeypatch.setattr(pgc, "_run", racing_fake)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: "/usr/bin/docker")

    result = CliRunner().invoke(
        dump_convert, [str(src), str(out), "--to", "16", "--docker-test"]
    )

    assert result.exit_code != 0
    assert "--force" in result.output
    assert out.read_bytes() == sentinel


def test_dump_convert_old_pgdump_convert_fails_early_in_docker_mode(
    tmp_path, monkeypatch
):
    """An installed pgdump-convert too old for ``expected_major`` fails
    in Docker mode before any database work, with an upgrade command —
    the legacy signature must never reach the conversion itself."""
    _make_project(tmp_path, monkeypatch)
    out = tmp_path / "out.zip"

    def legacy_convert(
        sql_path,
        output,
        image="postgres:16",
        db_name="odoo",
        docker=None,
        dry_run=False,
        allow_restore_errors=False,
    ):
        raise AssertionError(
            "pgdump_convert.convert ran past the stale-dependency guard"
        )

    monkeypatch.setattr(pgc, "convert", legacy_convert)

    def forbidden_db_exists(*args, **kwargs):
        raise AssertionError("database probe ran before the dependency check")

    monkeypatch.setattr(core, "db_exists", forbidden_db_exists)
    runtime_calls = []

    def recording_runtime(ctx, base, argv, **kwargs):
        runtime_calls.append(list(argv))
        stream = kwargs.get("stdout")
        if stream is not None and hasattr(stream, "write"):
            stream.write(b"-- fake pg_dump\nCREATE TABLE t(id int);\n")
        return 0, "", ""

    monkeypatch.setattr(core, "run_in_runtime", recording_runtime)
    monkeypatch.setattr(core, "psql_rows", lambda *a, **k: (0, [], ""))

    result = CliRunner().invoke(
        dump_convert,
        ["--from-db", "vinha", str(out), "--to", "16", "--docker-test"],
    )

    assert result.exit_code != 0
    assert "pipx" in result.output
    assert "pgdump-convert" in result.output
    assert not out.exists()
    # No database probe and no pg_dump staging ran before the failure.
    assert not any("pg_dump" in c for c in runtime_calls)


def test_dump_convert_old_pgdump_convert_still_converts_without_docker(
    tmp_path, monkeypatch
):
    """The same old dependency keeps working for plain conversion —
    ``expected_major`` is only consulted for Docker version checks."""
    src = tmp_path / "dump.sql"
    src.write_bytes(_PASSTHROUGH_SQL)
    out = tmp_path / "out.zip"
    real_convert = pgc.convert

    def legacy_convert(
        sql_path,
        output,
        image="postgres:16",
        db_name="odoo",
        docker=None,
        dry_run=False,
        allow_restore_errors=False,
    ):
        return real_convert(
            sql_path,
            output,
            image=image,
            db_name=db_name,
            docker=docker,
            dry_run=dry_run,
            allow_restore_errors=allow_restore_errors,
        )

    monkeypatch.setattr(pgc, "convert", legacy_convert)

    result = CliRunner().invoke(dump_convert, [str(src), str(out), "--to", "16"])

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(out) as zf:
        assert zf.read("dump.sql") == _PASSTHROUGH_SQL
