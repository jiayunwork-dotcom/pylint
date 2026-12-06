# Pinned plugins for Pylint (`--pinned-plugins`)

This directory is a self-contained example of the reviewed-plugin pinning
workflow used by CI: reviewers approve a plugin file and its SHA-256 digest
in a manifest, and every Pylint run loads exactly those reviewed bytes.

## Files

- `pinned-manifest.json` — the pinned **名单 (manifest)**. A UTF-8 JSON,
  non-empty object. Each key is a single Python identifier that is not a
  keyword; each value contains exactly `path` and `sha256`.
- `plugins/pinned_demo_plugin.py` — the reviewed single-file plugin. It only
  uses the Python standard library and Pylint, exposes `register(linter)` and
  optionally `load_configuration(linter)`, and registers a checker with two
  custom options (`--pinned-demo-greeting` string, `--pinned-demo-loud` yes/no).
- `targets/sample.py` — a small target with one unused import and one missing
  function docstring, so built-in and plugin diagnostics appear together.
- `build_manifest.py` — optional helper that recomputes the manifest hashes
  from `plugins/*.py`. The committed manifest is the reviewed artifact; do not
  regenerate it without re-reviewing the plugin bytes.

## Manifest format

```json
{
  "pinned_demo_plugin": {
    "path": "/workspace/examples/pinned_plugins/plugins/pinned_demo_plugin.py",
    "sha256": "d3718e67239b081db64524806cee41f65946c43d692e8fe620e45212b7c3363a"
  }
}
```

Rules enforced by `pylint --pinned-plugins FILE`:

- `FILE` is UTF-8 JSON and a non-empty object; duplicate JSON keys (at any
  level) are rejected.
- Every key is one Python identifier (`str.isidentifier()`) and is not a
  Python keyword (`class`, `def`, `None`, ...).
- Each value has exactly `path` and `sha256`. `path` is a mutually distinct
  **absolute** `.py` path pointing at a regular file; `sha256` is the
  lowercase 64-character hexadecimal SHA-256 of the plugin's **raw bytes**.
- The whole batch is read and all digests are verified before the first
  plugin is imported. The verified bytes are frozen in memory; deleting or
  replacing the manifest or plugin files afterwards cannot change
  registration, the configuration callback or serial/parallel checks.
- A same-named module present elsewhere in the environment can never shadow
  the pinned bytes: plugins are loaded from the frozen bytes under
  process-unique names through a priority meta-path finder.

Any manifest/argument/loading/registration problem exits with status `32`,
writes nothing to stdout, loads no manifest plugin and scans no target.

## Invocation

The canonical CI call (manifest once, json2 output, two workers, at least one
target):

```sh
pylint \
  --pinned-plugins /workspace/examples/pinned_plugins/pinned-manifest.json \
  -j 2 \
  -f json2 \
  --pinned-demo-greeting=ci-review \
  --pinned-demo-loud=y \
  --disable=all \
  --enable=pinned-demo-message \
  /workspace/examples/pinned_plugins/targets/sample.py
```

Equivalent module invocation from any directory (useful when Pylint is run
from a source checkout without installing it):

```sh
PYTHONPATH=/workspace python -m pylint \
  --pinned-plugins /workspace/examples/pinned_plugins/pinned-manifest.json \
  -j 2 -f json2 \
  --pinned-demo-greeting=ci-review \
  /workspace/examples/pinned_plugins/targets/sample.py
```

Running the example above prints one plugin message
(`C9001 pinned-demo-message`, `Pinned demo diagnostic: CI-REVIEW`) in the
json2 `messages` array, counts it in `statistics.messageTypeCount.convention`,
and exits with the Pylint category bitmask `16` (convention).

Without `--disable=all`, the built-in checks run as well; the json2 document
then contains the plugin diagnostic together with e.g. `W0611 unused-import` and
`C0116 missing-function-docstring`, and the exit code is the combined category
bitmask (`20 = C(16) | W(4)` for this sample):

```sh
pylint \
  --pinned-plugins /workspace/examples/pinned_plugins/pinned-manifest.json \
  -j 1 -f json2 \
  --pinned-demo-greeting=ci-review \
  /workspace/examples/pinned_plugins/targets/sample.py
```

## Accepted command line surface in pinned mode

- `--pinned-plugins FILE` — exactly once;
- `-j N` / `--jobs N` (also `-jN`, `--jobs=N`) — a positive integer, default
  `1`; `0`, negative or non-integer values are rejected with exit `32`;
- `-f json2` / `--output-format=json2` (also attached forms) — json2 is the
  only accepted format; omitting `-f` still produces json2;
- `--enable` / `--disable` and their `-e`/`-d` forms (including attached
  values and `--enable=all` ordering rules);
- every option registered by the pinned plugins — using the plugin's declared
  type and default (for example `--pinned-demo-greeting` is a string and
  `--pinned-demo-loud` is a yes/no boolean);
- one or more targets (files, modules or directories); at least one is
  required.

Everything else (`--rcfile`, `--output`, `--init-hook`, `--load-plugins`,
`--score`, `-r`, `--help`, unknown options, ...) is an argument mismatch and
exits `32` with empty stdout. No auto-discovered configuration file
(`pylintrc`, `pyproject.toml`, `setup.cfg`, `tox.ini`, `PYLINTRC`) is read.

## Determinism

Running the same manifest/targets with `-j 1`, `-j 2`, `-j 4` or with the
targets reordered yields the same set of plugin and built-in diagnostics and
the same per-category statistics and exit code (only the message order may
differ). Parallel workers build fresh linters from the same frozen byte
batch, and each pinned plugin is registered exactly once per worker, so
plugin diagnostics are never duplicated by the parallel machinery. Every
process re-verifies the manifest and digests from disk.

## Pinning your own plugin

1. Put the reviewed plugin in a single `.py` file (stdlib + Pylint only).
2. Compute its digest:

   ```sh
   sha256sum /absolute/path/to/your_plugin.py
   ```

3. Add an entry to the manifest with an identifier key and the absolute path
   and lowercase 64-character digest.
4. Review the plugin bytes and the manifest together (the digest is the
   review anchor); run the canonical invocation in CI.
