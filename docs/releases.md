# Releases and upgrades

## Versions

Logforge uses [semantic versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

- **Patch** (0.2.1): fixes only. Safe to apply without reading anything but
  the changelog.
- **Minor** (0.3.0): features; may add migrations. Before 1.0, a minor
  release may also change an API or a setting in a way that needs action: the
  changelog says so under **Changed**, with what to do.
- **Major** (1.0.0 onward): the only releases that may break compatibility.

One version covers everything: the API, the tenant and admin UIs, the schema
migrations image and the Helm chart (`appVersion`). `/health` reports it.
`scripts/check_version.py` keeps them equal, and CI fails if they drift.

## Supported versions

| Version | Fixes | Security fixes |
|---|---|---|
| The latest minor (currently 0.2) | yes | yes |
| The previous minor | no | yes, for 3 months after the next minor |
| Older | no | no |

Commercial licenses can include longer support for a version; see
[LICENSING.md](https://github.com/miteshpant/Logforge/blob/main/LICENSING.md).

## Upgrading

Back up first (`python -m backup create`, [deployment](deployment.md#backups)),
then upgrade one minor version at a time.

**Helm:**

```bash
helm upgrade logforge deploy/helm/logforge --reuse-values --set image.api.tag=0.3.0
```

The pre-upgrade hook applies new migrations before the new API pods start.
Migrations only add (`CREATE ... IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`):
the previous version keeps working against the upgraded schema, which is what
makes a rolling upgrade possible. API pods roll one at a time
(`maxUnavailable: 0`).

This is enforced, not hoped for:

- `tests/test_migration_policy.py` refuses a migration that drops, renames,
  rewrites a column or changes data, or creates or adds without
  `IF NOT EXISTS`. Four early migrations (003, 011, 014, 026) predate the rule
  and are listed in the test with the reason.
- Migrations are tracked (`schema_migrations`), and a destructive file is
  refused at runtime unless `ALLOW_DESTRUCTIVE_MIGRATIONS=true`.
- CI re-applies the whole schema to the already-migrated database after the
  live tests, as an upgrade does, and fails if anything errors.

**Docker compose:**

```bash
git pull && git checkout v0.3.0
```

```bash
./deploy.sh
```

**Rolling back:** deploy the previous version's images. The schema stays
upgraded; the previous version ignores what it doesn't know. Restore the
backup only if the changelog says a migration can't be rolled back this way.

## Verifying a release

Each release publishes, for every image (`logforge-api`, `logforge-ui`,
`logforge-admin-ui`, `logforge-migrations`):

- the image on GHCR, tagged `v0.2.0` and `0.2.0`;
- a keyless cosign signature from the release workflow;
- an SPDX SBOM attached to the GitHub release.

```bash
cosign verify ghcr.io/miteshpant/logforge-api:v0.2.0 \
  --certificate-identity-regexp 'https://github.com/miteshpant/.+/.github/workflows/release.yml@refs/tags/v.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Making a release (maintainers)

1. Set the version in `apps/api/version.py`, both UIs' `package.json` (and
   lockfiles), and the chart's `version` and `appVersion`. Check with
   `python scripts/check_version.py`.
2. Move the changelog's **Unreleased** entries under `## [X.Y.Z] - date`.
3. Merge to `main`, then tag and push:

   ```bash
   git tag -s vX.Y.Z -m "Logforge X.Y.Z"
   ```

   ```bash
   git push origin vX.Y.Z
   ```

4. The release workflow checks the tag against the version, creates the
   GitHub release from the changelog section, then builds, signs and attaches
   SBOMs for the four images.
5. Verify one image with `cosign verify` (above) and install the release with
   Helm on a test cluster before announcing it.
