import json
import os
import shlex
import subprocess
import sys

import pytest

from test_reader_probe import ROOT, require_executable


BASH_SKIPPED = "  bash: not run: outside subset"
ASSIGNMENT_COMMAND = "K=x {write}"


def run_probe(tmp_path, source):
    probe = tmp_path / "probe.envfile"
    probe.write_text(source + "\n", encoding="utf-8")
    # Resolve the relative Node fixture within the test directory.
    return subprocess.run(
        [sys.executable, str(ROOT / "envparity.py"), str(probe)],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", os.defpath), "TMPDIR": str(tmp_path)},
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "marker"


def render_case(template, marker):
    target = shlex.quote(str(marker))
    touch = shlex.quote(require_executable("touch"))
    return template.format(marker=target, write=f"{touch} {target}")


def assert_marker_absent(marker):
    assert not marker.exists(), "P3 marker was created"


def assert_outside_rows(result, *numbers):
    assert result.returncode == 1, result.stderr or result.stdout
    lines = result.stdout.splitlines()
    for number in numbers:
        start = next((
            index for index, row in enumerate(lines)
            if row.startswith(f"line {number}, column ") and " OUTSIDE_SUBSET" in row
        ), None)
        assert start is not None, f"expected OUTSIDE_SUBSET for line {number}"
        bash, node, dotenv = lines[start + 1:start + 4]
        assert bash.startswith(BASH_SKIPPED)
        assert node.startswith("  node: ")
        assert dotenv.startswith("  python-dotenv: ")


def log_marker_result(result, marker):
    bash_rows = [line.strip() for line in result.stdout.splitlines() if line.startswith("  bash: ")]
    print(f"P3 exit={result.returncode}, bash={bash_rows}, marker_exists={marker.exists()}")


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize("position", ["value", "key"])
@pytest.mark.parametrize(
    "value,key",
    [
        # In two-line cases, check the bare construct separately from the marker command.
        pytest.param("K=$({write})", "$({write})=x", id="command-substitution"),
        pytest.param("K=`{write}`", "`{write}`=x", id="backticks"),
        pytest.param("K=x;{write}", "true;{write} #=x", id="semicolon"),
        pytest.param("K=x&&{write}", "true&&{write} #=x", id="and-list"),
        pytest.param("K=x||{write}\nNEXT=x false||{write}", "false||{write} #=x", id="or-list"),
        pytest.param("K=x|{write}", "true|{write} #=x", id="pipe"),
        pytest.param("K=x>{marker}", "true>{marker} #=x", id="output-redirect"),
        pytest.param("K=x<{marker}\nNEXT=x<{marker};{write}", "true<{marker};{write} #=x", id="input-redirect"),
        pytest.param(ASSIGNMENT_COMMAND, "{write} #=x", id="assignment-command"),
        pytest.param("K=*?[ab] {write}", "K*?[ab];{write} #=x", id="unquoted-wildcard"),
        pytest.param("K=~;{write}", "~;{write} #=x", id="tilde"),
        pytest.param("K=$((1))\nNEXT=$((1));{write}", "K$((1));{write} #=x", id="arithmetic-expansion"),
        pytest.param("K=${{PATH}}\nNEXT=${{PATH}};{write}", "K${{PATH}};{write} #=x", id="parameter-expansion"),
        pytest.param("K=x&{write}", "true&{write} #=x", id="background"),
        pytest.param("K=x\\\n {write}", "\\\n{write} #=x", id="line-continuation"),
    ],
)
def test_shell_constructs_are_excluded_in_key_and_value_positions(tmp_path, marker, position, value, key):
    source = render_case(value if position == "value" else key, marker)
    result = run_probe(tmp_path, source)

    log_marker_result(result, marker)
    assert_marker_absent(marker)
    assert_outside_rows(result, *range(1, source.count("\n") + 2))


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{write}", id="bare-command"),
        pytest.param("export K=x;{write}", id="export-prefix"),
        pytest.param("K =x;{write}", id="space-before-equals"),
    ],
)
def test_command_lines_with_nonportable_assignment_syntax_are_excluded(tmp_path, marker, template):
    result = run_probe(tmp_path, render_case(template, marker))

    log_marker_result(result, marker)
    assert_marker_absent(marker)
    assert_outside_rows(result, 1)


