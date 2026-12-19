"""Compare dotenv values across three real readers."""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path


KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXPORT = re.compile(r"export[ \t]+")
# Measured by calibrate_characters.py and recorded in safe-characters.json.
SAFE_VALUE_CHARACTERS = frozenset(
    "!%*+,-./0123456789:=?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[]^_abcdefghijklmnopqrstuvwxyz{}"
)
# Union of Bash 3.2 man bash (Shell Variables) and GNU Bash 5.x §§5.1–5.2:
# https://www.gnu.org/software/bash/manual/html_node/Shell-Variables.html
SHELL_SPECIAL_NAMES = frozenset("""
    BASH BASHOPTS BASHPID BASH_ALIASES BASH_ARGC BASH_ARGV BASH_ARGV0
    BASH_CMDS BASH_COMMAND BASH_COMPAT BASH_ENV BASH_EXECUTION_STRING
    BASH_LINENO BASH_LOADABLES_PATH BASH_MONOSECONDS BASH_REMATCH BASH_SOURCE
    BASH_SUBSHELL BASH_TRAPSIG BASH_VERSINFO BASH_VERSION BASH_XTRACEFD
    CDPATH CHILD_MAX COLUMNS COMPREPLY COMP_CWORD COMP_KEY COMP_LINE
    COMP_POINT COMP_TYPE COMP_WORDBREAKS COMP_WORDS COPROC DIRSTACK EMACS ENV
    EPOCHREALTIME EPOCHSECONDS EUID EXECIGNORE FCEDIT FIGNORE FUNCNAME
    FUNCNEST GLOBIGNORE GLOBSORT GROUPS HISTCMD HISTCONTROL HISTFILE
    HISTFILESIZE HISTIGNORE HISTSIZE HISTTIMEFORMAT HOME HOSTFILE HOSTNAME
    HOSTTYPE IFS IGNOREEOF INPUTRC INSIDE_EMACS LANG LC_ALL LC_COLLATE
    LC_CTYPE LC_MESSAGES LC_NUMERIC LC_TIME LINENO LINES MACHTYPE MAIL
    MAILCHECK MAILPATH MAPFILE OLDPWD OPTARG OPTERR OPTIND OSTYPE PATH
    PIPESTATUS POSIXLY_CORRECT PPID PROMPT_COMMAND PROMPT_DIRTRIM PS0 PS1 PS2
    PS3 PS4 PWD RANDOM READLINE_ARGUMENT READLINE_LINE READLINE_MARK
    READLINE_POINT REPLY SECONDS SHELL SHELLOPTS SHLVL SRANDOM TIMEFORMAT
    TMOUT TMPDIR UID _ auto_resume histchars
""".split())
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


@dataclass(frozen=True)
class Diagnostic:
    column: int
    reason: str


@dataclass(frozen=True)
class LineReport:
    number: int
    key: str | None = None
    key_column: int = 1
    diagnostics: tuple[Diagnostic, ...] = ()
    status: str = "SUBSET_UNCONFIRMED"
    value: str | None = None


@dataclass(frozen=True)
class ReaderReport:
    status: str
    values: dict[str, str | None] | None = None


@dataclass(frozen=True)
class CheckReport:
    lines: list[LineReport]
    readers: dict[str, ReaderReport]
    exit_code: int


def describe_character(character: str) -> str:
    if character.isascii():
        return ascii(character)
    code = ord(character)
    escape = f"\\u{code:04X}" if code <= 0xFFFF else f"\\U{code:08X}"
    return f"'{escape}' (U+{code:04X})"


def assignment_issue(raw_key: str, separator: str, value: str) -> Diagnostic | None:
    if EXPORT.match(raw_key):
        return Diagnostic(1, "EXPORT_PREFIX")
    if not raw_key.strip(" \t"):
        if separator:
            return Diagnostic(1, "EMPTY_KEY")
        return Diagnostic(1, f"INVALID_KEY_CHARACTER {describe_character(raw_key[0])}")

    match = KEY.match(raw_key)
    end = match.end() if match else 0
    if end < len(raw_key):
        if end and separator and not raw_key[end:].strip(" \t"):
            return Diagnostic(end + 1, "WHITESPACE_BEFORE_EQUALS")
        return Diagnostic(end + 1, f"INVALID_KEY_CHARACTER {describe_character(raw_key[end])}")
    if not separator:
        return Diagnostic(end + 1, "MISSING_EQUALS")
    if raw_key in SHELL_SPECIAL_NAMES:
        return Diagnostic(1, "SHELL_SPECIAL_NAME")
    # Node util.parseEnv omits this key even for an otherwise literal assignment.
    if raw_key == "__proto__":
        return Diagnostic(1, "NODE_SPECIAL_NAME")

    value_column = end + 2
    if value.startswith((" ", "\t")):
        return Diagnostic(value_column, "WHITESPACE_AFTER_EQUALS")
    for column, character in enumerate(value, value_column):
        if character in "\"'":
            return Diagnostic(column, "QUOTED_VALUE")
        if character not in SAFE_VALUE_CHARACTERS:
            return Diagnostic(column, f"UNSAFE_VALUE_CHARACTER {describe_character(character)}")
    return None


