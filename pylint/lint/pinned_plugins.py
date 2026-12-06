# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Pinned-plugin mode (``pylint --pinned-plugins FILE``).

A pinned-plugins manifest is a UTF-8 JSON object mapping a single Python
identifier (the plugin key) to an object with exactly two keys:

* ``path`` -- a mutually distinct absolute ``.py`` path pointing at a regular
  file (the plugin is a single file);
* ``sha256`` -- the lowercase hexadecimal SHA-256 digest of the plugin file's
  raw bytes (always 64 characters).

Every manifest entry is read and its digest verified *before* any plugin module
is loaded.  The verified bytes are then frozen in an in-memory finder backed by
that byte batch: once verification has succeeded, replacing or deleting the
manifest or any plugin path on disk can no longer influence option
registration, the ``load_configuration`` callback or the serial/parallel
checks.  Plugin modules are loaded under process-unique synthetic names from
the frozen bytes, so a same-named module available on ``sys.path`` (or in the
ambient environment) can never shadow the pinned bytes.

Command line surface in this mode is intentionally narrow:

* ``--pinned-plugins FILE`` (exactly once);
* ``-j/--jobs N`` with ``N`` a positive integer (default ``1``);
* ``-f/--output-format json2`` (json2 is the only accepted/forced format);
* ``--enable``/``--disable`` (and their short forms);
* every option registered by the pinned plugins through their normal
  ``register(linter)`` hook, keeping the plugin-declared type and default;
* the lint targets (at least one positional argument).

No auto-discovered configuration file (``pylintrc``/``pyproject.toml``/
``setup.cfg``/``tox.ini``/``PYLINTRC``) is read and the preprocessing options
that touch ``Run`` state (``--rcfile``, ``--output``, ``--init-hook``,
``--load-plugins`` ...) are not part of the accepted grammar.

All validation/loading failures return exit status ``32`` with an empty
stdout and never scan a target.  A successful run drives the ordinary Pylint
pipeline (so plugin and built-in diagnostics share the json2 ``messages``,
statistics and category exit bits).  Parallel jobs use a pinned-specific pool
whose workers build a fresh linter from the frozen byte batch: unlike the
stock parallel initializer they never unpickle a linter that already contains
the plugin checkers and then re-register the same plugins (which would double
every plugin diagnostic).
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.abc
import importlib.util
import io
import json
import keyword
import os
import re
import stat
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any, TextIO

from pylint.config.config_initialization import _config_initialization
from pylint.config.exceptions import ArgumentPreprocessingError
from pylint.lint import parallel as parallel_module
from pylint.lint.expand_modules import discover_package_path
from pylint.lint.parallel import _merge_mapreduce_data, _worker_check_single_file
from pylint.lint.pylinter import PyLinter
from pylint.reporters.collecting_reporter import CollectingReporter
from pylint.utils import merge_stats

try:
    from concurrent.futures import ProcessPoolExecutor
except ImportError:  # pragma: no cover
    ProcessPoolExecutor = None  # type: ignore[assignment,misc]

PINNED_PLUGINS_OPTION = "--pinned-plugins"

#: Strict shape of the ``sha256`` field: exactly 64 lowercase hex digits.
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")

#: Fixed envelope flag spellings understood before plugin options are known.
_JOBS_FLAGS = frozenset({"-j", "--jobs"})
_FORMAT_FLAGS = frozenset({"-f", "--output-format"})
_ENVELOPE_VALUE_FLAGS = _JOBS_FLAGS | _FORMAT_FLAGS

_MODULE_COUNTER = count()


class PinnedPluginsError(Exception):
    """A pinned-plugins invocation, manifest or plugin batch is invalid.

    Every such error makes the command exit with status ``32`` and write
    nothing to stdout.
    """


# Backwards-friendly alias for callers/tests using the shorter name.
PinnedPluginError = PinnedPluginsError


@dataclass(frozen=True)
class PinnedPluginEntry:
    """One verified manifest entry with its frozen raw bytes."""

    key: str
    path: str
    sha256: str
    data: bytes
    module_name: str


