# Conventions

## Versions

- CalVer, the release date: `YYYY.M.D`, no leading zeros. A second release the
  same day is `YYYY.M.D.1`. The git tag is `v` + the version.
- A release is what goes to production, not every merge.

## Changelog

Every branch that changes behaviour or deployment adds to `Unreleased` in
`docs/changelog.md`:

- **Changes**: what is different, one line each, with the branch name.
- **Deploy**: migrations, new `.env` values, profiles to rebuild, one-off steps.
  Write `none` where there is nothing to do.

## Releasing

1. In `docs/changelog.md`, rename `Unreleased` to the version and add a new
   empty `Unreleased` above it.
2. Set the version in `pyproject.toml` and `wsnotifier/__init__.py`.
3. Commit, merge to `master`, and tag the merge:
   `git tag -a v2026.11.30 -m "2026.11.30"`.
4. Push both: `git push origin master v2026.11.30`. A plain `git push` leaves
   the tag behind.
