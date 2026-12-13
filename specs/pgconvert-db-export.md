# dump-convert: project-DB export, filestore, plain-SQL input — spec

**Status:** in progress
**Date:** 2026-02-14
**Scope:** `osh_pgconvert` plugin in osh-contrib; consumes `osh.db` helpers
(`run_in_runtime`, `psql_rows`, `db_exists`, `filestore_path`,
`resolve_db_name`, `find_project_root`).

## Context

`osh db dump-convert` converts an Odoo zip backup (PG18 → PG16 etc.).
The SQL version conversion is delegated to the standalone
`pgdump-convert` package; this plugin owns the Odoo layer — zip
extract/repack, `manifest.json`, `filestore/`, and dumping project
databases through the osh runtime. Gaps addressed:

- Users must first produce a backup zip; exporting straight from the
  project's database is the common case ("my dev DB is on PG18, odoo.sh
  runs PG16").
- Plain `.sql` dumps (e.g. `pg_dump -Fp`, `osh db backup` SQL output)
  are rejected even though they feed the same pipeline.
- The converted zip drops `filestore/` unless the input zip carried it;
  a DB export should be able to bundle the project filestore.

## Spec

Command surface:

```
osh db dump-convert [INPUT] [OUTPUT] [--to MAJOR] [--output PATH]
                    [--force] [--image IMAGE] [--container-db NAME]
                    [--from-db NAME] [--filestore]
                    [--docker-test|--docker-import] [--dry-run]
                    [--allow-restore-errors]
```

- `INPUT` becomes optional. Exactly one source is used:
  1. `INPUT` file (existing behavior, extended — see below).
  2. `--from-db NAME` — dump database `NAME` from the project's
     PostgreSQL environment.
  3. Neither `INPUT` nor `--from-db`, inside an osh project — dump the
     project's resolved database (`resolve_db_name`).
- Positionals under `--from-db`: there is no input, so the first
  positional is the OUTPUT path; a second positional is a usage error.
  (`INPUT` therefore cannot keep `exists=True` — an output path usually
  does not exist yet; file existence is validated in `run()` instead.)
- No `INPUT`, no `--from-db`, outside a project → error telling the
  user to pass a file or run inside a project.
- `--from-db` and the implicit project-DB mode require an osh project
  (the runtime/`PG*` config comes from `.osh`). Outside-project DB
  export is a possible follow-up once osh's no-project `db` support
  lands.
- `--filestore` with file input → usage error (it only applies to a
  database source).

Input file handling:

- Zip input (`zipfile.is_zipfile`): unchanged — extract `dump.sql`,
  `manifest.json`, `filestore/`.
- Non-zip input: treated as a plain SQL dump — gzip-compressed input
  is detected by magic bytes and decompressed first (also for stdin;
  a corrupt gzip stream fails). After filtering, it becomes `dump.sql`;
  no manifest or filestore is added. If the (decompressed) content
  starts with the custom format magic `PGDMP`, fail with a clear error
  pointing at `osh db backup --format zip|sql` — checked during a real
  run, not `--dry-run`.

DB export (`convert_db`):

- `pg_dump -Fp --no-owner -d <db>` run via `osh.db.run_in_runtime`,
  streamed to `work/dump.sql` — same format Odoo's `dump.sql` uses.
- Missing database → `db_exists` check, clean `ClickException`.
- `--filestore`: export the filestore through the runtime's
  `osh.db.export_filestore` into `work/filestore/` — works for both
  database source forms and for container runtimes (the exporter
  streams a tar out of the runtime). Explicitly requested but
  unavailable → fail without producing an archive.
- `manifest.json` is synthesized:
  `{"odoo_dump": "1", "db_name": <src>, "modules": {name: latest_version
for installed modules}}` — modules queried via `psql_rows` on
  `ir_module_module`; if the query fails (non-Odoo DB) `modules` stays
  `{}`. `version`/`major_version` are NOT invented.
- The synthesized manifest then flows through `_write_zip`, which
  stamps `pg_version` with `--to` (the filter engine does not verify
  against a server; `--docker-test` proves the dump loads but does not
  change the stamped version).

Output naming:

- File input, no `OUTPUT`/`--output`: `<input-stem>-pg<to>.zip`
  (a `.sql.gz` suffix is stripped first, so `dump.sql.gz` →
  `dump-pg16.zip`); DB mode: `<db>-pg<to>.zip` in the current
  directory. `-` as output sends only ZIP bytes to stdout.
  `--output PATH` is an alternative spelling of the positional
  OUTPUT — specifying both is a usage error. An existing output is
  refused unless `--force`; the archive is built next to the
  destination and published atomically (hard-link, or rename with
  `--force`), so a file created during conversion is not clobbered.

`--db` is renamed `--container-db` (it names the scratch DB inside the
throwaway container, not the source) — clearer next to `--from-db`.

Compatibility notes:

