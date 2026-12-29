#!/usr/bin/env bash
set -euo pipefail

python_bin="${PYTHON:?Set PYTHON to the interpreter selected by setup-python}"
revision="$(git rev-parse HEAD)"
test "$revision" = "${GITHUB_SHA:-$revision}"
"$python_bin" --version
"$python_bin" -m unittest discover -v
# Default discovery skips the hidden .github directory.
"$python_bin" -IB -m unittest discover -s .github/actions/s3-artifact -v
node --test web/tests/*.test.mjs
node --check web/app.js
node --check web/resources.js

work="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/duankou-ci.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
asset="$("$python_bin" scripts/package_release.py --revision "$revision" --output "$work/pkg")"
(cd "$work/pkg" && shasum -a 256 -c SHA256SUMS)
mkdir "$work/smoke"
tar -xzf "$work/pkg/$asset" -C "$work/smoke"
"$python_bin" "$work/smoke/fuwu_update.py" --help
(cd "$work/smoke" && "$python_bin" -c 'import server')