@dataclass(frozen=True)
class PinnedManifest:
    """The fully verified manifest: all entries and their frozen bytes."""

    file: str
    entries: tuple[PinnedPluginEntry, ...]

    def worker_entries(self) -> tuple[tuple[str, bytes, str], ...]:
        """Picklable ``(module_name, raw_bytes, origin_path)`` tuples."""
        return tuple(
            (entry.module_name, entry.data, entry.path) for entry in self.entries
        )


@dataclass(frozen=True)
class ValidatedPinnedCLI:
    """The result of the strict pinned-mode command line walk."""

    targets: tuple[str, ...]
    jobs: int
    format_provided: bool


@dataclass(frozen=True)
class PinnedPluginsArgs:
    """The fixed envelope of a pinned-plugins command line.

    Plugin-registered options are intentionally left in ``remaining``: their
    accepted spellings and types are only known after the pinned plugins have
    been registered on the linter.
    """

    manifest_file: str
    jobs: int = 1
    output_format: str | None = None
    remaining: tuple[str, ...] = ()


class _FrozenByteLoader(importlib.abc.Loader):
    """A loader that executes a fixed in-memory byte batch."""

    def __init__(self, data: bytes, origin: str) -> None:
        self._data = data
        self._origin = origin

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None

    def exec_module(self, module: Any) -> None:
        # The origin is the (possibly since replaced/deleted) declared path;
        # the executed code is unambiguously the verified byte batch.
        module.__file__ = self._origin
        module.__cached__ = None
        code = compile(self._data, self._origin, "exec")
        exec(code, module.__dict__)  # pylint: disable=exec-used


