# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Context matrix mode.

This module implements ``pylint --context-matrix FILE``: a single Pylint
invocation lints the same project code under several isolated deployment
contexts. Each context (a top-level key of the matrix JSON file) declares its
own ordered import roots and the files to check.

Contexts are fully isolated from one another:

* every context gets a fresh :class:`~pylint.lint.PyLinter` (and therefore a
  fresh message state, checker graph and statistics);
* project imports are resolved through the context's roots, in the order in
  which they are declared; roots of other contexts are never on ``sys.path``;
* the global astroid/Pylint caches are cleared between contexts so that a
  same-named module analysed for a previous context cannot be reused;
* when ``-j`` is greater than one Pylint's native parallel machinery is used
  inside each context. Contexts are processed one after the other, so at most
  ``-j`` files are checked concurrently for the whole command. The per-context
  import graph is merged across workers, which keeps cyclic-import detection
  working when the edges of a cycle are analysed in different workers; graphs
  of different contexts are never merged.

The output is a single ``json2`` document in which every message carries a
``context`` field and ``statistics.byContext`` holds the per-context category
counts.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from pylint.checkers.utils import clear_lru_caches
from pylint.config.config_initialization import _order_all_first
from pylint.config.exceptions import ArgumentPreprocessingError
from pylint.constants import MSG_TYPES_STATUS
from pylint.lint.parallel import check_parallel
from pylint.lint.pylinter import MANAGER, PyLinter
from pylint.lint.utils import augmented_sys_path
from pylint.reporters.collecting_reporter import CollectingReporter
from pylint.reporters.json_reporter import JSON2Reporter
from pylint.utils import LinterStats

try:
    from concurrent.futures import ProcessPoolExecutor
except ImportError:  # pragma: no cover
    ProcessPoolExecutor = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from pylint.message import Message

CONTEXT_MATRIX_OPTION = "--context-matrix"

#: Flag spellings accepted by the restricted matrix-mode command line.
_JOBS_FLAGS = frozenset({"-j", "--jobs"})
_FORMAT_FLAGS = frozenset({"-f", "--output-format"})
_XABLE_SEPARATE_FLAGS = frozenset({"--enable", "--disable", "-e", "-d"})
_LONG_XABLE_OPTIONS = frozenset({"--enable", "--disable"})
_ENABLE_FLAGS = frozenset({"--enable", "-e"})

#: Order used for the ``messageTypeCount`` structure (matches json2).
MESSAGE_TYPE_CATEGORIES: tuple[str, ...] = (
    "fatal",
    "error",
    "warning",
    "refactor",
    "convention",
    "info",
)

#: The default evaluation expression used by the json2 reporter. Matrix mode
#: only exposes the options of the example command plus ``--enable`` and
#: ``--disable``, so the evaluation configuration always stays the default.
_DEFAULT_EVALUATION = (
    "max(0, 0 if fatal else 10.0 - ((float(5 * error + warning + refactor "
    "+ convention) / statement) * 10))"
)


class ContextMatrixError(Exception):
    """A context-matrix invocation or matrix file is invalid.

    Any such error makes the command exit with status ``32`` and write nothing
    to stdout.
    """


@dataclass(frozen=True)
class MatrixOptions:
    """Parsed command line for a context-matrix run."""

    matrix_file: str
    jobs: int = 1
    xable_args: tuple[str, ...] = ()
    """Normalized ``--enable=...``/``--disable=...`` tokens, in CLI order."""


@dataclass(frozen=True)
class ContextGroup:
    """One entry (configuration name) of the matrix file."""

    name: str
    roots: tuple[str, ...]
    """Real, absolute root directories, in the order declared in the JSON."""
    files: tuple[str, ...]
    """Absolute paths of the files to check, de-duplicated by real path."""
    real_files: tuple[str, ...]
    """Real paths corresponding to :attr:`files`."""


@dataclass
class ContextRunResult:
    """The collected outcome of checking one context."""

    group: ContextGroup
    messages: list[Message]
    stats: LinterStats


