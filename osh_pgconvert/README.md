# osh-pgconvert

Convert a PostgreSQL dump for an older PostgreSQL version and package
it as an Odoo ZIP. For example, convert a PostgreSQL 18 backup for
PostgreSQL 16 on Odoo.sh.

```
osh db dump-convert [INPUT] [OUTPUT] [--to MAJOR] [--output PATH]
                    [--force] [--image IMAGE] [--container-db NAME]
                    [--from-db NAME] [--filestore]
                    [--docker-test|--docker-import] [--dry-run]
                    [--allow-restore-errors]
```

Typical workflow — replace `mydb` with the source database name,
convert the export, then run the restore in the target project (it
defaults to the branch database):

```bash
osh db backup db://mydb ./backup.zip --format zip
osh db dump-convert backup.zip --to 16 --output backup-pg16.zip
osh db restore backup-pg16.zip
```

`--to` is a PostgreSQL major version (10 or later). It sets the
intended target — stamped into the manifest's `pg_version` — and does
not select transform rules.

## Sources

- **File or stdin:** Use an Odoo ZIP, plain SQL (`pg_dump -Fp`), or
  SQL compressed once with gzip. Use `-` to read stdin. Custom-format
  and tar dumps aren't supported.
- **Database:** Use `--from-db NAME`, or omit the input inside an Osh
  project to export its current database. Use `--filestore` to include
  attachments. If Osh can't export them, conversion fails.

The output ZIP always contains plain `dump.sql`. ZIP inputs keep their
`filestore/` and `manifest.json` when present; a manifest must be a
UTF-8 JSON object. Database exports create a manifest with the
installed module list.

## Output

Use `--output PATH` or a positional output, not both. Use
`--output -` to write only ZIP bytes to stdout:

```bash
cat dump.sql | osh db dump-convert - --output - > backup-pg16.zip
```

Without an explicit output the name derives from the source:

- File input: `<input>-pg<to>.zip` next to it (`dump.sql.gz` becomes
  `dump-pg16.zip`).
- Database source: `<db>-pg<to>.zip` in the current folder.
- Stdin: stdout.

Osh writes the complete ZIP before publishing it and won't replace an
existing file without `--force`. If the destination doesn't support
hard links, use another filesystem or `--output -`.

## Docker Verification

Docker is optional. Both modes check that the running PostgreSQL
version matches `--to`, even with a custom image. They test SQL only,
not the filestore or manifest.

- `--docker-test`: Restore the SQL, then remove the container.
- `--docker-import`: Restore the SQL and leave the container running
  for inspection, even if the restore fails.

The restore stops at the first SQL error. Use `--allow-restore-errors`
to continue past statement errors; a nonzero `psql` exit still fails.
`--image`, `--container-db`, and `--allow-restore-errors` require a
Docker mode.

## Install

Normal installs include the conversion engine — the
[`pgdump-convert`](https://github.com/OdooEssentials/pgdump-convert)
package is a dependency of `osh-pgconvert`. If it's missing (e.g. an
older install), the command says so and prints the fix:

```bash
pipx inject osh "pgdump-convert @ git+https://github.com/OdooEssentials/pgdump-convert.git"
```

Docker verification is optional, but an older converter must be
upgraded for the Docker modes:

```bash
pipx runpip osh install --upgrade "pgdump-convert @ git+https://github.com/OdooEssentials/pgdump-convert.git"
```
