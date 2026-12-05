# Licensed under the GPL: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
# For details: https://github.com/pylint-dev/pylint/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/pylint/blob/main/CONTRIBUTORS.txt

"""Tests for the ``pylint --context-matrix`` mode."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from pylint.lint.context_matrix import (
    ContextMatrixError,
    load_context_matrix,
    parse_context_matrix_args,
    run_context_matrix,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = str(REPO_ROOT)
    if env.get("PYTHONPATH"):
        pythonpath += os.pathsep + env["PYTHONPATH"]
    env["PYTHONPATH"] = pythonpath
    return env


def run_matrix_cli(
    matrix_file: Path,
    *extra_args: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pylint",
            "--context-matrix",
            str(matrix_file),
            *extra_args,
        ],
        cwd=str(cwd if cwd is not None else matrix_file.parent),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def write_matrix(tmp_path: Path, data: dict[str, Any], name: str = "matrix.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def load_report(process: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        return json.loads(process.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostic helper
        raise AssertionError(
            f"Expected a JSON document on stdout (rc={process.returncode}).\n"
            f"stdout={process.stdout[:1000]!r}\nstderr={process.stderr[:2000]!r}"
        ) from exc


def normalized_signature(report: dict[str, Any]) -> tuple[Any, ...]:
    messages = sorted(
        (
            message["context"],
            message["messageId"],
            message["symbol"],
            message["message"],
        )
        for message in report["messages"]
    )
    return (
        report["statistics"]["messageTypeCount"],
        report["statistics"]["byContext"],
        messages,
    )


def build_isolation_tree(root: Path) -> dict[str, Any]:
    """Build the headline fixture: one shared app, two deployment roots."""
    root.mkdir(parents=True, exist_ok=True)
    app = root / "app.py"
    app.write_text("import dep\n", encoding="utf-8")

    with_deps = root / "deps_with"
    with_deps.mkdir()
    (with_deps / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")

    without_deps = root / "deps_without"
    without_deps.mkdir()
    (without_deps / ".keep").write_text("", encoding="utf-8")

    return {
        "with-deps": {
            "roots": [str(root), str(with_deps)],
            "files": [str(app)],
        },
        "without-deps": {
            "roots": [str(root), str(without_deps)],
            "files": [str(app)],
        },
    }


class TestContextMatrixCLI:
    def test_output_shape_context_and_by_context(self, tmp_path: Path) -> None:
        data = build_isolation_tree(tmp_path)
        matrix = write_matrix(tmp_path, data)

        process = run_matrix_cli(
            matrix, "-j", "1", "-f", "json2",
            "--disable=all", "--enable=E0401",
        )

        assert process.returncode == 2, process.stderr
        report = load_report(process)
        assert set(report) == {"messages", "statistics"}
        assert set(report["statistics"]) == {
            "messageTypeCount",
            "modulesLinted",
            "score",
            "byContext",
        }
        assert {message["context"] for message in report["messages"]} == {"without-deps"}
        for message in report["messages"]:
            assert message["messageId"] == "E0401"
            assert message["context"] == "without-deps"
            # The standard json2 fields are still present.
            assert {"type", "messageId", "symbol", "path", "absolutePath"} <= set(message)

        stats = report["statistics"]
        assert stats["messageTypeCount"] == {
            "fatal": 0,
            "error": 1,
            "warning": 0,
            "refactor": 0,
            "convention": 0,
            "info": 0,
        }
        assert stats["byContext"] == {
            "with-deps": {
                "fatal": 0,
                "error": 0,
                "warning": 0,
                "refactor": 0,
                "convention": 0,
                "info": 0,
            },
            "without-deps": {
                "fatal": 0,
                "error": 1,
                "warning": 0,
                "refactor": 0,
                "convention": 0,
                "info": 0,
            },
        }

    def test_missing_import_in_one_context_does_not_see_other_roots(
        self, tmp_path: Path
    ) -> None:
        data = build_isolation_tree(tmp_path)
        matrix = write_matrix(tmp_path, data)

        for jobs in ("1", "2"):
            process = run_matrix_cli(
                matrix, "-j", jobs, "-f", "json2",
                "--disable=all", "--enable=import-error",
            )
            assert process.returncode == 2, (jobs, process.stderr)
            report = load_report(process)
            errors = [
                message
                for message in report["messages"]
                if message["symbol"] == "import-error"
            ]
            assert len(errors) == 1
            assert errors[0]["context"] == "without-deps"
            assert "dep" in errors[0]["message"]

    def test_roots_are_searched_in_declared_order(self, tmp_path: Path) -> None:
        first = tmp_path / "r1"
        second = tmp_path / "r2"
        project = tmp_path / "proj"
        for directory in (first, second, project):
            directory.mkdir(parents=True)
        (first / "same.py").write_text("def first_only() -> int:\n    return 1\n", encoding="utf-8")
        (second / "same.py").write_text("def second_only() -> int:\n    return 2\n", encoding="utf-8")
        app = project / "app.py"
        app.write_text(
            '"""App."""\n\nimport same\n\nsame.first_only()\nsame.second_only()\n',
            encoding="utf-8",
        )
        matrix = write_matrix(
            tmp_path,
            {
                "ordered": {
                    "roots": [str(first), str(second), str(project)],
                    "files": [str(app)],
                }
            },
        )

        process = run_matrix_cli(
            matrix, "-j", "2",
            "--disable=all", "--enable=no-member",
        )
        assert process.returncode == 2, process.stderr
        report = load_report(process)
        no_member = [m for m in report["messages"] if m["symbol"] == "no-member"]
        assert len(no_member) == 1
        assert "second_only" in no_member[0]["message"]
        assert no_member[0]["context"] == "ordered"

    def test_cycle_across_workers_is_group_scoped(self, tmp_path: Path) -> None:
        def make_cycle(directory: Path, suffix: str) -> tuple[list[str], list[str]]:
            directory.mkdir(parents=True)
            a = directory / "cyc_a.py"
            b = directory / "cyc_b.py"
            a.write_text(
                f"import cyc_b\n\nA{suffix} = cyc_b.B{suffix} + 1\n",
                encoding="utf-8",
            )
            b.write_text(
                f"import cyc_a\n\nB{suffix} = cyc_a.A{suffix} + 1\n",
                encoding="utf-8",
            )
            return [str(a), str(b)], [str(directory)]

        files_a, roots_a = make_cycle(tmp_path / "ctx_a", "A")
        files_b, roots_b = make_cycle(tmp_path / "ctx_b", "B")
        matrix = write_matrix(
            tmp_path,
            {
                "group-a": {"roots": roots_a, "files": files_a},
                "group-b": {"roots": roots_b, "files": files_b},
            },
        )

        process = run_matrix_cli(
            matrix, "-j", "2", "-f", "json2",
            "--disable=all", "--enable=cyclic-import",
        )
        assert process.returncode == 8, process.stderr  # R status bit
        report = load_report(process)
        cycles = [m for m in report["messages"] if m["symbol"] == "cyclic-import"]
        assert {m["context"] for m in cycles} == {"group-a", "group-b"}
        assert len(cycles) == 2
        for context in ("group-a", "group-b"):
            assert report["statistics"]["byContext"][context]["refactor"] == 1
        # Each cycle only mentions its own modules.
        cycle_messages = {
            context: [m["message"] for m in cycles if m["context"] == context]
            for context in ("group-a", "group-b")
        }
        assert all(
            "cyc_a -> cyc_b" in message
            for messages in cycle_messages.values()
            for message in messages
        )

    def test_diagnostics_invariant_to_jobs_and_context_order(  # pylint: disable=too-many-locals
        self, tmp_path: Path
    ) -> None:
        # Flat, non-overlapping roots so every file's module name is computed
        # relative to its own root (no package-prefix renaming).
        base = tmp_path / "matrix"
        app_dir = base / "approot"
        app_dir.mkdir(parents=True)
        (app_dir / "app.py").write_text("import dep\n", encoding="utf-8")

        dep_with = base / "deps_with"
        dep_with.mkdir()
        (dep_with / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")
        dep_without = base / "deps_without"
        dep_without.mkdir()

        def add_cycle(directory: Path) -> list[str]:
            directory.mkdir(parents=True)
            a = directory / "cyc_a.py"
            b = directory / "cyc_b.py"
            a.write_text("import cyc_b\n", encoding="utf-8")
            b.write_text("import cyc_a\n", encoding="utf-8")
            return [str(a), str(b)]

        cycle_with = base / "cyc_with"
        cycle_without = base / "cyc_without"
        cyc_files_with = add_cycle(cycle_with)
        cyc_files_without = add_cycle(cycle_without)

        data = {
            "with-deps": {
                "roots": [str(app_dir), str(dep_with), str(cycle_with)],
                "files": [str(app_dir / "app.py"), *cyc_files_with],
            },
            "without-deps": {
                "roots": [str(app_dir), str(dep_without), str(cycle_without)],
                "files": [str(app_dir / "app.py"), *cyc_files_without],
            },
        }

        ordered = write_matrix(tmp_path, data, "ordered.json")
        swapped = write_matrix(
            tmp_path,
            {name: data[name] for name in reversed(list(data))},
            "swapped.json",
        )

        signatures: list[tuple[Any, ...]] = []
        exit_codes: list[int] = []
        for matrix_file, jobs in (
            (ordered, "1"),
            (ordered, "2"),
            (ordered, "4"),
            (swapped, "1"),
            (swapped, "2"),
        ):
            process = run_matrix_cli(
                matrix_file, "-j", jobs, "-f", "json2",
                "--disable=all", "--enable=E0401,R0401",
            )
            assert process.stderr == ""
            exit_codes.append(process.returncode)
            signatures.append(normalized_signature(load_report(process)))

        assert len(set(exit_codes)) == 1
        assert exit_codes[0] == 10  # E (2) | R (8)
        first = signatures[0]
        for signature in signatures[1:]:
            assert signature == first

    def test_exit_status_bits_follow_pylint_categories(self, tmp_path: Path) -> None:
        # Convention-only diagnostic -> bit 16.
        doc = tmp_path / "no_docstring.py"
        doc.write_text("VALUE = 1\n", encoding="utf-8")
        matrix = write_matrix(
            tmp_path,
            {"c-only": {"roots": [str(tmp_path)], "files": [str(doc)]}},
            "c.json",
        )
        process = run_matrix_cli(
            matrix, "--disable=all", "--enable=C0114",
        )
        assert process.returncode == 16, process.stderr
        report = load_report(process)
        assert report["statistics"]["messageTypeCount"]["convention"] == 1

        # Everything disabled -> no messages -> exit 0, group still recorded.
        process = run_matrix_cli(matrix, "--disable=all")
        assert process.returncode == 0, process.stderr
        report = load_report(process)
        assert report["messages"] == []
        assert report["statistics"]["byContext"]["c-only"] == {
            "fatal": 0,
            "error": 0,
            "warning": 0,
            "refactor": 0,
            "convention": 0,
            "info": 0,
        }

    def test_same_real_file_is_checked_once_per_group(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        target = root / "nodoc.py"
        target.write_text("VALUE = 1\n", encoding="utf-8")
        link = root / "nodoc_link.py"
        link.symlink_to(target.name)
        matrix = write_matrix(
            tmp_path,
            {
                "g": {
                    "roots": [str(root)],
                    "files": [str(target), str(link), str(target)],
                }
            },
        )
        process = run_matrix_cli(
            matrix, "-j", "2", "--disable=all", "--enable=C0114",
        )
        assert process.returncode == 16, process.stderr
        report = load_report(process)
        assert len(report["messages"]) == 1
        assert report["statistics"]["byContext"]["g"]["convention"] == 1

    def test_auto_discovered_config_is_not_read(self, tmp_path: Path) -> None:
        # A pylintrc in the working directory that disables every message.
        (tmp_path / "pylintrc").write_text(
            "[MESSAGES CONTROL]\ndisable=all\n", encoding="utf-8"
        )
        app = tmp_path / "app.py"
        app.write_text('"""App."""\n\nimport definitely_missing_module_xyz\n', encoding="utf-8")
        matrix = write_matrix(
            tmp_path,
            {"ctx": {"roots": [str(tmp_path)], "files": [str(app)]}},
        )

        matrix_process = run_matrix_cli(matrix, "-j", "1")
        # Default checks report the import error (and possibly the unused import);
        # the hostile pylintrc must not have disabled anything.
        assert matrix_process.returncode != 32, matrix_process.stderr
        assert matrix_process.returncode & 2  # Pylint ERROR status bit
        report = load_report(matrix_process)
        assert any(m["symbol"] == "import-error" for m in report["messages"])

        # The same pylintrc is effective for the classic entry point, proving
        # that the matrix mode deliberately bypasses config discovery.
        classic = subprocess.run(
            [sys.executable, "-m", "pylint", str(app)],
            cwd=str(tmp_path),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert classic.returncode == 32
        assert "No files to lint" in classic.stdout


class TestContextMatrixValidation:
    def _run(self, tmp_path: Path, content: str | None, *cli_args: str) -> subprocess.CompletedProcess[str]:
        if content is None:
            matrix = tmp_path / "missing.json"
        else:
            matrix = tmp_path / "matrix.json"
            matrix.write_text(content, encoding="utf-8")
        return run_matrix_cli(matrix, *cli_args)

    @pytest.mark.parametrize(
        "content",
        [
            "{not valid json",
            "",
            "[]",
            "null",
            "{}",
            '{"": {"roots": ["/tmp"], "files": ["/tmp/x.py"]}}',
            '{"a": [1, 2]}',
            '{"a": {"roots": [], "files": ["/tmp/x.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": []}}',
            '{"a": {"roots": " /tmp", "files": ["/tmp/x.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": "x.py"}}',
            '{"a": {"roots": ["/nonexistent-root-xyz"], "files": ["/tmp/x.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": ["/nonexistent-file-xyz.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": ["/tmp"]}}',
            '{"a": {"roots": ["/tmp"], "files": ["/etc/hosts"]}}',
            '{"a": {"roots": ["/tmp"], "files": ["/relative/app.py"]}}',
            '{"a": {"roots": ["relative/root"], "files": ["/tmp/x.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": ["/tmp/x.py"], "extra": 1}}',
            '{"a": {"roots": [1], "files": ["/tmp/x.py"]}}',
            '{"a": {"roots": ["/tmp"], "files": [1]}}',
        ],
        ids=lambda value: f"json-{value[:40]!r}",
    )
    def test_invalid_matrix_files_exit_32_with_empty_stdout(
        self, tmp_path: Path, content: str
    ) -> None:
        process = self._run(tmp_path, content)
        assert process.returncode == 32, (content, process.stderr)
        assert process.stdout == ""

    def test_non_utf8_matrix_exit_32(self, tmp_path: Path) -> None:
        matrix = tmp_path / "matrix.json"
        matrix.write_bytes(b'{"a": {"roots": ["/tmp"], "files": ["\xff\xfe.py"]}}')
        process = run_matrix_cli(matrix)
        assert process.returncode == 32
        assert process.stdout == ""

    def test_duplicate_json_keys_exit_32(self, tmp_path: Path) -> None:
        content = (
            '{"a": {"roots": ["/tmp"], "files": ["/tmp/x.py"]}, '
            '"a": {"roots": ["/var"], "files": ["/var/y.py"]}}'
        )
        process = self._run(tmp_path, content)
        assert process.returncode == 32
        assert process.stdout == ""

        nested = '{"a": {"roots": ["/tmp"], "roots": ["/var"], "files": ["/tmp/x.py"]}}'
        process = self._run(tmp_path, nested)
        assert process.returncode == 32
        assert process.stdout == ""

    def test_file_outside_roots_rejected(self, tmp_path: Path) -> None:
        inside = tmp_path / "root"
        inside.mkdir()
        app = inside / "app.py"
        app.write_text("", encoding="utf-8")
        outside = tmp_path / "outside"
        outside.mkdir()
        other = outside / "other.py"
        other.write_text("", encoding="utf-8")
        content = json.dumps(
            {"a": {"roots": [str(inside)], "files": [str(other), str(app)]}}
        )
        process = self._run(tmp_path, content)
        assert process.returncode == 32
        assert process.stdout == ""

    @pytest.mark.parametrize(
        "cli_args",
        [
            ("--bogus",),
            ("some_positional.py",),
            ("-j", "0"),
            ("-j", "-1"),
            ("-j", "abc"),
            ("-j", "1.5"),
            ("-j0",),
            ("-f", "text"),
            ("-f", "json"),
            ("--help",),
            ("--rcfile", "/tmp/pylintrc"),
            ("--context-matrix",),
            ("-j", "2", "-j", "3"),
        ],
    )
    def test_invalid_cli_arguments_exit_32_with_empty_stdout(
        self, tmp_path: Path, cli_args: tuple[str, ...]
    ) -> None:
        matrix = write_matrix(
            tmp_path,
            {"a": {"roots": [str(tmp_path)], "files": []}},
        )
        # The empty files array would itself be invalid, but CLI parsing fails
        # first for the cases above; for the duplicated-flag cases the matrix
        # content is irrelevant. Use a valid matrix for the path argument.
        app = tmp_path / "app.py"
        app.write_text("", encoding="utf-8")
        matrix.write_text(
            json.dumps({"a": {"roots": [str(tmp_path)], "files": [str(app)]}}),
            encoding="utf-8",
        )
        process = run_matrix_cli(matrix, *cli_args)
        assert process.returncode == 32, (cli_args, process.stderr)
        assert process.stdout == ""

    def test_missing_matrix_file_exit_32(self, tmp_path: Path) -> None:
        process = run_matrix_cli(tmp_path / "nope.json")
        assert process.returncode == 32
        assert process.stdout == ""

    def test_run_context_matrix_in_process_silence_on_error(self, tmp_path: Path) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = run_context_matrix(
            ["--context-matrix", str(tmp_path / "nope.json")], out=out, err=err
        )
        assert code == 32
        assert out.getvalue() == ""
        assert err.getvalue()


class TestContextMatrixUnit:
    def test_parse_defaults(self) -> None:
        options = parse_context_matrix_args(["--context-matrix", "m.json"])
        assert options.matrix_file == "m.json"
        assert options.jobs == 1
        assert not options.xable_args

    @pytest.mark.parametrize(
        "argv,expected_jobs",
        [
            (["--context-matrix", "m", "-j", "2"], 2),
            (["--context-matrix", "m", "--jobs", "3"], 3),
            (["--context-matrix=m", "-j4"], 4),
            (["--context-matrix", "m", "--jobs=5", "--output-format=json2"], 5),
            (["--context-matrix", "m", "-fjson2"], 1),
        ],
    )
    def test_parse_jobs_spellings(self, argv: Sequence[str], expected_jobs: int) -> None:
        assert parse_context_matrix_args(list(argv)).jobs == expected_jobs

    @pytest.mark.parametrize(
        "argv",
        [
            ["--context-matrix", "m", "-j", "0"],
            ["--context-matrix", "m", "-j", "-2"],
            ["--context-matrix", "m", "-j", "x"],
            ["--context-matrix", "m", "-f", "text"],
            ["--context-matrix", "m", "--unknown"],
            ["--context-matrix", "m", "positional.py"],
        ],
    )
    def test_parse_rejects_bad_arguments(self, argv: Sequence[str]) -> None:
        with pytest.raises(ContextMatrixError):
            parse_context_matrix_args(list(argv))

    def test_parse_normalizes_enable_disable(self) -> None:
        options = parse_context_matrix_args(
            [
                "--context-matrix",
                "m",
                "--disable=all",
                "--enable",
                "E0401",
                "-d",
                "W",
                "-eR0401",
            ]
        )
        assert options.xable_args == (
            "--disable=all",
            "--enable=E0401",
            "--disable=W",
            "--enable=R0401",
        )

    def test_load_matrix_validates_and_dedupes(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        app = root / "app.py"
        app.write_text("", encoding="utf-8")
        matrix = tmp_path / "m.json"
        matrix.write_text(
            json.dumps(
                {
                    "ctx": {
                        "roots": [str(root)],
                        "files": [str(app), str(app)],
                    }
                }
            ),
            encoding="utf-8",
        )
        groups = load_context_matrix(str(matrix))
        assert len(groups) == 1
        assert groups[0].name == "ctx"
        assert groups[0].roots == (str(root.resolve()),)
        assert groups[0].files == (str(app),)

    def test_load_matrix_rejects_duplicate_keys(self, tmp_path: Path) -> None:
        matrix = tmp_path / "m.json"
        matrix.write_text(
            '{"ctx": {"roots": ["/tmp"], "files": ["/tmp/a.py"], "ctx": {}}}',
            encoding="utf-8",
        )
        with pytest.raises(ContextMatrixError):
            load_context_matrix(str(matrix))
