"""Convert a PostgreSQL dump to a different server major version.

The SQL version conversion is delegated to the ``pgdump-convert``
package (https://github.com/OdooEssentials/pgdump-convert). This module
owns the Odoo side: extracting and repacking backup zips, carrying
``manifest.json`` and ``filestore/``, and dumping project databases
through the osh runtime.
"""

import gzip
import inspect
import json
import os
import shutil
import sys
import tarfile
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

import click
from osh import echo
from osh.db import db_exists, export_filestore, psql_rows, run_in_runtime

PGDUMP_CONVERT_INSTALL = """\
pgdump-convert is required for 'osh db dump-convert' but is not installed.

Install it into osh's environment with:

    pipx inject osh "pgdump-convert @ git+https://github.com/OdooEssentials/pgdump-convert.git"

For a venv or uv install, use that environment's installer instead:

    pip install "pgdump-convert @ git+https://github.com/OdooEssentials/pgdump-convert.git"
"""

__all__ = ["convert", "convert_db"]


def convert(
    src,
    output,
    image="postgres:16",
    db_name="odoo",
    docker=None,
    target_version=16,
    dry_run=False,
    allow_restore_errors=False,
    force=False,
):
    """Convert *src* (Odoo zip backup, plain/gzip SQL dump, or ``-`` stdin).

    The SQL is converted by ``pgdump_convert``; the result is repacked
    as an Odoo-format zip at *output* (``-`` for stdout on
    stdout.buffer). An existing *output* is refused unless *force*.
    """
    src = str(src)
    output = str(output)
    _check_output(output, force)
    if dry_run:
        echo.info(
            f"Would convert {src} for PostgreSQL {target_version} "
            f"and write {output}",
            err=True,
        )
        if docker:
            echo.info(
                f"Would load into a throwaway {image} container ({docker})",
                err=True,
            )
        return
    pgc = _pgdump_convert(docker)
    with _output_workspace(output, force) as work:
        sql_path, manifest = _stage_input(src, work)
        _convert_sql(
            pgc,
            sql_path,
            work,
            output,
            image,
            db_name,
            docker,
            target_version,
            allow_restore_errors,
            force,
            manifest=manifest,
        )


def convert_db(
    ctx,
    base,
    src_db,
    output,
    image="postgres:16",
    db_name="odoo",
    include_filestore=False,
    docker=None,
    target_version=16,
    dry_run=False,
    allow_restore_errors=False,
    force=False,
):
    """Export database *src_db* through the project's runtime and convert it.

    *base* is the osh project root; the dump is read via the project's
    configured runtime, converted by ``pgdump_convert``, and repacked
    with a synthesized manifest (and the filestore when requested) as an
    Odoo-format zip at *output*. An existing *output* is refused unless
    *force*.
    """
    output = str(output)
    _check_output(output, force)
    if dry_run:
        echo.info(
            f"Would pg_dump '{src_db}', convert for PostgreSQL "
            f"{target_version} and write {output}",
            err=True,
        )
        if include_filestore:
            echo.info("Would include the project filestore", err=True)
        if docker:
            echo.info(
                f"Would load into a throwaway {image} container ({docker})",
                err=True,
            )
        return
    pgc = _pgdump_convert(docker)
    if not db_exists(base, src_db, ctx=ctx):
        raise click.ClickException(f"database '{src_db}' does not exist")
    with _output_workspace(output, force) as work:
        echo.info(f"dumping '{src_db}'", err=True)
        _dump_db(ctx, base, src_db, work / "dump.sql")
        if include_filestore:
            _copy_filestore(ctx, base, src_db, work)
        manifest = _source_manifest(ctx, base, src_db)
        _convert_sql(
            pgc,
            work / "dump.sql",
            work,
            output,
            image,
            db_name,
            docker,
            target_version,
            allow_restore_errors,
            force,
            manifest=manifest,
        )


@contextmanager
def _output_workspace(output, force):
    # Keep scratch files on the output filesystem, not a small /tmp.
    to_stdout = output == "-"
    anchor = Path.cwd() if to_stdout else Path(output).parent
    anchor.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=anchor) as tmp:
        work = Path(tmp)
        if not to_stdout and not force:
            _check_publish_support(work, output)
        yield work


