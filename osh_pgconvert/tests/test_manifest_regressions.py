"""Regression tests for manifest.json validation in Odoo backup zips."""

import zipfile

import pgdump_convert.core as pgc
import pytest
from click.testing import CliRunner

from osh_pgconvert.commands import dump_convert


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
    rejected while staging the input — before the SQL is converted.
    The converter stub records every call (and its ``expected_major``
    contract): none may happen, which also proves Docker was never
    reached — version detection lives inside pgdump-convert, not here."""
    src = tmp_path / "backup.zip"
    out = tmp_path / "backup-pg16.zip"
    _make_manifest_backup(src, manifest_bytes)
    calls = []

    def convert(*args, expected_major=None, **kwargs):
        calls.append((args, expected_major))
        raise AssertionError("conversion ran before manifest validation")

    monkeypatch.setattr(pgc, "convert", convert)

    result = CliRunner().invoke(
        dump_convert, [str(src), str(out), "--to", "16", "--docker-test"]
    )

    assert result.exit_code != 0
    assert src.name in result.output
    assert "manifest.json" in result.output
    assert not out.exists()
    assert calls == []
