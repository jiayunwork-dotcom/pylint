# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Tests for the ``pylint --pinned-plugins FILE`` mode.

The CLI tests drive ``python -m pylint`` in a subprocess with
``PYTHONPATH`` pointing at this checkout, mirroring
``tests/test_context_matrix.py``.  The in-process tests exercise the manifest
loader, argument extraction and the ``run_pinned_plugins`` entry point.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pylint.lint.pinned_plugins import (
    PinnedPluginsError,
    extract_pinned_plugins_argument,
    load_pinned_manifest,
    load_pinned_plugins,
    parse_pinned_plugins_args,
    pinned_plugins_requested,
    run_pinned_plugins,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_MANIFEST = (
    REPO_ROOT / "examples" / "pinned_plugins" / "pinned-manifest.json"
)
EXAMPLE_TARGET = (
    REPO_ROOT / "examples" / "pinned_plugins" / "targets" / "sample.py"
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def subprocess_env(extra_pythonpath: list[str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = [str(REPO_ROOT), *(extra_pythonpath or [])]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return env


def run_pinned_cli(
    manifest: Path,
    *extra_args: str,
    cwd: Path | None = None,
    extra_pythonpath: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pylint",
            "--pinned-plugins",
            str(manifest),
            *extra_args,
        ],
        cwd=str(cwd if cwd is not None else manifest.parent),
        env=subprocess_env(extra_pythonpath),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def load_report(process: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        return json.loads(process.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - helper guard
        raise AssertionError(
            f"Expected a JSON document on stdout (rc={process.returncode}).\n"
            f"stdout={process.stdout[:1000]!r}\nstderr={process.stderr[:2000]!r}"
        ) from exc


def write_plugin(directory: Path, name: str, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    return path


def write_manifest(
    directory: Path,
    entries: dict[str, Path | tuple[Path, str]],
    name: str = "pinned-manifest.json",
    *,
    raw: str | None = None,
) -> Path:
    """Write a manifest.

    ``entries`` maps a key to either a plugin path (hash computed) or a
    ``(path, sha256)`` override tuple.  ``raw`` writes verbatim JSON text.
    """
    directory.mkdir(parents=True, exist_ok=True)
    manifest = directory / name
    if raw is not None:
        manifest.write_text(raw, encoding="utf-8")
        return manifest
    data: dict[str, dict[str, str]] = {}
    for key, value in entries.items():
        if isinstance(value, tuple):
            plugin_path, digest = value
        else:
            plugin_path = value
            digest = sha256_file(plugin_path)
        data[key] = {"path": str(plugin_path.resolve()), "sha256": digest}
    manifest.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return manifest


PLUGIN_OPTS_SOURCE = '''
from pylint.checkers import BaseChecker


class OptsChecker(BaseChecker):
    name = "opts-pinned"
    msgs = {
        "C9100": ("Opts diagnostic %s", "opts-pinned-msg", "opts"),
    }
    options = (
        ("pinned-text", {
            "default": "default-text",
            "type": "string",
            "metavar": "<text>",
            "help": "string option",
        }),
        ("pinned-number", {
            "default": 1,
            "type": "int",
            "metavar": "<n>",
            "help": "int option",
        }),
        ("pinned-flag", {
            "default": True,
            "type": "yn",
            "metavar": "<y/n>",
            "help": "yn option",
        }),
    )

    def open(self):
        self.text = self.linter.config.pinned_text
        self.number = self.linter.config.pinned_number
        self.flag = bool(self.linter.config.pinned_flag)

    def visit_module(self, node):
        self.add_message(
            "opts-pinned-msg",
            node=node,
            args=(f"{self.text}:{self.number}:{self.flag}"),
        )


def register(linter):
    linter.register_checker(OptsChecker(linter))


def load_configuration(linter):
    linter._pinned_callback_values = (
        linter.config.pinned_text,
        linter.config.pinned_number,
        linter.config.pinned_flag,
    )
'''

SIMPLE_PLUGIN_SOURCE = '''
from pylint.checkers import BaseChecker


class SimpleChecker(BaseChecker):
    name = "simple-pinned"
    msgs = {"C9001": ("Simple pinned diagnostic", "simple-pinned-msg", "simple")}

    def visit_module(self, node):
        self.add_message("simple-pinned-msg", node=node)


def register(linter):
    linter.register_checker(SimpleChecker(linter))
'''


class TestPinnedCLIHappyPath:
    def test_plugin_message_in_json2_serial_and_parallel(
        self, tmp_path: Path
    ) -> None:
        plugin = write_plugin(tmp_path / "plugins", "simple_plugin", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"simple_key": plugin})
        target = tmp_path / "target.py"
        target.write_text('"""Target."""\nVALUE = 1\n', encoding="utf-8")

        reports: dict[str, dict[str, Any]] = {}
        for jobs in ("1", "2"):
            process = run_pinned_cli(
                manifest, "-j", jobs, "-f", "json2",
                "--disable=all", "--enable=simple-pinned-msg", str(target),
            )
            assert process.returncode == 16, (jobs, process.stderr)
            assert process.stderr == ""
            report = load_report(process)
            assert set(report) == {"messages", "statistics"}
            assert len(report["messages"]) == 1
            message = report["messages"][0]
            assert message["messageId"] == "C9001"
            assert message["symbol"] == "simple-pinned-msg"
            assert message["message"] == "Simple pinned diagnostic"
            assert message["type"] == "convention"
            assert report["statistics"]["messageTypeCount"]["convention"] == 1
            reports[jobs] = report

        # Serial and parallel produce the same document for one target.
        assert reports["1"] == reports["2"]

    def test_custom_options_keep_types_and_defaults(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "plugins", "opts_plugin", PLUGIN_OPTS_SOURCE)
        manifest = write_manifest(tmp_path, {"opts_key": plugin})
        target = tmp_path / "target.py"
        target.write_text('"""Target."""\n', encoding="utf-8")

        # Effective CLI values are converted with the plugin's declared types.
        process = run_pinned_cli(
            manifest, "-j", "1", "-f", "json2",
            "--disable=all", "--enable=opts-pinned-msg",
            "--pinned-text=hello", "--pinned-number=42", "--pinned-flag=n",
            str(target),
        )
        assert process.returncode == 16, process.stderr
        report = load_report(process)
        assert report["messages"][0]["message"] == "Opts diagnostic hello:42:False"

        # Omitting the options keeps the plugin-declared defaults.
        process = run_pinned_cli(
            manifest, "-j", "1", "-f", "json2",
            "--disable=all", "--enable=opts-pinned-msg", str(target),
        )
        assert process.returncode == 16, process.stderr
        report = load_report(process)
        assert report["messages"][0]["message"] == "Opts diagnostic default-text:1:True"

    def test_determinism_across_jobs_and_target_order(self, tmp_path: Path) -> None:
        alpha = write_plugin(
            tmp_path / "plugins",
            "alpha_plugin",
            '''
from pylint.checkers import BaseChecker

class AlphaChecker(BaseChecker):
    name = "alpha-pinned"
    msgs = {"C9101": ("Alpha %s", "alpha-pinned-note", "a")}
    options = (("alpha-prefix", {"default": "A", "type": "string",
                                "metavar": "<s>", "help": "p"}),)
    def open(self):
        self.prefix = self.linter.config.alpha_prefix
    def visit_module(self, node):
        self.add_message("alpha-pinned-note", node=node, args=(self.prefix,))

def register(linter):
    linter.register_checker(AlphaChecker(linter))
''',
        )
        beta = write_plugin(
            tmp_path / "plugins",
            "beta_plugin",
            '''
from pylint.checkers import BaseChecker

class BetaChecker(BaseChecker):
    name = "beta-pinned"
    msgs = {"W9102": ("Beta warn", "beta-pinned-warn", "b")}
    def visit_functiondef(self, node):
        if node.name == "bad":
            self.add_message("beta-pinned-warn", node=node)

def register(linter):
    linter.register_checker(BetaChecker(linter))
''',
        )
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "a.py").write_text(
            '"""A."""\nimport missing_alpha_mod\n\ndef bad():\n    return 1\n',
            encoding="utf-8",
        )
        (pkg / "b.py").write_text(
            '"""B."""\n\ndef bad():\n    return undefined_beta\n',
            encoding="utf-8",
        )
        (pkg / "c.py").write_text('"""C."""\nZ = 3\n', encoding="utf-8")
        manifest = write_manifest(
            tmp_path, {"alpha_key": alpha, "beta_key": beta}
        )

        def signature(report: dict[str, Any]) -> tuple[Any, ...]:
            messages = sorted(
                (m["messageId"], m["symbol"], m["line"], m["path"], m["message"])
                for m in report["messages"]
            )
            return (report["statistics"]["messageTypeCount"], messages)

        signatures: list[tuple[Any, ...]] = []
        codes: list[int] = []
        for jobs, order in (
            ("1", ["a.py", "b.py", "c.py"]),
            ("2", ["a.py", "b.py", "c.py"]),
            ("4", ["a.py", "b.py", "c.py"]),
            ("1", ["c.py", "b.py", "a.py"]),
            ("2", ["c.py", "b.py", "a.py"]),
        ):
            targets = [str(pkg / name) for name in order]
            process = run_pinned_cli(
                manifest, "-j", jobs, "-f", "json2",
                "--alpha-prefix=ZZ", *targets,
            )
            assert process.stderr == "", (jobs, order, process.stderr)
            codes.append(process.returncode)
            signatures.append(signature(load_report(process)))

        assert len(set(codes)) == 1
        # E0401/E0602 (2) | W0611 + 2 W9102 (4) | C0116 x2 + C9101 x3 (16)
        assert codes[0] == 22
        assert all(sig == signatures[0] for sig in signatures[1:])
        counts = signatures[0][0]
        assert counts == {
            "fatal": 0,
            "error": 2,
            "warning": 3,
            "refactor": 0,
            "convention": 5,
            "info": 0,
        }
        plugin_ids = sorted(
            m[0] for m in signatures[0][1] if m[1] in {
                "alpha-pinned-note", "beta-pinned-warn"
            }
        )
        assert plugin_ids == ["C9101", "C9101", "C9101", "W9102", "W9102"]

    def test_plugin_and_builtin_diagnostics_share_exit_bits(
        self, tmp_path: Path
    ) -> None:
        plugin = write_plugin(tmp_path / "plugins", "simple", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "app.py"
        target.write_text(
            '"""App."""\nimport definitely_missing_pinned_xyz\n', encoding="utf-8"
        )
        process = run_pinned_cli(
            manifest, "-j", "1", "-f", "json2",
            "--disable=all",
            "--enable=simple-pinned-msg,import-error",
            str(target),
        )
        # C (16) + E (2) = 18
        assert process.returncode == 18, process.stderr
        report = load_report(process)
        symbols = {m["symbol"] for m in report["messages"]}
        assert {"simple-pinned-msg", "import-error"} <= symbols
        assert report["statistics"]["messageTypeCount"]["convention"] == 1
        assert report["statistics"]["messageTypeCount"]["error"] == 1

    def test_auto_discovered_config_is_not_read(self, tmp_path: Path) -> None:
        (tmp_path / "pylintrc").write_text(
            "[MESSAGES CONTROL]\ndisable=all\n", encoding="utf-8"
        )
        plugin = write_plugin(tmp_path / "plugins", "simple", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "app.py"
        target.write_text(
            '"""App."""\nimport definitely_missing_pinned_xyz\n', encoding="utf-8"
        )
        process = run_pinned_cli(manifest, "-j", "1", "-f", "json2", str(target),
                                 cwd=tmp_path)
        assert process.returncode != 32, process.stderr
        report = load_report(process)
        assert any(m["symbol"] == "import-error" for m in report["messages"])
        assert any(m["symbol"] == "simple-pinned-msg" for m in report["messages"])

    @pytest.mark.parametrize("jobs", ["1", "2"])
    def test_frozen_bytes_survive_path_deletion_during_run(
        self, tmp_path: Path, jobs: str
    ) -> None:
        plugin_path = tmp_path / "self_delete_plugin.py"
        manifest_path = tmp_path / "manifest.json"
        plugin_path.write_text(
            '''
import os
from pylint.checkers import BaseChecker


class SelfDeleteChecker(BaseChecker):
    name = "self-delete-pinned"
    msgs = {"C9002": ("Frozen bytes diagnostic", "self-delete-msg", "f")}

    def visit_module(self, node):
        self.add_message("self-delete-msg", node=node)


def register(linter):
    # The verified bytes are already frozen in memory; remove the on-disk
    # plugin and manifest while the run is in progress.
    try:
        os.remove(__file__)
    except OSError:
        pass
    try:
        os.remove("''' + str(manifest_path) + '''")
    except OSError:
        pass
    linter.register_checker(SelfDeleteChecker(linter))
''',
            encoding="utf-8",
        )
        manifest = write_manifest(tmp_path, {"self_delete": plugin_path},
                                  name="manifest.json")
        assert manifest == manifest_path
        target = tmp_path / "app.py"
        target.write_text('"""App."""\n', encoding="utf-8")

        process = run_pinned_cli(
            manifest, "-j", jobs, "-f", "json2",
            "--disable=all", "--enable=self-delete-msg", str(target),
        )
        assert process.returncode == 16, (jobs, process.stderr)
        report = load_report(process)
        assert len(report["messages"]) == 1
        assert report["messages"][0]["message"] == "Frozen bytes diagnostic"
        assert not plugin_path.exists()
        assert not manifest_path.exists()

    @pytest.mark.parametrize("jobs", ["1", "2"])
    def test_same_named_environment_module_cannot_shadow_pinned_bytes(
        self, tmp_path: Path, jobs: str
    ) -> None:
        plugin = write_plugin(tmp_path / "plugins", "reviewed_key",
                              SIMPLE_PLUGIN_SOURCE.replace(
                                  "simple-pinned", "reviewed-key"
                              ).replace("Simple pinned diagnostic",
                                        "PINNED BYTES WON"))
        manifest = write_manifest(tmp_path, {"reviewed_key": plugin})
        decoy_dir = tmp_path / "decoy"
        decoy_dir.mkdir()
        # A same-named module on PYTHONPATH registering a conflicting checker.
        (decoy_dir / "reviewed_key.py").write_text(
            '''
from pylint.checkers import BaseChecker


class DecoyChecker(BaseChecker):
    name = "simple-pinned"
    msgs = {"C9001": ("DECOY DIAGNOSTIC", "reviewed-key-msg", "d")}

    def visit_module(self, node):
        self.add_message("reviewed-key-msg", node=node)


def register(linter):
    linter.register_checker(DecoyChecker(linter))
''',
            encoding="utf-8",
        )
        target = tmp_path / "target.py"
        target.write_text('"""T."""\n', encoding="utf-8")

        process = run_pinned_cli(
            manifest, "-j", jobs, "-f", "json2",
            "--disable=all", "--enable=reviewed-key-msg", str(target),
            extra_pythonpath=[str(decoy_dir)],
            cwd=tmp_path,
        )
        assert process.returncode == 16, (jobs, process.stderr)
        report = load_report(process)
        assert len(report["messages"]) == 1
        assert report["messages"][0]["message"] == "PINNED BYTES WON"

    def test_shipped_example_manifest_runs(self) -> None:
        for jobs in ("1", "2"):
            process = run_pinned_cli(
                EXAMPLE_MANIFEST, "-j", jobs, "-f", "json2",
                "--pinned-demo-greeting=example",
                "--disable=all", "--enable=pinned-demo-message",
                str(EXAMPLE_TARGET),
                cwd=REPO_ROOT / "examples" / "pinned_plugins",
            )
            assert process.returncode == 16, (jobs, process.stderr)
            report = load_report(process)
            assert len(report["messages"]) == 1
            assert report["messages"][0]["symbol"] == "pinned-demo-message"
            assert "EXAMPLE" in report["messages"][0]["message"]


class TestPinnedCLIValidation:
    def _run_manifest_text(
        self, tmp_path: Path, content: str, *cli_args: str
    ) -> subprocess.CompletedProcess[str]:
        manifest = tmp_path / "manifest.json"
        manifest.write_text(content, encoding="utf-8")
        target = tmp_path / "target.py"
        target.write_text('"""T."""\n', encoding="utf-8")
        return run_pinned_cli(manifest, *cli_args, str(target))

    @pytest.mark.parametrize(
        "content",
        [
            "{not valid json",
            "",
            "[]",
            "null",
            "{}",
            '{"": {"path": "/tmp/x.py", "sha256": "' + "a" * 64 + '"}}',
            '{"class": {"path": "/tmp/x.py", "sha256": "' + "a" * 64 + '"}}',
            '{"1bad": {"path": "/tmp/x.py", "sha256": "' + "a" * 64 + '"}}',
            '{"ok": [1, 2]}',
            '{"ok": {"path": "/relative/x.py", "sha256": "' + "a" * 64 + '"}}',
            '{"ok": {"path": "/etc/hosts", "sha256": "' + "a" * 64 + '"}}',
            '{"ok": {"path": "/tmp/no-such-plugin-xyz.py", "sha256": "'
            + "a" * 64
            + '"}}',
            '{"ok": {"path": "/tmp", "sha256": "' + "a" * 64 + '"}}',
            '{"ok": {"path": "/tmp/x.py", "sha256": "ABCDEF0123456789'
            'ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789"}}',
            '{"ok": {"path": "/tmp/x.py", "sha256": "deadbeef"}}',
            '{"ok": {"path": "/tmp/x.py", "sha256": "' + "0" * 64 + '"}}',
            '{"ok": {"path": "/tmp/x.py", "sha256": "' + "a" * 64 + '",'
            ' "extra": 1}}',
            '{"ok": {"path": "/tmp/x.py"}}',
        ],
        ids=lambda value: f"manifest-{value[:36]!r}",
    )
    def test_invalid_manifests_exit_32_empty_stdout(
        self, tmp_path: Path, content: str
    ) -> None:
        # The hard-coded /tmp paths need not exist for schema cases that fail
        # earlier; for the digest-mismatch case we point at a real file below
        # via the dedicated test. Here just assert the contract.
        process = self._run_manifest_text(tmp_path, content, "-j", "1")
        assert process.returncode == 32, (content, process.stderr)
        assert process.stdout == ""

    def test_duplicate_top_level_keys_exit_32(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        digest = sha256_file(plugin)
        path = str(plugin.resolve())
        content = (
            '{"k": {"path": "' + path + '", "sha256": "' + digest + '"}, '
            '"k": {"path": "' + path + '", "sha256": "' + digest + '"}}'
        )
        process = self._run_manifest_text(tmp_path, content)
        assert process.returncode == 32
        assert process.stdout == ""
        assert "Duplicate key" in process.stderr

    def test_non_utf8_manifest_exit_32(self, tmp_path: Path) -> None:
        manifest = tmp_path / "manifest.json"
        manifest.write_bytes(b'{"k": \xff\xfe}')
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = run_pinned_cli(manifest, str(target))
        assert process.returncode == 32
        assert process.stdout == ""

    def test_missing_manifest_file_exit_32(self, tmp_path: Path) -> None:
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = run_pinned_cli(tmp_path / "nope.json", str(target))
        assert process.returncode == 32
        assert process.stdout == ""

    def test_digest_mismatch_with_real_file_exit_32(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(
            tmp_path, {"k": (plugin, "0" * 64)}
        )
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = run_pinned_cli(manifest, str(target))
        assert process.returncode == 32
        assert process.stdout == ""
        assert "SHA-256 digest mismatch" in process.stderr

    def test_duplicate_paths_rejected(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"a": plugin, "b": plugin})
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = run_pinned_cli(manifest, str(target))
        assert process.returncode == 32
        assert process.stdout == ""
        assert "duplicate plugin path" in process.stderr

    @pytest.mark.parametrize(
        "cli_args",
        [
            ("--bogus",),
            ("-j", "0"),
            ("-j", "-1"),
            ("-j", "abc"),
            ("-j", "1.5"),
            ("-j0",),
            ("--jobs=0",),
            ("-f", "text"),
            ("-f", "json"),
            ("--output-format=text",),
            ("--help",),
            ("--version",),
            ("--rcfile", "/tmp/pylintrc"),
            ("--load-plugins", "something"),
            ("--score=n",),
            ("-r", "y"),
            ("--pinned-plugins",),
        ],
    )
    def test_invalid_cli_arguments_exit_32_empty_stdout(
        self, tmp_path: Path, cli_args: tuple[str, ...]
    ) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "t.py"
        target.write_text('"""T."""\n', encoding="utf-8")
        process = run_pinned_cli(manifest, *cli_args, str(target))
        assert process.returncode == 32, (cli_args, process.stderr)
        assert process.stdout == ""

    def test_duplicate_pinned_flag_exit_32(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = subprocess.run(
            [
                sys.executable, "-m", "pylint",
                "--pinned-plugins", str(manifest),
                "--pinned-plugins", str(manifest),
                "-f", "json2", str(target),
            ],
            cwd=str(tmp_path),
            env=subprocess_env(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert process.returncode == 32
        assert process.stdout == ""

    def test_missing_target_exit_32(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        process = run_pinned_cli(manifest, "-f", "json2")
        assert process.returncode == 32
        assert process.stdout == ""

    def test_bad_plugin_option_type_exit_32(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "opts", PLUGIN_OPTS_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "t.py"
        target.write_text('"""T."""\n', encoding="utf-8")
        process = run_pinned_cli(
            manifest, "--pinned-number=not-an-int", "-f", "json2", str(target)
        )
        assert process.returncode == 32
        assert process.stdout == ""

    @pytest.mark.parametrize(
        "plugin_source,expected_fragment",
        [
            ("def register(linter)\n    broken\n", "SyntaxError"),
            (
                "def register(linter):\n    raise RuntimeError('boom')\n",
                "boom",
            ),
            ("VALUE = 1\n", "does not define a callable register"),
            (
                "import definitely_missing_pkg_xyz\ndef register(linter):\n    pass\n",
                "ModuleNotFoundError",
            ),
        ],
        ids=["syntax", "register-raises", "no-register", "import-error"],
    )
    def test_plugin_load_or_register_errors_exit_32(
        self, tmp_path: Path, plugin_source: str, expected_fragment: str
    ) -> None:
        plugin = write_plugin(tmp_path / "p", "bad_plugin", plugin_source)
        manifest = write_manifest(tmp_path, {"bad_key": plugin})
        target = tmp_path / "t.py"
        target.write_text("", encoding="utf-8")
        process = run_pinned_cli(manifest, "-f", "json2", str(target))
        assert process.returncode == 32
        assert process.stdout == ""
        assert expected_fragment in process.stderr


class TestPinnedPluginsUnit:
    def test_requested_detection(self) -> None:
        assert pinned_plugins_requested(["--pinned-plugins", "m.json"])
        assert pinned_plugins_requested(["x", "--pinned-plugins=m.json", "t.py"])
        assert not pinned_plugins_requested(["--load-plugins", "pinned_plugins"])
        assert not pinned_plugins_requested(["target.py"])

    def test_extract_argument_forms(self) -> None:
        path, rest = extract_pinned_plugins_argument(
            ["--pinned-plugins", "m.json", "-j", "2", "t.py"]
        )
        assert path == "m.json"
        assert rest == ["-j", "2", "t.py"]

        path, rest = extract_pinned_plugins_argument(
            ["--pinned-plugins=m.json", "-fjson2", "t"]
        )
        assert path == "m.json"
        assert rest == ["-fjson2", "t"]

        path, rest = extract_pinned_plugins_argument(["-j", "1", "t"])
        assert path is None
        assert rest == ["-j", "1", "t"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["--pinned-plugins"],
            ["--pinned-plugins=", "t"],
            ["--pinned-plugins", "a", "--pinned-plugins", "b"],
        ],
    )
    def test_extract_argument_rejects_bad(self, argv: list[str]) -> None:
        with pytest.raises(PinnedPluginsError):
            extract_pinned_plugins_argument(argv)

    def test_load_manifest_freezes_bytes(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path, "frozen_plugin", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"frozen_key": plugin})
        bundle = load_pinned_manifest(str(manifest))
        assert len(bundle.entries) == 1
        entry = bundle.entries[0]
        assert entry.key == "frozen_key"
        assert entry.data == plugin.read_bytes()
        assert entry.sha256 == sha256_file(plugin)
        assert entry.module_name.startswith("_pylint_pinned_plugin_")

        # Delete the file and manifest: the bundle still owns the bytes.
        plugin.unlink()
        manifest.unlink()
        assert entry.data == SIMPLE_PLUGIN_SOURCE.encode("utf-8")

    def test_run_in_process_error_keeps_stdout_empty(self, tmp_path: Path) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = run_pinned_plugins(
            ["--pinned-plugins", str(tmp_path / "missing.json"), "t.py"],
            out=out,
            err=err,
        )
        assert code == 32
        assert out.getvalue() == ""
        assert err.getvalue()

    def test_run_in_process_success_writes_json(self, tmp_path: Path) -> None:
        plugin = write_plugin(tmp_path / "p", "simple", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        target = tmp_path / "t.py"
        target.write_text('"""T."""\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        code = run_pinned_plugins(
            [
                "--pinned-plugins", str(manifest), "-j", "1", "-f", "json2",
                "--disable=all", "--enable=simple-pinned-msg", str(target),
            ],
            out=out,
            err=err,
        )
        assert code == 16
        assert err.getvalue() == ""
        report = json.loads(out.getvalue())
        assert len(report["messages"]) == 1
        assert report["messages"][0]["symbol"] == "simple-pinned-msg"

    def test_classic_entry_point_without_flag_is_unaffected(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "clean.py"
        target.write_text('"""Clean module."""\nVALUE = 1\n', encoding="utf-8")
        process = subprocess.run(
            [
                sys.executable, "-m", "pylint", "-j", "1", "-f", "json2",
                "--disable=all", "--enable=C0114", str(target),
            ],
            cwd=str(tmp_path),
            env=subprocess_env(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert process.returncode == 0, process.stderr
        report = json.loads(process.stdout)
        assert report["messages"] == []

    def test_parse_pinned_plugins_args_envelope(self) -> None:
        options = parse_pinned_plugins_args(
            ["--pinned-plugins", "m.json", "-j", "2", "-f", "json2",
             "--enable=X", "target.py"]
        )
        assert options.manifest_file == "m.json"
        assert options.jobs == 2
        assert options.output_format == "json2"
        assert options.remaining == ("-j", "2", "-f", "json2", "--enable=X", "target.py")

        attached = parse_pinned_plugins_args(
            ["--pinned-plugins=m.json", "--jobs=3", "-fjson2", "t"]
        )
        assert attached.manifest_file == "m.json"
        assert attached.jobs == 3
        assert attached.output_format == "json2"

        defaults = parse_pinned_plugins_args(["--pinned-plugins", "m.json", "t"])
        assert defaults.jobs == 1
        assert defaults.output_format is None

    @pytest.mark.parametrize(
        "argv",
        [
            ["--pinned-plugins", "m", "-j", "0"],
            ["--pinned-plugins", "m", "-j", "x"],
            ["--pinned-plugins", "m", "-f", "text"],
            ["--pinned-plugins", "m", "--output-format=json"],
            ["-j", "1", "t"],
        ],
    )
    def test_parse_pinned_plugins_args_rejects_bad(self, argv: list[str]) -> None:
        with pytest.raises(PinnedPluginsError):
            parse_pinned_plugins_args(argv)

    def test_load_pinned_plugins_returns_frozen_entries(
        self, tmp_path: Path
    ) -> None:
        plugin = write_plugin(tmp_path, "p", SIMPLE_PLUGIN_SOURCE)
        manifest = write_manifest(tmp_path, {"k": plugin})
        entries = load_pinned_plugins(str(manifest))
        assert isinstance(entries, tuple)
        assert len(entries) == 1
        assert entries[0].key == "k"
        assert entries[0].data == plugin.read_bytes()