def _check_output(output, force):
    """Refuse an existing *output* unless *force* was requested."""
    if output == "-":
        return
    path = Path(output)
    if path.is_dir():
        raise click.ClickException(f"Output is a directory: {path}")
    if not force and os.path.lexists(path):
        raise click.ClickException(
            f"Output already exists: {path}. Use --force to replace it."
        )


def _check_publish_support(work, output):
    """Probe the destination filesystem before starting an expensive conversion."""
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        probe = Path(tmp)
        source = probe / "source"
        source.touch()
        try:
            os.link(source, probe / "link")
        except OSError as exc:
            raise click.ClickException(
                f"Cannot create a hard link for {output}: {exc}. "
                "Choose another destination filesystem or use "
                "--output - for stdout."
            ) from exc


def _pgdump_convert(docker=None):
    """Import ``pgdump_convert.core`` or fail with install instructions.

    In Docker mode the package must also be new enough for the
    ``expected_major`` API — check before any database work starts.
    """
    try:
        from pgdump_convert import core as pgc
    except ImportError as exc:
        raise click.ClickException(PGDUMP_CONVERT_INSTALL) from exc
    if docker and "expected_major" not in inspect.signature(pgc.convert).parameters:
        raise click.ClickException(
            "Docker verification requires a newer pgdump-convert. "
            "Upgrade it in the Osh environment, for example:\n\n"
            '    pipx runpip osh install --upgrade "pgdump-convert @ '
            'git+https://github.com/OdooEssentials/pgdump-convert.git"'
        )
    return pgc


def _stage_input(src, work):
    """Stage *src* and return the plain SQL path and parsed manifest.

    *src* may be ``"-"`` (stdin), an Odoo zip backup, a gzip-compressed
    SQL dump, or a plain SQL file. Zip contents (``dump.sql`` and
    ``filestore/``) are extracted into *work*; an optional
    ``manifest.json`` is parsed and validated instead of extracted.
    gzip input is decompressed to ``work/decompressed.sql`` (exactly one
    layer); custom ``PGDMP`` dumps, tar archives and still-compressed
    streams are rejected here; anything else is rejected later by
    ``pgdump_convert`` itself.
    """
    manifest = None
    if src == "-":
        staged = work / "input.bin"
        echo.info("reading dump from stdin", err=True)
        with open(staged, "wb") as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
        path = staged
    else:
        path = Path(src)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            if "manifest.json" in zf.namelist():
                manifest = _read_manifest(zf, src)
            for name in zf.namelist():
                if name == "dump.sql" or name.startswith("filestore/"):
                    zf.extract(name, work)
        path = work / "dump.sql"
        if not path.is_file():
            raise click.ClickException(f"{src} does not contain dump.sql")
    with path.open("rb") as stream:
        header = stream.read(512)
    if header.startswith(b"\x1f\x8b"):
        decompressed = work / "decompressed.sql"
        try:
            with gzip.open(path, "rb") as zin, open(decompressed, "wb") as zout:
                shutil.copyfileobj(zin, zout)
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise click.ClickException(f"Invalid gzip dump {src}: {exc}") from exc
        path = decompressed
        with path.open("rb") as stream:
            header = stream.read(512)
        if header.startswith(b"\x1f\x8b"):
            raise click.ClickException(
                "The decompressed input is still gzip-compressed. "
                "Decompress it to plain SQL first."
            )
    if header[257:262] == b"ustar":
        try:
            tarfile.TarInfo.frombuf(header, "ascii", "surrogateescape")
        except tarfile.HeaderError:
            pass
        else:
            raise click.ClickException(
                "Tar-format dumps are not supported. "
                "Use osh db backup --format zip or --format sql."
            )
    if header.startswith(b"PGDMP"):
        raise click.ClickException(
            "Custom-format dumps are not supported. Use "
            "osh db backup --format zip or --format sql."
        )
    return path, manifest


