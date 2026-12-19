import shutil
import subprocess
from importlib.metadata import PackageNotFoundError, version

import pytest

from test_reader_probe import (
    NODE_REQUIREMENT, executable_version, node_supports_parse_env,
    require_executable, require_node_parse_env, require_python_dotenv,
)


@pytest.fixture
def real_readers():
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_sep("-", "Reader versions")
    commands = {
        "bash": ["--noprofile", "--norc", "-c", 'printf "%s" "$BASH_VERSION"'],
        "node": ["--version"],
    }
    for name, args in commands.items():
        executable = shutil.which(name)
        if executable is None:
            release = "未安裝"
        else:
            try:
                release = executable_version([executable, *args])
            except (OSError, subprocess.SubprocessError, UnicodeError):
                release = "無法取得版本"
            else:
                if name == "node" and not node_supports_parse_env(release):
                    release = f"{release or '<empty version>'} (unsupported: {NODE_REQUIREMENT})"
        terminalreporter.write_line(f"{name}: {release}")

    try:
        release = version("python-dotenv")
    except PackageNotFoundError:
        release = "未安裝"
    terminalreporter.write_line(f"python-dotenv: {release}")
