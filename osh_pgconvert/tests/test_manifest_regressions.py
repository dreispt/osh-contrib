"""Regression tests for manifest.json validation in Odoo backup zips."""

import subprocess
import zipfile

import pgdump_convert.core as pgc
import pytest
from click.testing import CliRunner

from osh_pgconvert.commands import dump_convert


def _cp(args, rc=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr=stderr)


def _make_manifest_backup(path, manifest_bytes):
    """Write an Odoo-format zip backup whose ``manifest.json`` entry is
    the raw *manifest_bytes* (not necessarily valid JSON/UTF-8)."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "dump.sql",
            "-- dump header\n"
            "CREATE TABLE res_partner(id int);\n"
            "-- PostgreSQL database dump complete\n",
        )
        zf.writestr("manifest.json", manifest_bytes)


def _silent_docker():
    """Recording ``docker`` fake: every call succeeds silently and the
    throwaway server reports PostgreSQL 16."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if "SHOW server_version_num" in args:
            return _cp(args, stdout=b"160004\n")
        return _cp(args)

    return fake_run, calls


@pytest.mark.parametrize(
    "manifest_bytes",
    [
        pytest.param(b"{", id="malformed-json"),
        pytest.param(b"null", id="null"),
        pytest.param(b"[]", id="non-object"),
        pytest.param(b"\xff", id="invalid-utf8"),
    ],
)
def test_bad_manifest_rejected_before_conversion(tmp_path, monkeypatch, manifest_bytes):
    """A zip whose ``manifest.json`` is not a UTF-8 JSON object is
    rejected while staging the input — before the SQL is converted or
    Docker is touched. The error names the archive and the manifest."""
    src = tmp_path / "backup.zip"
    out = tmp_path / "backup-pg16.zip"
    _make_manifest_backup(src, manifest_bytes)
    fake_run, calls = _silent_docker()
    monkeypatch.setattr(pgc, "_run", fake_run)
    monkeypatch.setattr(pgc.shutil, "which", lambda name: "/usr/bin/" + name)

    result = CliRunner().invoke(
        dump_convert, [str(src), str(out), "--to", "16", "--docker-test"]
    )

    assert result.exit_code != 0
    assert src.name in result.output
    assert "manifest.json" in result.output
    assert not out.exists()
    assert calls == []
