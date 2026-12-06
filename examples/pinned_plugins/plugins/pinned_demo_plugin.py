# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Example reviewed plugin for ``pylint --pinned-plugins``.

This single-file plugin only imports the Python standard library and Pylint,
as required by the pinned-plugins manifest contract.

It registers one checker with two custom options.  The options deliberately
use Pylint's normal option dictionary so that their declared type and default
are honoured by the pinned mode (the command-line value is converted with the
plugin's own type transformer and is visible to ``load_configuration``).

The checker emits ``C9001`` on every module so that a demo run shows the
plugin diagnostic alongside Pylint's built-in messages in the json2 output.
"""

from __future__ import annotations

from pylint.checkers import BaseChecker


class PinnedDemoChecker(BaseChecker):
    """Emit one convention message per module using the pinned options."""

    name = "pinned-demo"
    msgs = {
        "C9001": (
            "Pinned demo diagnostic: %s",
            "pinned-demo-message",
            "Emitted by the reviewed pinned example plugin.",
        ),
    }
    options = (
        (
            "pinned-demo-greeting",
            {
                "default": "reviewed",
                "type": "string",
                "metavar": "<greeting>",
                "help": (
                    "Greeting embedded in the pinned demo diagnostic. "
                    "The command-line value is visible to "
                    "load_configuration and to the checker."
                ),
            },
        ),
        (
            "pinned-demo-loud",
            {
                "default": True,
                "type": "yn",
                "metavar": "<y_or_n>",
                "help": (
                    "When yes (the default), the greeting is uppercased in "
                    "the diagnostic. Demonstrates a boolean (yn) option."
                ),
            },
        ),
    )

    def __init__(self, linter) -> None:
        super().__init__(linter)
        self.greeting: str = "reviewed"
        self.loud: bool = True
        # Set by load_configuration to prove the callback saw the effective
        # command-line values. The checker reads the same namespace in open().
        self.callback_seen: tuple[str, bool] | None = None

    def open(self) -> None:
        self.greeting = self.linter.config.pinned_demo_greeting
        self.loud = bool(self.linter.config.pinned_demo_loud)

    def visit_module(self, node) -> None:
        greeting = self.greeting.upper() if self.loud else self.greeting
        self.add_message("pinned-demo-message", node=node, args=(greeting,))


def register(linter) -> None:
    """Register the example checker with the Pylint linter."""
    linter.register_checker(PinnedDemoChecker(linter))


def load_configuration(linter) -> None:
    """Optional configuration hook.

    Pylint calls this after the command line (and any configuration source,
    though pinned mode reads none) has been parsed, so
    ``linter.config.pinned_demo_*`` already holds the effective values.
    """
    # The hook is a normal extension point; here we only record what it saw
    # on the checker instance(s) for introspection. The diagnostic itself is
    # produced from the same values in the checker's open()/visit_module().
    for checker in linter.get_checkers():
        if isinstance(checker, PinnedDemoChecker):
            checker.callback_seen = (
                linter.config.pinned_demo_greeting,
                bool(linter.config.pinned_demo_loud),
            )
