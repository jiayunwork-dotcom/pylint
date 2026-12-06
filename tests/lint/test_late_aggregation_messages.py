# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Regression tests for messages emitted at aggregation time.

A checker sometimes cannot decide what to report until every file has been
checked. It then aggregates its data while the files are visited and emits its
messages from ``close()`` (serial mode) or ``reduce_map_data()`` (parallel
mode), attaching them to a previously analyzed file through
``PyLinter.add_message(..., path=...)``.
"""

# pylint: disable=redefined-outer-name

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from pylint import checkers, testutils
from pylint.checkers import BaseChecker, BaseRawFileChecker
from pylint.constants import WarningScope
from pylint.lint import PyLinter
from pylint.lint.parallel import check_parallel
from pylint.typing import FileItem

if TYPE_CHECKING:
    from pylint.message import Message


HERE = Path(__file__).parent.parent
REGRTEST_DATA = HERE / "regrtest_data"
PLUGIN_DIR = REGRTEST_DATA / "late_message_plugin"
PROJECT_DIR = REGRTEST_DATA / "late_message_project"

FIRST_MODULE = PROJECT_DIR / "first_module.py"
SECOND_MODULE = PROJECT_DIR / "second_module.py"
SUPPRESSED_MODULE = PROJECT_DIR / "suppressed_module.py"


class _CollectingLinter(PyLinter):
    def __init__(self) -> None:
        # GenericTestReporter is pickle-able (StringIO output): this linter
        # must survive the dill round trip performed by check_parallel().
        super().__init__(reporter=testutils.GenericTestReporter())

    @property
    def collected_messages(self) -> list[Message]:
        """Messages gathered by the collecting reporter.

        Named to avoid shadowing ``BaseChecker.messages``, which the linter
        itself inherits and which is used while registering message definitions.
        """
        return self.reporter.messages


class _LateChecker(BaseRawFileChecker):
    """Checker reporting one line message per target during aggregation.

    By default the target is the first analyzed file. Subclasses can override
    ``_select_target`` to point the late message at any file seen during the
    run.
    """

    name = "test-late"
    msgs = {
        "W9911": (
            "late cross-file message %s",
            "late-cross-file-message",
            "Emitted after all files have been checked.",
        ),
    }
    # Absolute path the late message is attached to. ``None`` means the first
    # analyzed file. It is a plain (pickle-able) attribute so that the checker
    # survives the dill round trip performed in parallel mode.
    target_path: str | None = None

    def __init__(self, linter: PyLinter) -> None:
        super().__init__(linter)
        self.seen_files: list[str] = []

    def open(self) -> None:
        self.seen_files = []

    def process_module(self, node: Any) -> None:
        self.seen_files.append(node.file)

    def _select_target(self) -> str | None:
        if self.target_path is not None:
            return self.target_path if self.target_path in self.seen_files else None
        return self.seen_files[0] if self.seen_files else None

    def _emit(self, target: str, *message_args: Any) -> None:
        args = message_args or (target,)
        self.linter.add_message(
            "late-cross-file-message", line=1, args=args, path=target
        )

    def close(self) -> None:
        target = self._select_target()
        if target is None:
            return
        try:
            self._emit(target)
        except ValueError:
            # Parallel worker: close() is not an aggregation callback.
            pass

    def get_map_data(self) -> list[str]:
        return self.seen_files

    def reduce_map_data(self, linter: PyLinter, data: Iterable[Iterable[str]]) -> None:
        flattened = [path for chunk in data for path in chunk]
        if not flattened:
            return
        self.seen_files = flattened
        target = self._select_target()
        if target is not None:
            linter.add_message(
                "late-cross-file-message", line=1, args=(target,), path=target
            )


def _new_linter(target: Path | None = None) -> _CollectingLinter:
    linter = _CollectingLinter()
    checkers.initialize(linter)

    checker = _LateChecker(linter)
    if target is not None:
        # Module-level class with a plain attribute: pickle-able for -j > 1.
        checker.target_path = str(target.resolve())
    linter.register_checker(checker)
    linter.disable("all")
    # ``disable=all`` also turns off pylint's own informational messages;
    # tests opt back into the ones they need explicitly.
    linter.enable("late-cross-file-message")
    return linter


def _file_items(*paths: Path) -> list[FileItem]:
    items = []
    for path in paths:
        items.append(FileItem(path.stem, str(path), str(path.parent)))
    return items


@pytest.fixture
def plugin_sys_path() -> Iterator[None]:
    sys.path.append(str(PLUGIN_DIR))
    try:
        yield
    finally:
        sys.path.remove(str(PLUGIN_DIR))


def test_late_message_attached_to_target_file_serial() -> None:
    """A message emitted from close() is attached to the target file, not the
    last analyzed file.
    """
    linter = _new_linter(target=FIRST_MODULE)
    linter.check([str(SECOND_MODULE), str(FIRST_MODULE)])

    late_messages = [
        m for m in linter.collected_messages if m.symbol == "late-cross-file-message"
    ]
    assert len(late_messages) == 1
    message = late_messages[0]
    assert message.abspath == str(FIRST_MODULE.resolve())
    assert message.path.endswith("first_module.py")
    assert message.module == "first_module"
    assert message.line == 1
    assert linter.stats.warning == 1
    assert linter.stats.by_msg == {"late-cross-file-message": 1}
    assert linter.msg_status != 0


def test_late_message_counted_for_target_module() -> None:
    """The late message increments the target module's per-module statistics."""
    linter = _new_linter(target=FIRST_MODULE)
    linter.check([str(FIRST_MODULE), str(SECOND_MODULE)])

    assert linter.stats.by_module["first_module"]["warning"] == 1
    assert linter.stats.by_module["second_module"]["warning"] == 0