def _read_manifest(zf, src):
    """Parse and validate the ``manifest.json`` entry of an Odoo zip."""
    try:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        raise click.ClickException(f"{src}: invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise click.ClickException(f"{src}: manifest.json must be a JSON object")
    return manifest


def _write_zip(work, output, dump_sql, pg_version, *, manifest, force=False):
    """Repack ``dump.sql`` + ``manifest.json`` + ``filestore/`` into *output*.

    The archive is built next to the destination (``work`` lives on the
    same filesystem) and published without clobbering: ``os.link`` fails
    if *output* appeared during the conversion, ``os.replace`` is used
    only with *force*. *output* may be ``"-"`` for stdout (binary zip on
    stdout.buffer).
    """
    to_stdout = output == "-"
    target = work / "output.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        if manifest is not None:
            manifest = (
                {**manifest, "pg_version": str(pg_version)} if pg_version else manifest
            )
            zf.writestr("manifest.json", json.dumps(manifest, indent=4))
        filestore = work / "filestore"
        if filestore.exists():
            for path in sorted(filestore.rglob("*")):
                if path.is_file():
                    zf.write(
                        path,
                        "filestore/" + path.relative_to(filestore).as_posix(),
                    )
        zf.write(dump_sql, "dump.sql")
    if to_stdout:
        with open(target, "rb") as f:
            shutil.copyfileobj(f, sys.stdout.buffer)
        echo.info("wrote zip to stdout", err=True)
    else:
        try:
            if force:
                os.replace(target, output)
            else:
                os.link(target, output)
        except FileExistsError as exc:
            raise click.ClickException(
                f"Output already exists: {output}. Use --force to replace it."
            ) from exc
        except OSError as exc:
            raise click.ClickException(
                f"Could not write output {output}: {exc}"
            ) from exc
        echo.info(f"wrote {output}", err=True)


def _convert_sql(
    pgc,
    sql_path,
    work,
    output,
    image,
    db_name,
    docker,
    target_version,
    allow_restore_errors,
    force,
    *,
    manifest,
):
    """Run pgdump_convert on *sql_path* and repack the Odoo zip."""
    converted = work / "converted.sql"
    docker_options = {"expected_major": target_version} if docker else {}
    pgc.convert(
        str(sql_path),
        str(converted),
        image=image,
        db_name=db_name,
        docker=docker,
        dry_run=False,
        allow_restore_errors=allow_restore_errors,
        **docker_options,
    )
    _write_zip(work, output, converted, target_version, manifest=manifest, force=force)


def _dump_db(ctx, base, src_db, out_path):
    """pg_dump *src_db* as plain SQL into *out_path* via the project runtime."""
    with open(out_path, "wb") as f:
        returncode, _, stderr = run_in_runtime(
            ctx,
            base,
            ["pg_dump", "-Fp", "--no-owner", "-d", src_db],
            stdout=f,
            text=False,
        )
    if returncode is None:
        raise click.ClickException(
            "Could not locate `pg_dump`. Is PostgreSQL installed?"
        )
    if returncode != 0:
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise click.ClickException(f"pg_dump failed: {stderr[:500]}")


def _copy_filestore(ctx, base, src_db, work):
    """Export the project's filestore into ``work/filestore`` or fail."""
    try:
        exported = export_filestore(ctx, base, src_db, work / "filestore")
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(
            f"Could not include the filestore for '{src_db}': {exc}. "
            "Check the runtime and Odoo data directory, or omit "
            "--filestore for a SQL-only backup."
        ) from exc
    if not exported:
        raise click.ClickException(
            f"Could not include the filestore for '{src_db}'. "
            "Check the runtime and Odoo data directory, or omit "
            "--filestore for a SQL-only backup."
        )


def _source_manifest(ctx, base, src_db):
    """Return an Odoo-style manifest for a live database export.

    ``modules`` comes from ``ir_module_module``; version fields that only
    the Odoo server knows are left out rather than invented.
    """
    manifest = {"odoo_dump": "1", "db_name": src_db, "modules": {}}
    returncode, rows, _ = psql_rows(
        base,
        src_db,
        "SELECT name, latest_version FROM ir_module_module "
        "WHERE state = 'installed'",
        ctx=ctx,
    )
    if returncode == 0:
        manifest["modules"] = {row[0]: row[1] for row in rows if len(row) >= 2}
    return manifest
