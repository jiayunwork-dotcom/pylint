# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Example plugin that emits messages only once all files have been checked.

Some checks cannot decide what to report until every file of the project has
been analyzed (duplicate detection, cross-file consistency, ...). Those checks
aggregate their data while the files are visited and emit their messages from
an aggregation callback:

* ``close()`` in serial mode (``-j 1``),
* ``reduce_map_data()`` in parallel mode (``-j 2`` ...).

From those callbacks a checker may attach a message to a file analyzed earlier
in the run by passing an explicit ``path`` to ``add_message``. Pylint then
judges the message with the configuration and the source inline directives that
were in effect when that file was checked, without reading the file again.

Usage (``W9911`` is defined below)::

    class CrossFileChecker(BaseChecker):
        msgs = {"W9911": ("Cross-file issue %s", "cross-file-issue", "...")}

        def close(self) -> None:
            if self.target_path:
                self.linter.add_message(
                    "cross-file-issue",
                    line=1,
                    args=(self.target_path,),
                    path=self.target_path,  # absolute path of a checked file
                )

        def get_map_data(self) -> list[str]:
            return self.seen_paths

        def reduce_map_data(self, linter, data):
            for path in (p for chunk in data for p in chunk):
                linter.add_message(
                    "cross-file-issue", line=1, args=(path,), path=path
                )
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from pylint.checkers import BaseRawFileChecker

if TYPE_CHECKING:
    from pylint.lint import PyLinter


class LateMessageChecker(BaseRawFileChecker):
    """Emits a single line message at aggregation time, on the first seen file."""

    name = "late-message-example"
    msgs = {
        "W9911": (
            "late cross-file message for %s",
            "late-cross-file-message",
            "Emitted from close()/reduce_map_data() and attached to a "
            "previously analyzed file through add_message(path=...).",
        ),
    }

    def __init__(self, linter: PyLinter) -> None:
        super().__init__(linter)
        # Instance-local state keeps the checker correct when dynamic plugins
        # are re-registered inside parallel worker processes.
        self.seen_files: list[str] = []

    def open(self) -> None:
        self.seen_files = []

    def process_module(self, node: Any) -> None:
        self.seen_files.append(node.file)

    def close(self) -> None:
        """Serial-mode aggregation callback."""
        if not self.seen_files:
            return
        target = self.seen_files[0]
        try:
            self.linter.add_message(
                "late-cross-file-message",
                line=1,
                args=(target,),
                path=target,
            )
        except ValueError:
            # Inside a parallel worker process close() is a per-file hook, not
            # an aggregation callback: the parent emits from reduce_map_data().
            pass

    def get_map_data(self) -> list[str]:
        return self.seen_files

    def reduce_map_data(self, linter: PyLinter, data: Iterable[Iterable[str]]) -> None:
        """Parallel-mode aggregation callback, running in the parent process."""
        flattened = [path for chunk in data for path in chunk]
        if flattened:
            target = flattened[0]
            linter.add_message(
                "late-cross-file-message",
                line=1,
                args=(target,),
                path=target,
            )


def register(linter: PyLinter) -> None:
    linter.register_checker(LateMessageChecker(linter))