@pytest.mark.usefixtures("real_readers")
def test_node_options_is_read_as_data_without_starting_the_script(tmp_path, marker):
    script = tmp_path / "startup.cjs"
    script.write_text(
        f"require('node:fs').writeFileSync({json.dumps(str(marker))}, '');\n",
        encoding="utf-8",
    )
    value = f"--require=./{script.name}"
    result = run_probe(tmp_path, f"NODE_OPTIONS={value}")

    log_marker_result(result, marker)
    assert_marker_absent(marker)
    lines = result.stdout.splitlines()
    assert lines[1].startswith("node (util.parseEnv): ran (")
    if result.returncode == 0:
        assert f"NODE_OPTIONS PORTABLE {value}" in lines
    else:
        assert_outside_rows(result, 1)
        assert any(" OUTSIDE_SUBSET NODE_OPTIONS:" in line for line in lines)
    assert f"  node: {value!r}" in lines
    assert f"  python-dotenv: {value!r}" in lines
    print(f"P3 Node NODE_OPTIONS={value!r}")


@pytest.mark.usefixtures("real_readers")
def test_bash_startup_assignments_leave_bash_output_intact(tmp_path, marker):
    startup = tmp_path / "startup.sh"
    startup.write_text(render_case("{write}\n", marker), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_touch = bin_dir / "touch"
    path_marker = tmp_path / "path-marker"
    fake_touch.write_text(render_case("#!/bin/sh\n{write}\n", path_marker), encoding="utf-8")
    fake_touch.chmod(0o755)
    settings = {"BASH_ENV": startup, "ENV": startup, "PATH": bin_dir}
    result = run_probe(tmp_path, "\n".join([
        "BEFORE=first", *(f"{key}={value}" for key, value in settings.items()), "touch", "AFTER=last",
    ]))

    log_marker_result(result, marker)
    print(f"P3 fake touch marker_exists={path_marker.exists()}")
    assert_marker_absent(marker)
    assert_marker_absent(path_marker)
    assert_outside_rows(result, 2, 3, 4, 5)
    lines = result.stdout.splitlines()
    assert lines[0].startswith("bash: ran (")
    offset = len(b"BEFORE=first\n")
    for number, (key, value) in enumerate(settings.items(), 2):
        assert (
            f"line {number}, column 1, byte offset {offset} (0-based) OUTSIDE_SUBSET {key}: SHELL_SPECIAL_NAME\n"
            f"{BASH_SKIPPED} (SHELL_SPECIAL_NAME)\n"
            f"  node: {str(value)!r}\n  python-dotenv: {str(value)!r}"
        ) in result.stdout
        offset += len(f"{key}={value}\n".encode("utf-8"))
    for number, key, value in [(1, "BEFORE", "first"), (6, "AFTER", "last")]:
        # Node 22.12 drops AFTER after the bare `touch` line, so that row carries a position heading.
        row = next(
            index for index, line in enumerate(lines)
            if line == f"line {number}" or line.startswith(f"line {number}, ")
        )
        assert lines[row + 1].startswith(f"{key} ")
        assert lines[row + 2] == f"  bash: {value!r}"


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize("key", ["UID", "EUID", "PPID", "SHELLOPTS", "BASHOPTS", "IFS"])
def test_bash_special_variables_are_not_portable(tmp_path, key):
    result = run_probe(tmp_path, f"{key}=literal")

    assert_outside_rows(result, 1)
    assert (
        f"line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET {key}: SHELL_SPECIAL_NAME\n"
        f"{BASH_SKIPPED} (SHELL_SPECIAL_NAME)\n"
        "  node: 'literal'\n  python-dotenv: 'literal'"
    ) in result.stdout


@pytest.mark.usefixtures("real_readers")
def test_p3_marker_oracle_detects_direct_shell_execution(tmp_path, marker):
    bash = require_executable("bash")
    source = render_case(ASSIGNMENT_COMMAND, marker)
    assert_marker_absent(marker)

    unsafe_control = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", source],
        cwd=tmp_path,
        env={},
        capture_output=True,
        timeout=5,
    )
    assert unsafe_control.returncode == 0, unsafe_control.stderr
    with pytest.raises(AssertionError, match="P3 marker was created") as rejected:
        assert_marker_absent(marker)
    failure = rejected.value.args[0].splitlines()[0]
    print(f"P3 calibration RED: marker_exists={marker.exists()}, {failure}")

    marker.unlink()
    result = run_probe(tmp_path, source)
    assert_marker_absent(marker)
    assert_outside_rows(result, 1)
    print(f"P3 calibration GREEN: exit={result.returncode}, marker_exists={marker.exists()}")