def context_matrix_requested(args: Sequence[str]) -> bool:
    """Return whether ``args`` contains the ``--context-matrix`` flag."""
    return any(
        argument == CONTEXT_MATRIX_OPTION
        or argument.startswith(f"{CONTEXT_MATRIX_OPTION}=")
        for argument in args
    )


def _parse_positive_jobs(value: str) -> int:
    if not value or not value.isascii() or not value.isdigit():
        raise ContextMatrixError(
            f"Invalid value for -j/--jobs: {value!r}; expected a positive integer."
        )
    jobs = int(value)
    if jobs <= 0:
        raise ContextMatrixError(
            f"Invalid value for -j/--jobs: {value!r}; must be a positive integer."
        )
    return jobs


def _take_value(args: Sequence[str], index: int, option: str) -> tuple[str, int]:
    """Return the value of a separate ``option value`` pair."""
    next_index = index + 1
    if next_index >= len(args):
        raise ContextMatrixError(f"Option {option} expects a value.")
    return args[next_index], next_index + 1


def parse_context_matrix_args(  # pylint: disable=too-many-branches,too-many-statements
    args: Sequence[str],
) -> MatrixOptions:
    """Parse the restricted command line accepted by context-matrix mode.

    Only the options shown in the feature command (``--context-matrix``,
    ``-j/--jobs`` and ``-f/--output-format=json2``) and the original
    ``--enable``/``--disable`` options (including their short forms) are
    accepted. Everything else is an argument mismatch.
    """
    # The strict whitelist parser is intentionally a single explicit state
    # machine; splitting it would obscure the accepted-grammar checks.
    matrix_file: str | None = None
    jobs = 1
    xable_args: list[str] = []
    seen_matrix = False
    seen_jobs = False
    seen_format = False

    i = 0
    while i < len(args):
        token = args[i]

        if not token.startswith("-") or token == "-":
            raise ContextMatrixError(
                f"Context-matrix mode does not accept positional arguments: {token!r}."
            )

        # Long options of the form --option=value.
        if token.startswith("--") and "=" in token:
            option, value = token.split("=", 1)
            if option == CONTEXT_MATRIX_OPTION:
                if seen_matrix:
                    raise ContextMatrixError("Option --context-matrix can only be given once.")
                if not value:
                    raise ContextMatrixError("Option --context-matrix expects a file path.")
                matrix_file = value
                seen_matrix = True
                i += 1
                continue
            if option == "--jobs":
                if seen_jobs:
                    raise ContextMatrixError("Option -j/--jobs can only be given once.")
                jobs = _parse_positive_jobs(value)
                seen_jobs = True
                i += 1
                continue
            if option == "--output-format":
                if seen_format:
                    raise ContextMatrixError("Option -f/--output-format can only be given once.")
                if value != "json2":
                    raise ContextMatrixError(
                        f"Context-matrix mode only supports the json2 output format, "
                        f"got {value!r}."
                    )
                seen_format = True
                i += 1
                continue
            if option in _LONG_XABLE_OPTIONS:
                if not value:
                    raise ContextMatrixError(f"Option {option} expects a value.")
                xable_args.append(f"{option}={value}")
                i += 1
                continue
            raise ContextMatrixError(f"Unsupported option in context-matrix mode: {option}.")

        # Separate-value long options and short options.
        if token == CONTEXT_MATRIX_OPTION:
            if seen_matrix:
                raise ContextMatrixError("Option --context-matrix can only be given once.")
            value, i = _take_value(args, i, CONTEXT_MATRIX_OPTION)
            matrix_file = value
            seen_matrix = True
            continue

        if token in _JOBS_FLAGS:
            if seen_jobs:
                raise ContextMatrixError("Option -j/--jobs can only be given once.")
            value, i = _take_value(args, i, token)
            jobs = _parse_positive_jobs(value)
            seen_jobs = True
            continue

        if token in _FORMAT_FLAGS:
            if seen_format:
                raise ContextMatrixError("Option -f/--output-format can only be given once.")
            value, i = _take_value(args, i, token)
            if value != "json2":
                raise ContextMatrixError(
                    "Context-matrix mode only supports the json2 output format, "
                    f"got {value!r}."
                )
            seen_format = True
            continue

        if token in _XABLE_SEPARATE_FLAGS:
            value, i = _take_value(args, i, token)
            kind = "--enable" if token in _ENABLE_FLAGS else "--disable"
            # Normalize the spelling so every context feeds Pylint the same
            # option sequence (short and attached forms are equivalent).
            xable_args.append(f"{kind}={value}")
            continue

        # Attached short-option values, e.g. ``-j2`` or ``-fjson2``.
        if token.startswith("-j") and len(token) > 2:
            if seen_jobs:
                raise ContextMatrixError("Option -j/--jobs can only be given once.")
            value = token[2:]
            if value.startswith("="):
                value = value[1:]
            jobs = _parse_positive_jobs(value)
            seen_jobs = True
            i += 1
            continue

        if token.startswith("-f") and len(token) > 2:
            if seen_format:
                raise ContextMatrixError("Option -f/--output-format can only be given once.")
            value = token[2:]
            if value.startswith("="):
                value = value[1:]
            if value != "json2":
                raise ContextMatrixError(
                    "Context-matrix mode only supports the json2 output format, "
                    f"got {value!r}."
                )
            seen_format = True
            i += 1
            continue

        if token.startswith("-e") and len(token) > 2:
            xable_args.append(f"--enable={token[2:]}")
            i += 1
            continue

        if token.startswith("-d") and len(token) > 2:
            xable_args.append(f"--disable={token[2:]}")
            i += 1
            continue

        raise ContextMatrixError(f"Unsupported option in context-matrix mode: {token!r}.")

    if matrix_file is None:
        raise ContextMatrixError(
            "Missing required argument: --context-matrix FILE."
        )

    return MatrixOptions(
        matrix_file=matrix_file,
        jobs=jobs,
        xable_args=tuple(xable_args),
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object hook that rejects repeated keys at every nesting level."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContextMatrixError(f"Duplicate key {key!r} in context matrix JSON.")
        result[key] = value
    return result


def _is_within_real_path(child: str, parent: str) -> bool:
    """Return whether the real path ``child`` is inside the real dir ``parent``."""
    try:
        return os.path.commonpath((child, parent)) == parent
    except ValueError:
        # Different drives on Windows, or incomparable paths.
        return False


def _parse_context_group(name: str, raw_group: Any) -> ContextGroup:
    if not isinstance(raw_group, dict):
        raise ContextMatrixError(
            f"Context {name!r}: each group must be a JSON object with 'roots' and 'files'."
        )

    if set(raw_group) != {"roots", "files"}:
        raise ContextMatrixError(
            f"Context {name!r}: each group may only contain the 'roots' and 'files' keys."
        )

    raw_roots = raw_group["roots"]
    raw_files = raw_group["files"]
    if not isinstance(raw_roots, list) or not raw_roots:
        raise ContextMatrixError(f"Context {name!r}: 'roots' must be a non-empty array.")
    if not isinstance(raw_files, list) or not raw_files:
        raise ContextMatrixError(f"Context {name!r}: 'files' must be a non-empty array.")

    roots: list[str] = []
    for raw_root in raw_roots:
        if not isinstance(raw_root, str) or not os.path.isabs(raw_root):
            raise ContextMatrixError(
                f"Context {name!r}: roots must be absolute paths, got {raw_root!r}."
            )
        if not os.path.isdir(raw_root):
            raise ContextMatrixError(
                f"Context {name!r}: root {raw_root!r} is not an existing directory."
            )
        roots.append(os.path.realpath(raw_root))

    files: list[str] = []
    real_files: list[str] = []
    seen_real_files: set[str] = set()
    for raw_file in raw_files:
        if not isinstance(raw_file, str) or not os.path.isabs(raw_file):
            raise ContextMatrixError(
                f"Context {name!r}: files must be absolute paths, got {raw_file!r}."
            )
        if not raw_file.endswith(".py"):
            raise ContextMatrixError(
                f"Context {name!r}: file {raw_file!r} must be a '.py' file."
            )
        if not os.path.isfile(raw_file):
            raise ContextMatrixError(
                f"Context {name!r}: file {raw_file!r} is not an existing regular file."
            )
        real_file = os.path.realpath(raw_file)
        if not any(_is_within_real_path(real_file, root) for root in roots):
            raise ContextMatrixError(
                f"Context {name!r}: the real path of {raw_file!r} is not inside any "
                f"of the group's roots."
            )
        # The same real file is checked at most once per group.
        if real_file in seen_real_files:
            continue
        seen_real_files.add(real_file)
        files.append(raw_file)
        real_files.append(real_file)

    return ContextGroup(
        name=name,
        roots=tuple(roots),
        files=tuple(files),
        real_files=tuple(real_files),
    )


def load_context_matrix(matrix_file: str) -> list[ContextGroup]:
    """Read, parse and validate the UTF-8 JSON matrix file."""
    try:
        text = Path(matrix_file).read_text(encoding="utf-8")
    except OSError as exc:
        raise ContextMatrixError(
            f"Cannot read context matrix file {matrix_file!r}: {exc}"
        ) from exc
    except UnicodeError as exc:
        raise ContextMatrixError(
            f"Context matrix file {matrix_file!r} is not valid UTF-8: {exc}"
        ) from exc

    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ContextMatrixError(
            f"Context matrix file {matrix_file!r} is not valid JSON: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc

    if not isinstance(data, dict) or not data:
        raise ContextMatrixError(
            "Context matrix must be a JSON object with at least one context name key."
        )

    groups: list[ContextGroup] = []
    for name, raw_group in data.items():
        if not isinstance(name, str) or name == "":
            raise ContextMatrixError("Context names must be non-empty strings.")
        groups.append(_parse_context_group(name, raw_group))
    return groups


def _new_context_linter(xable_args: Sequence[str]) -> PyLinter:
    """Create and configure a fresh linter for one context."""
    linter = PyLinter()
    # Register all standard checkers and reporters (no configuration file is
    # ever read in context-matrix mode).
    linter.load_default_plugins()
    linter.set_reporter(CollectingReporter())

    # Apply the shared --enable/--disable options through Pylint's own parser
    # so message ids, categories and repeats behave exactly as on the normal CLI.
    linter.set_current_module("Command line")
    if xable_args:
        linter._parse_command_line_configuration(list(xable_args))
    linter._emit_stashed_messages()
    linter.load_plugin_configuration()
    linter.enable_fail_on_messages()
    linter._parse_error_mode()

    # Matrix mode never writes the persistent result cache.
    linter.config.persistent = False
    return linter


def _check_context(
    group: ContextGroup, options: MatrixOptions, xable_args: Sequence[str]
) -> ContextRunResult:
    """Lint one context with its isolated root ordering."""
    # Drop global caches left by the previous context (or by process startup)
    # so same-named modules from another context cannot be reused.
    clear_lru_caches()
    MANAGER.clear_cache()

    linter = _new_context_linter(xable_args)
    linter.config.jobs = options.jobs
    # Source roots drive module naming (the qualified module name is computed
    # relative to the first matching root, in declaration order).
    linter.config.source_roots = list(group.roots)

    # The context roots are prepended to sys.path in declaration order for the
    # whole check. The ambient interpreter path (standard library, installed
    # third-party packages) remains available afterwards.
    with augmented_sys_path(list(group.roots)):
        linter.initialize()
        file_items = linter._iterate_file_descrs(list(group.files))

        if options.jobs > 1 and ProcessPoolExecutor is not None:
            # Native Pylint parallelism: the per-context import graph is merged
            # across workers (map/reduce), so cycles split over workers are
            # still detected. A fresh pool is created and torn down per context,
            # which also gives every context clean worker processes.
            check_parallel(
                linter,
                options.jobs,
                file_items,
                extra_packages_paths=list(group.roots),
            )
        else:
            # Serial checking in the driver process, mirroring
            # PyLinter.check()'s single-process path.
            with linter._astroid_module_checker() as check_astroid_module:
                ast_per_fileitem = linter._get_asts(file_items, None)
                linter._lint_files(ast_per_fileitem, check_astroid_module)

    assert isinstance(linter.reporter, CollectingReporter)
    return ContextRunResult(
        group=group,
        messages=list(linter.reporter.messages),
        stats=linter.stats,
    )


def _empty_message_type_count() -> dict[str, int]:
    return {category: 0 for category in MESSAGE_TYPE_CATEGORIES}


def _count_message_types(messages: Sequence[Message]) -> dict[str, int]:
    counts = _empty_message_type_count()
    for message in messages:
        counts[message.category] += 1
    return counts


def _exit_status_for_messages(messages: Sequence[Message]) -> int:
    """Compute Pylint's diagnostic category status bits for the messages."""
    status = 0
    for message in messages:
        status |= MSG_TYPES_STATUS.get(message.msg_id[0], 0)
    return status


def _compute_score(counts: dict[str, int], statement_count: int) -> int | str:
    """Evaluate the default json2 score expression."""
    evaluation_globals: dict[str, Any] = {}
    evaluation_locals = {
        **counts,
        "statement": statement_count or 1,
    }
    try:
        note = eval(  # pylint: disable=eval-used
            _DEFAULT_EVALUATION, evaluation_globals, evaluation_locals
        )
    except Exception as exc:  # pylint: disable=broad-except
        return f"An exception occurred while rating: {exc}"
    return round(note, 2)


def build_matrix_report(results: Sequence[ContextRunResult]) -> dict[str, Any]:
    """Build the aggregated json2 document with ``context`` annotations."""
    serialized_messages: list[dict[str, Any]] = []
    by_context: dict[str, dict[str, int]] = {}
    total_counts = _empty_message_type_count()
    total_statements = 0
    modules_linted = 0

    for result in results:
        group = result.group
        context_counts = _count_message_types(result.messages)
        by_context[group.name] = context_counts
        for category in MESSAGE_TYPE_CATEGORIES:
            total_counts[category] += context_counts[category]
        for message in result.messages:
            serialized = JSON2Reporter.serialize(message)
            # Emit the context name alongside the standard json2 fields.
            serialized = {"context": group.name, **serialized}
            serialized_messages.append(serialized)
        total_statements += result.stats.statement
        modules_linted += len(result.stats.by_module)

    statistics: dict[str, Any] = {
        "messageTypeCount": total_counts,
        "modulesLinted": modules_linted,
        "score": _compute_score(total_counts, total_statements),
        "byContext": by_context,
    }
    return {"messages": serialized_messages, "statistics": statistics}


def run_context_matrix(
    argv: Sequence[str],
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run the context-matrix mode and write the json2 report to ``out``.

    Returns the Pylint category status bitmask that the process should exit
    with. Validation/input failures return ``32`` and never write to ``out``.
    """
    output_stream = out if out is not None else sys.stdout
    error_stream = err if err is not None else sys.stderr

    try:
        options = parse_context_matrix_args(argv)
        groups = load_context_matrix(options.matrix_file)
        # Match the normal CLI ordering: --enable=all/--disable=all must take
        # effect before the other message controls. Contradictory all-flags are
        # an argument mismatch.
        try:
            xable_args = _order_all_first(list(options.xable_args), joined=True)
        except ArgumentPreprocessingError as exc:
            raise ContextMatrixError(str(exc)) from exc
    except ContextMatrixError as exc:
        print(f"pylint: {exc}", file=error_stream)
        return 32

    results = [_check_context(group, options, xable_args) for group in groups]

    report = build_matrix_report(results)
    # Default (ASCII) escaping keeps stdout encodings irrelevant; parsed JSON
    # still yields the original configuration names and messages.
    output_stream.write(json.dumps(report, indent=4) + "\n")

    all_messages: list[Message] = [
        message for result in results for message in result.messages
    ]
    return _exit_status_for_messages(all_messages)