def test_late_message_judged_with_source_directive_serial() -> None:
    """A directive in the target file suppresses the late message and the
    message does not count towards its category.
    """
    linter = _new_linter(target=SUPPRESSED_MODULE)
    linter.enable("suppressed-message")
    linter.check([str(SECOND_MODULE), str(SUPPRESSED_MODULE)])

    assert not [
        m for m in linter.collected_messages if m.symbol == "late-cross-file-message"
    ]
    assert linter.stats.warning == 0
    assert "late-cross-file-message" not in linter.stats.by_msg
    suppressed = [
        m for m in linter.collected_messages if m.symbol == "suppressed-message"
    ]
    assert len(suppressed) == 1
    assert suppressed[0].abspath == str(SUPPRESSED_MODULE.resolve())
    assert suppressed[0].line == 1


def test_useless_suppression_waits_for_late_messages() -> None:
    """A directive that only intercepts a late message is not useless."""
    linter = _new_linter(target=SUPPRESSED_MODULE)
    linter.enable("useless-suppression")
    linter.check([str(SECOND_MODULE), str(SUPPRESSED_MODULE)])

    assert not [
        m for m in linter.collected_messages if m.symbol == "useless-suppression"
    ], [str(m) for m in linter.collected_messages]


def test_useless_suppression_reported_when_nothing_suppressed() -> None:
    """A directive that intercepts neither a regular nor a late message is
    reported as useless, on the directive line.
    """
    linter = _new_linter(target=FIRST_MODULE)
    linter.enable("useless-suppression")
    # The late message targets first_module.py, the directive lives in
    # suppressed_module.py and never matches anything.
    linter.check([str(SUPPRESSED_MODULE), str(FIRST_MODULE)])

    useless = [
        m for m in linter.collected_messages if m.symbol == "useless-suppression"
    ]
    assert len(useless) == 1
    assert useless[0].abspath == str(SUPPRESSED_MODULE.resolve())
    assert useless[0].line == 1


def test_suppressed_message_deduplicated() -> None:
    """One suppressed-message record per (directive, message type, line), even
    when several late messages of that type are suppressed.
    """

    class _DuplicateLateChecker(_LateChecker):
        def close(self) -> None:
            if not self.seen_files:
                return
            target = self.seen_files[0]
            try:
                for suffix in ("a", "b"):
                    self.linter.add_message(
                        "late-cross-file-message",
                        line=1,
                        args=(suffix,),
                        path=target,
                    )
            except ValueError:
                pass

        def reduce_map_data(
            self, linter: PyLinter, data: Iterable[Iterable[str]]
        ) -> None:
            flattened = [path for chunk in data for path in chunk]
            if flattened:
                for suffix in ("a", "b"):
                    linter.add_message(
                        "late-cross-file-message",
                        line=1,
                        args=(suffix,),
                        path=flattened[0],
                    )

    linter = _CollectingLinter()
    checkers.initialize(linter)
    linter.register_checker(_DuplicateLateChecker(linter))
    linter.disable("all")
    linter.enable("late-cross-file-message")
    linter.enable("suppressed-message")
    linter.check([str(SUPPRESSED_MODULE)])

    suppressed = [
        m for m in linter.collected_messages if m.symbol == "suppressed-message"
    ]
    assert len(suppressed) == 1
    assert suppressed[0].line == 1