- `dump.sql` stays plain SQL everywhere: `pg_dump -Fp` in, `psql -f`
  restore, `pg_dump -Fp` out — the format Odoo's zip restore requires.
- `\restrict`/`\unrestrict` stripping already applies on both input
  paths.
- PG18 → PG16 conversion path: PG18 `dump.sql` (or live DB) →
  `pgdump_convert` filter rules → Odoo.zip. `--docker-test` /
  `--docker-import` optionally restore the converted SQL into a
  throwaway `postgres:<to>` container after checking the running
  server's major against `--to` (verify / leave running).

## CLI reliability follow-up (2026-12-13)

This supersedes the earlier host-only filestore and output behavior.

- `--output PATH` works with each source, including the implicit project DB.
  Existing positionals remain valid; specifying the output twice is a usage
  error. `-` as output sends only ZIP bytes to stdout.
- Refuse an existing output unless `--force` is set. Build the ZIP next to
  the destination and publish it atomically, without clobbering a file
  created during conversion unless `--force` was set.
- Accept gzip-compressed plain SQL by content, including stdin. Fail on
  corrupt gzip. Custom-format dumps remain unsupported; point users to
  `osh db backup --format zip` or `--format sql`.
- `--filestore` works for both database source modes via Osh's runtime
  exporter. If explicitly requested but unavailable, fail without producing
  an archive. ZIP sources retain their existing filestore.
- `--to` is an integer PostgreSQL major (10 or later). Dry-run reports it.
  It labels the intended target; it does not select filter rules. Docker
  options verify SQL only. When testing/importing, read the running
  server's major before restoring and reject a mismatch. `--image`,
  `--container-db` and `--allow-restore-errors` require a Docker mode.

### Review follow-up

- Decompress one gzip layer. Reject a remaining gzip stream and a
  PostgreSQL tar-format dump before publishing an Odoo ZIP.
- For file output without `--force`, check hard-link support on the
  destination filesystem before staging input, dumping SQL, or running
  Docker. If unsupported, direct the user to another filesystem or stdout.
  The final publication still refuses a concurrently created destination.
- Docker's strict restore uses psql's exit status, not log text.
  Publish the standalone `expected_major` API and strict-restore change
  before releasing the plugin. With an older installed dependency, fail
  early in Docker mode with an upgrade command; conversion without Docker
  continues to work. Dry-run does not require the dependency.
- CI tests against the released Osh 2.1.1, without waiting for Osh
  2.2.0. Plugin tests exercise Docker delegation at the converter's
  public API: forward the expected major, publish only on success,
  and propagate restore errors. The standalone suite owns server
  probing, restore, and container cleanup tests. Non-Docker plugin
  tests still run the installed converter, including an older version.
- File and database conversion share scratch-directory and publication
  preflight setup. Source staging stays separate. Preserve the older
  converter guard and the final race-safe publication check.
- A ZIP may omit `manifest.json`. If present, it must contain a UTF-8
  JSON object. Reject malformed or non-object manifests during input
  staging, before extracting the filestore or converting SQL. Name the
  input archive in the error.

### Future Osh dependency cleanup

- When updating the minimum supported Osh version, check for
  `osh.db.dump_database` and `osh.backup_archive.write_odoo_zip`. Once
  both are available, replace the local `_dump_db` and ZIP assembly in
  `_write_zip` with imports. Keep destination preflight, `--force`,
  atomic publication, manifest target stamping, and SQL conversion in
  the plugin. Until then, keep the local implementations for older Osh
  releases.

## Alternatives considered

- **`pg_dump -Fc` custom format as intermediate** — rejected:
  `pg_restore` refuses dumps written by newer `pg_dump` majors
  ("unsupported version in file header"), which is exactly the
  downgrade case this command exists for. Plain SQL is the only format
  both directions tolerate.
- **Bundle filestore via `docker cp` for container runtimes** —
  superseded: `osh.db.export_filestore` streams the filestore out of
  any runtime, so `--filestore` works for container runtimes and fails
  when unavailable instead of warn-and-skip.
- **Require `--from-db` explicitly (no implicit project DB)** — rejected:
  "convert my project DB" is the dominant use case; implicit keeps the
  command to one word.

## Tasks

- [x] Spec
- [x] Failing tests: plain-SQL input, `PGDMP` rejection, `--from-db`,
      implicit project DB, `--from-db`+`INPUT` conflict, outside-project
      errors, `--filestore` inclusion/skip, manifest `modules`,
      `--container-db` rename, dry-run for DB mode
- [x] `core.convert` accepts zip/SQL/stdin; `core.convert_db` added
- [x] `commands.py` new options and source resolution
- [x] README + this spec updated; tests green; pre-commit clean
- [x] Delegate SQL conversion to `pgdump-convert` package; plugin owns
      zip/manifest/filestore; `--docker-test`/`--docker-import` pass-through
- [x] Implement and verify the CLI reliability follow-up.
