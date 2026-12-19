import os
import re
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, metadata, version
from pathlib import Path

import pytest

import envparity


ROOT = Path(__file__).resolve().parents[1]
NODE_REQUIREMENT = "needs 20.12+ on 20.x, 21.7+ on 21.x, or 22+"


def require_executable(name):
    executable = shutil.which(name)
    if executable is None:
        pytest.skip(f"{name} is not installed")
    return executable


def require_python_dotenv():
    try:
        return version("python-dotenv")
    except PackageNotFoundError:
        pytest.skip("python-dotenv is not installed")


def run_cli(tmp_path, content, *, overrides=None):
    probe = tmp_path / "probe.envfile"
    probe.write_bytes(content)
    return subprocess.run(
        [sys.executable, "-m", "envparity", str(probe)],
        cwd=ROOT,
        env={**os.environ, **(overrides or {})},
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )


def executable_version(command):
    return subprocess.check_output(command, env={}, encoding="utf-8", timeout=5).strip()


def node_supports_parse_env(release):
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.[0-9]+", release)
    if match is None:
        return False
    major, minor = map(int, match.groups())
    return major >= 22 or (major == 21 and minor >= 7) or (major == 20 and minor >= 12)


def require_node_parse_env():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    try:
        release = executable_version([node, "--version"])
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pytest.skip("could not determine node version")
    if not node_supports_parse_env(release):
        pytest.skip(f"node {release or '<empty version>'} lacks util.parseEnv; {NODE_REQUIREMENT}")
    return node


def test_node_parse_env_support_matches_release_table():
    cases = (
        ("v18.19.1", False),
        ("v20.11.1", False),
        ("v20.12.0", True),
        ("v20.12.0-rc.1", False),
        ("v21.6.2", False),
        ("v21.7.0", True),
        ("v22.0.0", True),
        ("v24.22.1", True),
        ("", False),
        ("亂碼", False),
    )
    for release, supported in cases:
        assert node_supports_parse_env(release) is supported, repr(release)


def test_one_assignment_is_portable_on_three_real_readers(tmp_path):
    bash = require_executable("bash")
    node = require_node_parse_env()
    bash_version = executable_version([bash, "--noprofile", "--norc", "-c", 'printf "%s" "$BASH_VERSION"'])
    node_version = executable_version([node, "-p", "process.versions.node"])
    dotenv_version = require_python_dotenv()

    result = run_cli(tmp_path, b"A=1\n")

    lines = result.stdout.splitlines()
    assert f"bash: 已執行 ({bash_version})" in lines
    assert f"node (util.parseEnv): 已執行 ({node_version})" in lines
    assert f"python-dotenv: 已執行 ({dotenv_version})" in lines
    assert "A PORTABLE 1" in lines
    assert result.returncode == 0, result.stderr


def test_ascii_io_environment_still_reports_in_utf8(tmp_path):
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()

    result = run_cli(tmp_path, b"A=1\n", overrides={"PYTHONIOENCODING": "ascii"})
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "bash: 已執行 (" in result.stdout
    assert "A PORTABLE 1" in result.stdout.splitlines()

    missing = tmp_path / "缺少.envfile"
    rejected = subprocess.run(
        [sys.executable, "-m", "envparity", str(missing)], cwd=ROOT,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True, encoding="utf-8", timeout=5,
    )
    assert rejected.returncode == 3, rejected.stderr
    assert rejected.stderr.startswith(f"INPUT_REJECTED {missing}: ")
    assert "Traceback" not in rejected.stderr


def test_one_assignment_wins_over_same_key_in_parent(tmp_path):
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()

    result = run_cli(tmp_path, b"A=1\n", overrides={"A": "parent"})

    lines = result.stdout.splitlines()
    for reader in ("bash", "node", "python-dotenv"):
        assert f"  {reader}: '1'" in lines
    assert "A PORTABLE 1" in lines
    assert result.returncode == 0, result.stderr


def test_bash_runs_with_no_search_path_in_private_directory_and_cleans_up():
    require_executable("bash")
    read_bash = getattr(envparity, "read_bash", None)
    assert callable(read_bash), "no bash reader adapter to observe"

    _, values = read_bash("A=1\n", ["A", "PATH", "PWD"])

    search_path = values["PATH"]
    cwd = Path(values["PWD"])
    assert search_path
    for entry in search_path.split(":"):
        path = Path(entry)
        assert path.is_absolute()
        assert not path.exists()
    assert cwd.is_absolute()
    assert cwd.resolve() != Path.cwd().resolve()
    assert not cwd.exists()
    assert values["A"] == "1"
    print(f"bash PATH={search_path}, cwd={cwd}, cwd_exists_after_return={cwd.exists()}")


def test_node_treats_node_options_in_input_as_data(tmp_path):
    node = require_node_parse_env()
    node_version = executable_version([node, "-p", "process.versions.node"])

    result = run_cli(tmp_path, b"NODE_OPTIONS=--require=/nonexistent-envparity-probe\n")

    assert f"node (util.parseEnv): 已執行 ({node_version})" in result.stdout.splitlines()


def test_project_python_minimum_satisfies_pinned_dependencies():
    declaration = ROOT / "pyproject.toml"
    assert declaration.is_file(), "project has no Python version declaration"
    project = tomllib.loads(declaration.read_text(encoding="utf-8"))["project"]
    floor = re.fullmatch(r">=(\d+)\.(\d+)", project["requires-python"])
    assert floor, "project must declare a major.minor Python floor"
    minimum = tuple(map(int, floor.groups()))
    assert minimum >= (3, 11)

    require_python_dotenv()
    for name in ("python-dotenv", "pytest", "hypothesis"):
        requirement = metadata(name)["Requires-Python"]
        floor = re.fullmatch(r">=(\d+)\.(\d+)", requirement)
        assert floor, f"{name} Requires-Python must be a major.minor floor, got {requirement}"
        assert minimum >= tuple(map(int, floor.groups())), f"{name} requires Python {requirement}"
