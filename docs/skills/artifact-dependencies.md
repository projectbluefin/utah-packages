---
name: artifact-dependencies
description: Verify dependency updates for the CI artifact download helper.
metadata:
  type: procedure
---

# Artifact helper dependencies

The download helper installs the upload library too. For a finding in
`tools/fetch-artifacts/package-lock.json`, check the parent package before
applying an override. In #1734, `archiver-utils` required `glob` 10, so
refreshing the lock alone could not select the patched major version.
The separate `readdir-glob` branch uses its own copy of `minimatch`.

After updating the lock, check both branches and run the helper tests
from the repository root.

```sh
npm ci --prefix tools/fetch-artifacts --ignore-scripts --no-audit --no-fund
npm ls glob minimatch --prefix tools/fetch-artifacts
python3 -m unittest tests.test_fetch_artifacts
```

For a major `glob` update, check that `archiver-utils` still expands a
pattern through `glob.sync`. The download tests use exact names.

```sh
node -e "require('node:assert/strict').deepEqual(require('./tools/fetch-artifacts/node_modules/archiver-utils/file').expand('tools/fetch-artifacts/*.mjs'), ['tools/fetch-artifacts/fetch.mjs'])"
```