@pytest.mark.parametrize("jobs", [1, 2])
def test_serial_and_parallel_results_equivalent(jobs: int) -> None:
    """Attribution, counts and status are identical between -j 1 and -j 2."""
    serial = _new_linter(target=FIRST_MODULE)
    serial.check([str(FIRST_MODULE), str(SECOND_MODULE)])

    parallel = _new_linter(target=FIRST_MODULE)
    check_parallel(parallel, jobs, iter(_file_items(FIRST_MODULE, SECOND_MODULE)))

    def signature(linter: PyLinter) -> list[tuple[str, str, int]]:
        return sorted(
            (m.msg_id, os.path.basename(m.abspath), m.line)
            for m in linter.reporter.messages
        )

    assert signature(serial) == signature(parallel)
    assert serial.stats.by_msg == parallel.stats.by_msg
    assert serial.msg_status == parallel.msg_status
    assert serial.stats.warning == parallel.stats.warning


@pytest.mark.parametrize("jobs", [1, 2])
def test_suppression_results_equivalent(jobs: int) -> None:
    """Suppression judgments are identical between -j 1 and -j 2."""
    serial = _new_linter(target=SUPPRESSED_MODULE)
    serial.enable("suppressed-message")
    serial.enable("useless-suppression")
    serial.check([str(FIRST_MODULE), str(SECOND_MODULE), str(SUPPRESSED_MODULE)])

    parallel = _new_linter(target=SUPPRESSED_MODULE)
    parallel.enable("suppressed-message")
    parallel.enable("useless-suppression")
    check_parallel(
        parallel,
        jobs,
        iter(_file_items(FIRST_MODULE, SECOND_MODULE, SUPPRESSED_MODULE)),
    )

    def signature(linter: PyLinter) -> list[tuple[str, str, int]]:
        return sorted(
            (m.msg_id, os.path.basename(m.abspath), m.line)
            for m in linter.reporter.messages
        )

    assert signature(serial) == signature(parallel)


def test_input_order_only_changes_order_not_counts() -> None:
    """Swapping input files keeps the same message count and exit status, while
    the message stays attached to its declared target.
    """
    forward = _new_linter(target=FIRST_MODULE)
    forward.check([str(FIRST_MODULE), str(SECOND_MODULE)])
    backward = _new_linter(target=FIRST_MODULE)
    backward.check([str(SECOND_MODULE), str(FIRST_MODULE)])

    assert forward.stats.by_msg == backward.stats.by_msg
    assert forward.msg_status == backward.msg_status
    assert len(forward.collected_messages) == len(backward.collected_messages) == 1
    # The message always follows the checker's declared target.
    assert forward.collected_messages[0].abspath == str(FIRST_MODULE.resolve())
    assert backward.collected_messages[0].abspath == str(FIRST_MODULE.resolve())


def test_late_message_does_not_reread_file(tmp_path: Path) -> None:
    """A file rewritten during aggregation is judged from the checked content."""
    source = tmp_path / "rewritten.py"
    source.write_text(
        "# pylint: disable=late-cross-file-message\n"
        '"""The directive below suppresses the line 1 late message."""\n'
        "VALUE = 1\n",
        encoding="utf-8",
    )

    class _RewritingChecker(_LateChecker):
        def close(self) -> None:
            if not self.seen_files:
                return
            target = self.seen_files[0]
            Path(target).write_text('"""rewritten"""\n', encoding="utf-8")
            try:
                self.linter.add_message(
                    "late-cross-file-message", line=1, args=("x",), path=target
                )
            except ValueError:
                pass

        def reduce_map_data(
            self, linter: PyLinter, data: Iterable[Iterable[str]]
        ) -> None:
            flattened = [path for chunk in data for path in chunk]
            if flattened:
                Path(flattened[0]).write_text('"""rewritten"""\n', encoding="utf-8")
                linter.add_message(
                    "late-cross-file-message",
                    line=1,
                    args=("x",),
                    path=flattened[0],
                )

    linter = _CollectingLinter()
    checkers.initialize(linter)
    linter.register_checker(_RewritingChecker(linter))
    linter.disable("all")
    linter.enable("late-cross-file-message")
    linter.enable("suppressed-message")
    linter.check([str(source)])

    # The suppression recorded during the check still applies.
    assert not [
        m for m in linter.collected_messages if m.symbol == "late-cross-file-message"
    ]
    assert [m for m in linter.collected_messages if m.symbol == "suppressed-message"]


