"""Compare dotenv values across three real readers."""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=[A-Za-z0-9]+")
READER_TIMEOUT = 5

BASH_READER = r"""
printf '%s\0' "$BASH_VERSION"
source ./input.envfile || exit 1
while (( $# )); do
    printf '%s\0' "${!1+x}" "${!1}"
    shift
done
"""

NODE_READER = """
import { readFileSync } from 'node:fs';
import { parseEnv } from 'node:util';
const values = parseEnv(readFileSync(0, 'utf8'));
console.log(JSON.stringify([process.versions.node, values]));
"""

DOTENV_READER = """
import io
import json
import sys
from importlib.metadata import PackageNotFoundError, version

try:
    dotenv_version = version('python-dotenv')
except PackageNotFoundError:
    print('null')
else:
    from dotenv import dotenv_values

    source = sys.stdin.buffer.read().decode('utf-8')
    print(json.dumps([dotenv_version, dotenv_values(stream=io.StringIO(source))]))
"""


def find_executable(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise FileNotFoundError(name)
    return str(Path(executable).absolute())


def run_reader(command, *, text="", cwd=None, env=None) -> bytes:
    result = subprocess.run(
        command,
        input=text.encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=READER_TIMEOUT,
        cwd=cwd,
        env={} if env is None else env,
    )
    return result.stdout


def read_bash(text: str, keys: list[str]) -> tuple[str, dict[str, str]]:
    """Read assignments that the caller has already checked against the subset."""
    bash = find_executable("bash")
    directory = tempfile.TemporaryDirectory(prefix="envparity-")
    try:
        workdir = Path(directory.name).resolve()
        (workdir / "input.envfile").write_bytes(text.encode("utf-8"))
        output = run_reader(
            [bash, "--noprofile", "--norc", "-c", BASH_READER, "envparity", *keys],
            cwd=workdir,
            env={"PATH": str(workdir / "disabled-path")},
        )
    finally:
        directory.cleanup()

    version, *fields, terminator = output.decode("utf-8").split("\0")
    if terminator or len(fields) != 2 * len(keys):
        raise ValueError("invalid bash reader output")
    values = {
        key: value
        for key, is_set, value in zip(keys, fields[::2], fields[1::2], strict=True)
        if is_set == "x"
    }
    return version, values


def read_node(text: str) -> tuple[str, dict[str, str]]:
    node = find_executable("node")
    output = run_reader([node, "--input-type=module", "-e", NODE_READER], text=text)
    version, values = json.loads(output)
    return version, values


def read_python_dotenv(text: str) -> tuple[str, dict[str, str | None]]:
    output = run_reader([sys.executable, "-I", "-c", DOTENV_READER], text=text)
    report = json.loads(output)
    if report is None:
        raise FileNotFoundError("python-dotenv")
    version, values = report
    return version, values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    text = parser.parse_args().file.read_bytes().decode("utf-8")

    assignments = []
    keys = []
    outside_subset = False
    for line in text.removesuffix("\n").split("\n"):
        match = ASSIGNMENT.fullmatch(line)
        if match is None:
            outside_subset = True
        else:
            assignments.append(line + "\n")
            keys.append(match[1])

    readers = (
        ("bash", lambda: read_bash("".join(assignments), keys)),
        ("node", lambda: read_node(text)),
        ("python-dotenv", lambda: read_python_dotenv(text)),
    )
    results = {}
    for name, read in readers:
        label = "node (util.parseEnv)" if name == "node" else name
        try:
            version, values = read()
        except FileNotFoundError:
            print(f"{label}: 未執行 (未安裝)")
        except subprocess.TimeoutExpired:
            print(f"{label}: 失敗 (逾時)")
        except (OSError, subprocess.CalledProcessError, ValueError):
            print(f"{label}: 失敗")
        else:
            print(f"{label}: 已執行 ({version})")
            results[name] = values

    if len(results) != len(readers):
        print("INCOMPLETE")
        return 4

    if outside_subset:
        print("OUTSIDE_SUBSET")
    disagrees = False
    for key in keys:
        values = {result.get(key) for result in results.values()}
        if len(values) == 1 and None not in values:
            print(f"{key} PORTABLE {values.pop()}")
        else:
            print(f"{key} READER_DISAGREES_ON_SUBSET")
            disagrees = True
        for reader, result in results.items():
            value = repr(result[key]) if key in result else "(missing)"
            print(f"  {reader}: {value}")

    return int(outside_subset or disagrees)


if __name__ == "__main__":
    raise SystemExit(main())