def classify_line(number: int, line: str, has_lf: bool) -> LineReport:
    crlf = has_lf and line.endswith("\r")
    content = line[:-1] if crlf else line
    issue = Diagnostic(len(line), "CRLF") if crlf else None
    if not content or content.startswith("#"):
        if issue:
            return LineReport(number, diagnostics=(issue,), status="OUTSIDE_SUBSET")
        return LineReport(number)

    raw_key, separator, value = content.partition("=")
    # Recover the spelling used by the data readers without admitting the line to bash.
    key = raw_key.lstrip(" \t")
    key_column = len(raw_key) - len(key) + 1
    export = EXPORT.match(key)
    if export:
        key_column += export.end()
        key = key[export.end():]
    key = key.rstrip(" \t")
    if not key or key.startswith("#") or (not separator and not KEY.fullmatch(key)):
        key = None

    issue = issue or assignment_issue(raw_key, separator, value)
    if issue:
        return LineReport(number, key, key_column, (issue,), "OUTSIDE_SUBSET")
    return LineReport(number, key, key_column)


def collect_reader(read) -> ReaderReport:
    try:
        version, values = read()
    except FileNotFoundError:
        return ReaderReport("未執行 (未安裝)")
    except subprocess.TimeoutExpired:
        return ReaderReport("失敗 (逾時)")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return ReaderReport("失敗")
    return ReaderReport(f"已執行 ({version})", values)


def check(content: bytes) -> CheckReport:
    text = content.decode("utf-8")
    parts = text.split("\n")
    lines = [classify_line(number, line, True) for number, line in enumerate(parts[:-1], 1)]
    if parts[-1]:
        lines.append(classify_line(len(parts), parts[-1], False))

    counts = Counter(
        row.key for row in lines
        if row.key is not None and "=" in parts[row.number - 1]
    )
    assignments = []
    keys = []
    for index, row in enumerate(lines):
        if counts[row.key] > 1 and "=" in parts[index]:
            duplicate = Diagnostic(row.key_column, "DUPLICATE_KEY")
            lines[index] = replace(
                row, diagnostics=(duplicate, *row.diagnostics), status="OUTSIDE_SUBSET",
            )
        elif row.key is not None and not row.diagnostics:
            assignments.append(parts[index] + "\n")
            keys.append(row.key)

    readers = {
        "bash": collect_reader(lambda: read_bash("".join(assignments), keys)),
        "node": collect_reader(lambda: read_node(text)),
        "python-dotenv": collect_reader(lambda: read_python_dotenv(text)),
    }
    reader_values = [reader.values for reader in readers.values() if reader.values is not None]
    if len(reader_values) != len(readers):
        return CheckReport(lines, readers, 4)

    for index, row in enumerate(lines):
        if row.diagnostics:
            continue
        if row.key is None:
            lines[index] = replace(row, status="PORTABLE")
            continue
        values = {values.get(row.key) for values in reader_values}
        if len(values) == 1 and None not in values:
            lines[index] = replace(row, status="PORTABLE", value=values.pop())
        else:
            lines[index] = replace(row, status="READER_DISAGREES_ON_SUBSET")
    return CheckReport(lines, readers, int(any(row.status != "PORTABLE" for row in lines)))


def display_value(key: str | None, values: dict[str, str | None]) -> str:
    if key is None:
        return "(no key)"
    if key not in values:
        return "(missing)"
    if values[key] is None:
        return "(no value)"
    return repr(values[key])


def print_line(row: LineReport, readers: dict[str, ReaderReport]) -> None:
    if row.diagnostics:
        first, *additional = row.diagnostics
        reason = first.reason
        for issue in additional:
            reason += f" / {issue.reason} (column {issue.column})"
        key = f" {ascii(row.key)[1:-1]}" if row.key else ""
        print(f"line {row.number}, column {first.column} {row.status}{key}: {reason}")
        print(f"  bash: 未執行：子集外（{reason}）")
    else:
        if row.key is None:
            print(f"line {row.number} {row.status}")
            return
        print(f"line {row.number}")
        suffix = f" {row.value}" if row.status == "PORTABLE" else ""
        print(f"{row.key} {row.status}{suffix}")
        print(f"  bash: {display_value(row.key, readers['bash'].values)}")
    for name in ("node", "python-dotenv"):
        print(f"  {name}: {display_value(row.key, readers[name].values)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    report = check(parser.parse_args().file.read_bytes())
    for name, reader in report.readers.items():
        label = "node (util.parseEnv)" if name == "node" else name
        print(f"{label}: {reader.status}")
    if report.exit_code == 4:
        print("INCOMPLETE")
    else:
        for row in report.lines:
            print_line(row, report.readers)
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