class _FrozenByteFinder(importlib.abc.MetaPathFinder):
    """Meta-path finder serving pinned plugin modules from frozen bytes."""

    def __init__(self) -> None:
        self._loaders: dict[str, _FrozenByteLoader] = {}

    def add(self, module_name: str, data: bytes, origin: str) -> None:
        self._loaders[module_name] = _FrozenByteLoader(data, origin)

    def find_spec(
        self,
        fullname: str,
        _path: Sequence[str] | None = None,
        _target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        loader = self._loaders.get(fullname)
        if loader is None:
            return None
        return importlib.util.spec_from_loader(
            fullname, loader, origin=loader._origin  # noqa: SLF001
        )


#: Process-wide finder so parent and (forked) workers share the frozen batch.
_FROZEN_FINDER = _FrozenByteFinder()
_FINDER_INSTALLED = False


def _install_frozen_finder() -> None:
    global _FINDER_INSTALLED  # pylint: disable=global-statement
    if not _FINDER_INSTALLED:
        # First position: pinned bytes win over any FileFinder/cwd/site module
        # with the same (synthetic) name.
        sys.meta_path.insert(0, _FROZEN_FINDER)
        _FINDER_INSTALLED = True


def pinned_plugins_requested(args: Sequence[str]) -> bool:
    """Return whether ``args`` contain the ``--pinned-plugins`` flag."""
    return any(
        argument == PINNED_PLUGINS_OPTION
        or argument.startswith(f"{PINNED_PLUGINS_OPTION}=")
        for argument in args
    )


def extract_pinned_plugins_argument(
    args: Sequence[str],
) -> tuple[str | None, list[str]]:
    """Extract the single ``--pinned-plugins FILE`` token pair.

    Returns ``(manifest_file, remaining_args)``.  Raises
    :class:`PinnedPluginsError` when the flag is repeated or lacks a value.
    """
    manifest_file: str | None = None
    remaining: list[str] = []
    occurrences = 0
    i = 0
    while i < len(args):
        token = args[i]
        if token == PINNED_PLUGINS_OPTION:
            occurrences += 1
            if i + 1 >= len(args):
                raise PinnedPluginsError(
                    f"Option {PINNED_PLUGINS_OPTION} expects a manifest file path."
                )
            manifest_file = args[i + 1]
            i += 2
            continue
        if token.startswith(f"{PINNED_PLUGINS_OPTION}="):
            occurrences += 1
            value = token[len(PINNED_PLUGINS_OPTION) + 1 :]
            if not value:
                raise PinnedPluginsError(
                    f"Option {PINNED_PLUGINS_OPTION} expects a manifest file path."
                )
            manifest_file = value
            i += 1
            continue
        remaining.append(token)
        i += 1

    if occurrences > 1:
        raise PinnedPluginsError(
            f"Option {PINNED_PLUGINS_OPTION} can only be given once."
        )
    if occurrences == 0:
        return None, list(args)
    assert manifest_file is not None
    return manifest_file, remaining


def parse_pinned_plugins_args(argv: Sequence[str]) -> PinnedPluginsArgs:
    """Parse the fixed pinned-mode envelope (manifest, jobs, output format).

    This is the linter-independent counterpart of
    :func:`extract_pinned_plugins_argument`; options registered by the pinned
    plugins stay in ``remaining`` and are validated later against the fully
    built argument parser.
    """
    manifest_file, remaining = extract_pinned_plugins_argument(argv)
    if manifest_file is None:
        raise PinnedPluginsError(
            f"Missing required option: {PINNED_PLUGINS_OPTION} FILE."
        )

    jobs = 1
    output_format: str | None = None
    i = 0
    while i < len(remaining):
        token = remaining[i]

        if token in _ENVELOPE_VALUE_FLAGS:
            if i + 1 >= len(remaining):
                raise PinnedPluginsError(f"Option {token} expects a value.")
            value = remaining[i + 1]
            if token in _JOBS_FLAGS:
                jobs = _parse_positive_jobs(value)
            else:
                output_format = value
                if value != "json2":
                    raise PinnedPluginsError(
                        "Pinned-plugins mode only supports the json2 output "
                        f"format, got {value!r}."
                    )
            i += 2
            continue

        if token.startswith("--jobs="):
            jobs = _parse_positive_jobs(token.split("=", 1)[1])
        elif token.startswith("--output-format="):
            output_format = token.split("=", 1)[1]
            if output_format != "json2":
                raise PinnedPluginsError(
                    "Pinned-plugins mode only supports the json2 output format, "
                    f"got {output_format!r}."
                )
        elif token.startswith("-j") and len(token) > 2:
            value = token[2:]
            jobs = _parse_positive_jobs(value[1:] if value.startswith("=") else value)
        elif token.startswith("-f") and len(token) > 2:
            value = token[2:]
            output_format = value[1:] if value.startswith("=") else value
            if output_format != "json2":
                raise PinnedPluginsError(
                    "Pinned-plugins mode only supports the json2 output format, "
                    f"got {output_format!r}."
                )
        i += 1

    return PinnedPluginsArgs(
        manifest_file=manifest_file,
        jobs=jobs,
        output_format=output_format,
        remaining=tuple(remaining),
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object hook rejecting repeated keys at every nesting level."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PinnedPluginsError(f"Duplicate key {key!r} in pinned plugins manifest.")
        result[key] = value
    return result


def _parse_positive_jobs(value: str) -> int:
    if not value or not value.isascii() or not value.isdigit():
        raise PinnedPluginsError(
            f"Invalid value for -j/--jobs: {value!r}; expected a positive integer."
        )
    jobs = int(value)
    if jobs <= 0:
        raise PinnedPluginsError(
            f"Invalid value for -j/--jobs: {value!r}; must be a positive integer."
        )
    return jobs


def load_pinned_manifest(manifest_file: str) -> PinnedManifest:
    """Read, validate and verify a pinned-plugins manifest.

    All entries are read and their digests checked before this function
    returns; the returned :class:`PinnedManifest` owns the frozen bytes.
    """
    try:
        raw = Path(manifest_file).read_bytes()
    except OSError as exc:
        raise PinnedPluginsError(
            f"Cannot read pinned plugins manifest {manifest_file!r}: {exc}"
        ) from exc

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PinnedPluginsError(
            f"Pinned plugins manifest {manifest_file!r} is not valid UTF-8: {exc}"
        ) from exc

    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    except json.JSONDecodeError as exc:
        raise PinnedPluginsError(
            f"Pinned plugins manifest {manifest_file!r} is not valid JSON: "
            f"{exc.msg} (line {exc.lineno}, column {exc.colno})."
        ) from exc

    if not isinstance(data, dict) or not data:
        raise PinnedPluginsError(
            "Pinned plugins manifest must be a non-empty JSON object mapping "
            "plugin identifiers to {path, sha256} objects."
        )

    entries: list[PinnedPluginEntry] = []
    seen_paths: set[str] = set()
    for key, raw_value in data.items():
        if not isinstance(key, str) or not key.isidentifier() or keyword.iskeyword(key):
            raise PinnedPluginsError(
                f"Invalid plugin key {key!r}: keys must be a single Python "
                "identifier and must not be a Python keyword."
            )

        if not isinstance(raw_value, dict) or set(raw_value) != {"path", "sha256"}:
            raise PinnedPluginsError(
                f"Plugin {key!r}: value must be a JSON object containing exactly "
                "the 'path' and 'sha256' keys."
            )

        plugin_path = raw_value["path"]
        expected_digest = raw_value["sha256"]

        if not isinstance(plugin_path, str) or not os.path.isabs(plugin_path):
            raise PinnedPluginsError(
                f"Plugin {key!r}: 'path' must be an absolute path, got "
                f"{plugin_path!r}."
            )
        if not plugin_path.endswith(".py"):
            raise PinnedPluginsError(
                f"Plugin {key!r}: 'path' must point to a '.py' file, got "
                f"{plugin_path!r}."
            )
        if plugin_path in seen_paths:
            raise PinnedPluginsError(
                f"Plugin {key!r}: duplicate plugin path {plugin_path!r}; every "
                "manifest path must be distinct."
            )
        seen_paths.add(plugin_path)

        if not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(
            expected_digest
        ):
            raise PinnedPluginsError(
                f"Plugin {key!r}: 'sha256' must be a 64-character lowercase "
                "hexadecimal SHA-256 digest."
            )

        try:
            stat_result = os.stat(plugin_path)
        except OSError as exc:
            raise PinnedPluginsError(
                f"Plugin {key!r}: cannot stat plugin file {plugin_path!r}: {exc}"
            ) from exc
        if not stat.S_ISREG(stat_result.st_mode):
            raise PinnedPluginsError(
                f"Plugin {key!r}: {plugin_path!r} is not a regular file."
            )

        try:
            plugin_bytes = Path(plugin_path).read_bytes()
        except OSError as exc:
            raise PinnedPluginsError(
                f"Plugin {key!r}: cannot read plugin file {plugin_path!r}: {exc}"
            ) from exc

        actual_digest = hashlib.sha256(plugin_bytes).hexdigest()
        if actual_digest != expected_digest:
            raise PinnedPluginsError(
                f"Plugin {key!r}: SHA-256 digest mismatch for {plugin_path!r}: "
                f"manifest declares {expected_digest}, file bytes hash to "
                f"{actual_digest}."
            )

        module_name = f"_pylint_pinned_plugin_{os.getpid()}_{next(_MODULE_COUNTER)}"
        entries.append(
            PinnedPluginEntry(
                key=key,
                path=plugin_path,
                sha256=expected_digest,
                data=plugin_bytes,
                module_name=module_name,
            )
        )

    return PinnedManifest(file=manifest_file, entries=tuple(entries))


# Common alternative names used by callers/tests.
PinnedPlugin = PinnedPluginEntry


def load_pinned_plugins(manifest_file: str) -> tuple[PinnedPluginEntry, ...]:
    """Verify a manifest and return its frozen plugin entries."""
    return load_pinned_manifest(manifest_file).entries


load_pinned_plugins_manifest = load_pinned_manifest
read_pinned_manifest = load_pinned_manifest
parse_pinned_manifest = load_pinned_manifest


def _register_frozen_entries(
    linter: PyLinter,
    entries: Sequence[tuple[str, bytes, str] | PinnedPluginEntry],
) -> None:
    """Load the frozen byte batch and invoke each plugin's ``register``.

    Plugin modules are imported from the in-memory finder under their
    process-unique names; ``register(linter)`` runs with stdout/stderr
    captured so a misbehaving plugin cannot pollute the json2 stream before
    the run is rejected.
    """
    _install_frozen_finder()
    for entry in entries:
        if isinstance(entry, PinnedPluginEntry):
            module_name = entry.module_name
            data = entry.data
            origin = entry.path
            key = entry.key
        else:
            module_name, data, origin = entry
            key = module_name

        _FROZEN_FINDER.add(module_name, data, origin)
        try:
            module = importlib.import_module(module_name)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                io.StringIO()
            ):
                register = getattr(module, "register", None)
                if not callable(register):
                    raise PinnedPluginsError(
                        f"Pinned plugin {key!r} ({origin}) does not define a "
                        "callable register(linter) function."
                    )
                register(linter)
        except PinnedPluginsError:
            raise
        except Exception as exc:
            raise PinnedPluginsError(
                f"Failed to load or register pinned plugin {key!r} ({origin}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        # Storing the module makes _config_initialization invoke
        # load_configuration(linter) and mirrors the normal plugin registry.
        linter._dynamic_plugins[module_name] = module  # noqa: SLF001


def _core_allowed_action_ids(linter: PyLinter) -> set[int]:
    """Action objects implementing the always-allowed core options."""
    allowed_dests = {"enable", "disable", "jobs", "output_format"}
    return {
        id(action)
        for action in linter._arg_parser._actions  # noqa: SLF001
        if getattr(action, "dest", None) in allowed_dests
    }


def _note_option_value(
    action: Any, value: str, state: dict[str, Any], token: str
) -> None:
    if getattr(action, "dest", None) == "jobs":
        state["jobs"] = _parse_positive_jobs(value)
    elif getattr(action, "dest", None) == "output_format":
        state["format_provided"] = True
        if value != "json2":
            raise PinnedPluginsError(
                "Pinned-plugins mode only supports the json2 output format, "
                f"got {value!r} in {token!r}."
            )


def _validate_pinned_cli(  # pylint: disable=too-many-statements
    argv: Sequence[str],
    parser: Any,
    allowed_action_ids: set[int],
) -> ValidatedPinnedCLI:
    """Walk ``argv`` enforcing the narrow pinned-mode option grammar.

    The parser already contains the options registered by the pinned plugins
    (with their declared types/defaults); this walk only decides whether each
    option token belongs to the accepted surface and skips option values using
    argparse action arity metadata.  The authoritative type conversion and
    parsing happen later through Pylint's own parser.
    """
    action_map = parser._option_string_actions  # noqa: SLF001
    targets: list[str] = []
    state: dict[str, Any] = {"jobs": 1, "format_provided": False}
    n_args = len(argv)
    i = 0

    while i < n_args:
        token = argv[i]

        if token == "--":
            targets.extend(argv[i + 1 :])
            break

        if token == "-" or not token.startswith("-"):
            targets.append(token)
            i += 1
            continue

        # Long options, with or without an attached ``=value``.
        if token.startswith("--"):
            name, has_equals, attached_value = token.partition("=")
            action = action_map.get(name)
            if action is None or id(action) not in allowed_action_ids:
                raise PinnedPluginsError(
                    f"Unsupported option in pinned-plugins mode: {token!r}."
                )

            if has_equals:
                _note_option_value(action, attached_value, state, token)
                i += 1
                continue

            if getattr(action, "nargs", None) == 0:
                i += 1
                continue

            if i + 1 >= n_args:
                raise PinnedPluginsError(f"Option {name!r} expects a value.")
            _note_option_value(action, argv[i + 1], state, token)
            i += 2
            continue

        # Short options and clusters (``-j2``, ``-fjson2``, ``-eE0401``, ...).
        body = token[1:]
        pos = 0
        advance = 1  # how many argv tokens to consume for this whole token
        while pos < len(body):
            short_name = f"-{body[pos]}"
            action = action_map.get(short_name)
            if action is None or id(action) not in allowed_action_ids:
                raise PinnedPluginsError(
                    f"Unsupported option in pinned-plugins mode: {token!r}."
                )

            if getattr(action, "nargs", None) == 0:
                # Boolean short flag: keep walking the cluster.
                pos += 1
                continue

            remainder = body[pos + 1 :]
            if remainder:
                # Attached value (``-j2``, ``-fjson2``, ``-eE0401``).
                value = remainder[1:] if remainder.startswith("=") else remainder
                _note_option_value(action, value, state, token)
            else:
                # Separate value (``-j 2``).
                if i + 1 >= n_args:
                    raise PinnedPluginsError(f"Option {short_name!r} expects a value.")
                _note_option_value(action, argv[i + 1], state, token)
                advance = 2
            break

        i += advance

    if not targets:
        raise PinnedPluginsError(
            "At least one target file, module or directory must be provided."
        )

    return ValidatedPinnedCLI(
        targets=tuple(targets),
        jobs=state["jobs"],
        format_provided=state["format_provided"],
    )


def _build_parent_linter(bundle: PinnedManifest) -> tuple[PyLinter, set[int]]:
    """Create the parent linter, load built-ins and register pinned plugins."""
    linter = PyLinter()
    # Built-in checkers/reporters first so their options exist in the parser
    # when we snapshot the action set the pinned plugins add.
    linter.load_default_plugins()
    builtin_action_ids = {
        id(action) for action in linter._arg_parser._actions  # noqa: SLF001
    }
    _register_frozen_entries(linter, bundle.entries)
    plugin_action_ids = {
        id(action) for action in linter._arg_parser._actions  # noqa: SLF001
    } - builtin_action_ids
    allowed_action_ids = _core_allowed_action_ids(linter) | plugin_action_ids
    return linter, allowed_action_ids


def _build_worker_linter(
    entries: tuple[tuple[str, bytes, str], ...],
    argv: Sequence[str],
) -> PyLinter:
    """Build and fully configure a fresh linter inside a parallel worker.

    The pinned plugins are loaded from the frozen byte tuples passed through
    the pool initializer; each plugin is registered exactly once, so worker
    diagnostics match the serial run one-for-one.
    """
    linter = PyLinter()
    linter.load_default_plugins()
    _register_frozen_entries(linter, entries)
    _configure_linter_from_cli(linter, list(argv))
    # Parallel workers never persist the result cache.
    linter.config.persistent = False
    return linter


def _configure_linter_from_cli(linter: PyLinter, argv: list[str]) -> list[str]:
    """Run Pylint's native CLI/config initialization without config discovery."""
    try:
        return _config_initialization(
            linter, argv, reporter=None, config_file=None, verbose_mode=False
        )
    except ArgumentPreprocessingError as exc:
        raise PinnedPluginsError(str(exc)) from exc
    except SystemExit as exc:
        # argparse/configuration errors already wrote to stderr; the pinned
        # contract maps every argument failure to status 32 with empty stdout.
        code = exc.code if isinstance(exc.code, int) else 32
        raise PinnedPluginsError(
            f"Invalid command line arguments (parser exit status {code})."
        ) from exc


def _pinned_worker_initialize(
    entries: tuple[tuple[str, bytes, str], ...],
    argv: Sequence[str],
    extra_packages_paths: Sequence[str] | None = None,
) -> None:
    """Pool initializer: build the worker linter from the frozen byte batch."""
    linter = _build_worker_linter(entries, argv)
    linter.set_reporter(CollectingReporter())
    linter.open()
    parallel_module._worker_linter = linter  # noqa: SLF001
    if extra_packages_paths:
        parallel_module._augment_sys_path(extra_packages_paths)  # noqa: SLF001


def _check_pinned_parallel(
    linter: PyLinter,
    jobs: int,
    files: Any,
    extra_packages_paths: Sequence[str],
    bundle: PinnedManifest,
    argv: Sequence[str],
) -> None:
    """Native-style parallel checking with frozen, single-registration plugins."""
    if ProcessPoolExecutor is None:  # pragma: no cover
        raise PinnedPluginsError(
            "concurrent.futures.ProcessPoolExecutor is unavailable; cannot run "
            "pinned plugins with -j > 1."
        )

    initializer = functools.partial(
        _pinned_worker_initialize,
        entries=bundle.worker_entries(),
        argv=tuple(argv),
        extra_packages_paths=tuple(extra_packages_paths),
    )

    with ProcessPoolExecutor(max_workers=jobs, initializer=initializer) as executor:
        linter.open()
        all_stats: list[Any] = []
        all_mapreduce_data: defaultdict[int, list[defaultdict[str, list[Any]]]] = (
            defaultdict(list)
        )

        for (
            worker_idx,
            module,
            file_path,
            base_name,
            messages,
            stats,
            msg_status,
            mapreduce_data,
        ) in executor.map(_worker_check_single_file, files):
            linter.file_state.base_name = base_name
            linter.file_state._is_base_filestate = False
            linter.set_current_module(module, file_path)
            for message in messages:
                linter.reporter.handle_message(message)
            all_stats.append(stats)
            all_mapreduce_data[worker_idx].append(mapreduce_data)
            linter.msg_status |= msg_status

    _merge_mapreduce_data(linter, all_mapreduce_data)
    linter.stats = merge_stats([linter.stats, *all_stats])


def _compute_exit_code(linter: PyLinter, score_value: int | None) -> int:
    """Mirror :class:`pylint.lint.run.Run`'s final exit-code decision."""
    if linter.config.exit_zero:
        return 0
    if linter.any_fail_on_issues():
        return linter.msg_status or 1
    if score_value is not None:
        if score_value >= linter.config.fail_under:
            return 0
        return linter.msg_status or 1
    return linter.msg_status


def run_pinned_plugins(
    argv: Sequence[str],
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run a pinned-plugins invocation and return the process exit status.

    Validation/loading/argument failures return ``32`` and never write to
    ``out``.  Successful runs write the single json2 document to ``out``
    (default ``sys.stdout``) and return Pylint's category status code.
    """
    output_stream: TextIO = out if out is not None else sys.stdout
    error_stream: TextIO = err if err is not None else sys.stderr

    try:  # pylint: disable=too-many-try-statements
        manifest_file, cli_argv = extract_pinned_plugins_argument(argv)
        if manifest_file is None:
            raise PinnedPluginsError(
                f"Missing required option: {PINNED_PLUGINS_OPTION} FILE."
            )

        # Phase 1: verify the whole manifest and freeze every plugin byte batch
        # before any plugin module is imported or registered.
        bundle = load_pinned_manifest(manifest_file)

        # Phase 2: build the linter and register the frozen plugins so their
        # options exist for the strict grammar walk.
        linter, allowed_action_ids = _build_parent_linter(bundle)

        # Phase 3: strict whitelist / envelope validation.
        validated = _validate_pinned_cli(
            cli_argv, linter._arg_parser, allowed_action_ids  # noqa: SLF001
        )

        parser_argv = list(cli_argv)
        if not validated.format_provided:
            # The mode always speaks json2; make the native parser install the
            # JSON2Reporter even when the caller omitted -f.
            parser_argv.append("--output-format=json2")

        # Phase 4: native parsing, type conversion, enable/disable actions and
        # the plugin load_configuration callback (which sees the effective CLI
        # values). No configuration file is read.
        targets = _configure_linter_from_cli(linter, parser_argv)
        linter.config.persistent = False
        if out is not None:
            linter.reporter.out = output_stream

        jobs = linter.config.jobs
        if not isinstance(jobs, int) or jobs < 1:
            # The walk already rejects non-positive raw values; this is a
            # defensive guard for namespace defaults.
            raise PinnedPluginsError(
                f"Jobs number ({jobs}) must be a positive integer."
            )

        # Phase 5: check. Serial uses the proven in-process pipeline; parallel
        # uses the pinned pool that loads the same frozen bytes in workers.
        if jobs <= 1:
            linter.check(targets)
        else:
            extra_packages_paths = list(
                dict.fromkeys(
                    discover_package_path(
                        target, linter.config.source_roots
                    )
                    for target in targets
                ).keys()
            )
            file_items = linter._iterate_file_descrs(targets)  # noqa: SLF001
            _check_pinned_parallel(
                linter,
                jobs,
                file_items,
                extra_packages_paths,
                bundle,
                parser_argv,
            )

        score_value = linter.generate_reports(verbose=False)
        return _compute_exit_code(linter, score_value)

    except PinnedPluginsError as exc:
        print(f"pylint: {exc}", file=error_stream)
        return 32
    except SystemExit as exc:
        # Defensive: any argparse/parser SystemExit escaping the configured
        # pipeline is still a parameter failure with empty stdout.
        code = exc.code if isinstance(exc.code, int) else 32
        print(
            f"pylint: command line processing failed with status {code}.",
            file=error_stream,
        )
        return 32