def test_late_message_does_not_rerun_source_callbacks() -> None:
    """Emitting a late message reuses captured state: no source access callback
    runs again and the file is not re-checked.
    """

    class _CountingChecker(_LateChecker):
        process_module_calls = 0

        def process_module(self, node: Any) -> None:
            type(self).process_module_calls += 1
            super().process_module(node)

    linter = _CollectingLinter()
    checkers.initialize(linter)
    linter.register_checker(_CountingChecker(linter))
    linter.disable("all")
    linter.enable("late-cross-file-message")
    linter.check([str(FIRST_MODULE), str(SECOND_MODULE)])

    # One source access callback per file, none replayed during late emission.
    assert _CountingChecker.process_module_calls == 2
    assert len(linter.collected_messages) == 1


def test_reused_linter_only_accepts_current_run_files() -> None:
    """Late messages on a reused linter can only target the latest run's files."""
    linter = _new_linter()
    linter.check([str(FIRST_MODULE)])
    previous_target = str(FIRST_MODULE.resolve())

    linter.check([str(SECOND_MODULE)])
    with pytest.raises(ValueError):
        with linter._aggregation_context():
            linter.add_message(
                "late-cross-file-message", line=1, args=("x",), path=previous_target
            )

    # The new run's file is still a valid target.
    with linter._aggregation_context():
        linter.add_message(
            "late-cross-file-message",
            line=1,
            args=("x",),
            path=str(SECOND_MODULE.resolve()),
        )


def test_path_forbidden_outside_aggregation() -> None:
    """Passing path outside close()/reduce_map_data() raises ValueError."""
    linter = _new_linter()
    linter.check([str(FIRST_MODULE)])
    with pytest.raises(ValueError):
        linter.add_message(
            "late-cross-file-message",
            line=1,
            args=("x",),
            path=str(FIRST_MODULE.resolve()),
        )


def test_path_must_be_a_checked_file() -> None:
    linter = _new_linter()
    linter.check([str(FIRST_MODULE)])
    with pytest.raises(ValueError):
        with linter._aggregation_context():
            linter.add_message(
                "late-cross-file-message",
                line=1,
                args=("x",),
                path="/this/file/was/never/checked.py",
            )


@pytest.mark.parametrize("bad_line", [0, -1, None, 1.5])
def test_late_message_requires_positive_integer_line(bad_line: Any) -> None:
    linter = _new_linter()
    linter.check([str(FIRST_MODULE)])
    with pytest.raises(ValueError):
        with linter._aggregation_context():
            linter.add_message(
                "late-cross-file-message",
                line=bad_line,
                args=("x",),
                path=str(FIRST_MODULE.resolve()),
            )


def test_late_message_requires_line_scoped_message() -> None:
    """A node scoped message cannot be sent as a late message."""

    class _NodeScopedChecker(BaseChecker):
        name = "node-scoped-late"
        msgs = {
            "W9912": (
                "node scoped %s",
                "node-scoped-late-message",
                "Node scoped message.",
                {"scope": WarningScope.NODE},
            ),
        }

    linter = _new_linter()
    linter.register_checker(_NodeScopedChecker(linter))
    linter.check([str(FIRST_MODULE)])
    with pytest.raises(ValueError):
        with linter._aggregation_context():
            linter.add_message(
                "node-scoped-late-message",
                line=1,
                args=("x",),
                path=str(FIRST_MODULE.resolve()),
            )


def test_plain_add_message_without_path_unchanged() -> None:
    """Omitting path keeps the historical behavior during normal analysis."""
    linter = _new_linter()
    linter.check([str(FIRST_MODULE)])
    before = len(linter.collected_messages)
    linter.add_message("late-cross-file-message", line=1, args=("plain",))
    assert len(linter.collected_messages) == before + 1


def test_example_plugin_loads_and_reports(plugin_sys_path: None) -> None:
    """The shipped example plugin works end to end."""
    linter = _CollectingLinter()
    checkers.initialize(linter)
    linter.load_plugin_modules(["late_message_plugin"])
    linter.disable("all")
    linter.enable("late-cross-file-message")
    linter.check([str(FIRST_MODULE), str(SECOND_MODULE)])

    messages = [
        m for m in linter.collected_messages if m.symbol == "late-cross-file-message"
    ]
    assert len(messages) == 1
    # The plugin attaches its message to the first analyzed file.
    assert messages[0].abspath == str(FIRST_MODULE.resolve())
    assert messages[0].line == 1
