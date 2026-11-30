# Notes

## Deferred: knowing which version is running

Versions are tracked in git only. A container does not know its own, so a
profile left out of an update goes stale unnoticed. Not done yet:

- the version and commit baked into each image (build args)
- `scripts/deploy.sh`, rebuilding every profile and comparing their versions
- `wsnotifier version`
- `reports.version`, the code each run was made by
