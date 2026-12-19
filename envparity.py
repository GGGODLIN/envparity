"""Compare dotenv values across three real readers."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from codecs import getincrementaldecoder
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, sleep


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
MAX_INPUT_BYTES = 1024 * 1024
MAX_INPUT_LINES = 10_000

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


class ReaderInterrupted(Exception):
    pass


class ReaderVersionMismatch(ValueError):
    pass


_interrupt_signal = None


def note_interrupt(signum, _frame):
    # Defer unwinding so a signal cannot interrupt Popen or group cleanup.
    global _interrupt_signal
    if _interrupt_signal is None:
        _interrupt_signal = signum


def check_interrupted():
    if _interrupt_signal is not None:
        raise ReaderInterrupted(_interrupt_signal)


def reader_has_exited(process):
    # Keep the leader's PID reserved until we have signalled its group.
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def stop_reader_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS reports EPERM for a group containing only exited processes.
        if sys.platform != "darwin" or not reader_has_exited(process):
            raise
    process.wait()

    # The OS reaps orphaned descendants. Bound the wait in case reaping is delayed.
    deadline = monotonic() + 0.5
    while True:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            if sys.platform != "darwin":
                raise
        if monotonic() >= deadline:
            raise OSError("程序群組清理逾時")
        sleep(0.01)


def run_reader(command, *, text="", cwd=None, env=None, timeout=READER_TIMEOUT) -> bytes:
    check_interrupted()
    deadline = monotonic() + timeout
    # A descendant can inherit stdout or stdin past the leader's exit.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        source.write(text.encode("utf-8"))
        source.seek(0)
        with subprocess.Popen(
            command, stdin=source, stdout=output, stderr=subprocess.DEVNULL,
            cwd=cwd, env={} if env is None else env, start_new_session=True,
        ) as process:
            try:
                while True:
                    check_interrupted()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    if reader_has_exited(process):
                        break
                    sleep(min(0.01, remaining))
            finally:
                stop_reader_group(process)
            check_interrupted()
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
        output.seek(0)
        return output.read()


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
    if not version or not version.isprintable() or terminator or len(fields) != 2 * len(keys):
        raise ValueError("invalid bash reader output")
    values = {}
    for key, is_set, value in zip(keys, fields[::2], fields[1::2], strict=True):
        if is_set == "x":
            values[key] = value
        elif is_set or value:
            raise ValueError("invalid bash presence field")
    return version, values


def json_reader_result(report, value_types):
    if not isinstance(report, list) or len(report) != 2:
        raise ValueError("invalid JSON reader output")
    version, values = report
    if not isinstance(version, str) or not version or not version.isprintable():
        raise ValueError("invalid JSON reader version")
    if not isinstance(values, dict) or any(not isinstance(value, value_types) for value in values.values()):
        raise ValueError("invalid JSON reader values")
    return version, values


def read_node(text: str) -> tuple[str, dict[str, str]]:
    node = find_executable("node")
    deadline = monotonic() + READER_TIMEOUT
    release = run_reader([node, "--version"]).decode("utf-8").strip()
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?", release, re.ASCII)
    if match is None:
        raise ValueError("invalid Node release")
    version_number = tuple(map(int, match.groups()[:3]))
    minimum = (21, 7, 0) if version_number[0] == 21 else (20, 12, 0)
    if version_number < minimum or (version_number == minimum and match[4]):
        raise ReaderVersionMismatch(release)

    command = [node, "--input-type=module", "-e", NODE_READER]
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, READER_TIMEOUT)
    output = run_reader(command, text=text, timeout=remaining)
    version, values = json_reader_result(json.loads(output.decode("utf-8")), str)
    if version != release[1:]:
        raise ValueError("inconsistent Node release")
    return version, values


def read_python_dotenv(text: str) -> tuple[str, dict[str, str | None]]:
    output = run_reader([sys.executable, "-I", "-c", DOTENV_READER], text=text)
    report = json.loads(output.decode("utf-8"))
    if report is None:
        raise FileNotFoundError("python-dotenv")
    return json_reader_result(report, (str, type(None)))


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


def escape_text(text: str, quote: str = "") -> str:
    if text.isprintable() and "\\" not in text and (not quote or quote not in text):
        return text

    escaped = []
    for character in text:
        if character in ("\\", quote):
            escaped.append("\\" + character)
        elif character in "\t\r":
            escaped.append(f"\\x{ord(character):02x}")
        elif not character.isprintable():
            escaped.append(repr(character)[1:-1])
        else:
            escaped.append(character)
    return "".join(escaped)


def quote_text(text: str) -> str:
    quote = '"' if "'" in text and '"' not in text else "'"
    return f"{quote}{escape_text(text, quote)}{quote}"


def describe_character(character: str) -> str:
    if character.isascii():
        return quote_text(character)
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
        return ReaderReport("未執行：找不到")
    except ReaderVersionMismatch as error:
        return ReaderReport(f"未執行：版本不符 ({error})")
    except subprocess.TimeoutExpired:
        return ReaderReport("失敗 (逾時)")
    except subprocess.CalledProcessError as error:
        return ReaderReport(f"失敗 (結束碼 {error.returncode})")
    except (ValueError, RecursionError):
        return ReaderReport("失敗 (輸出無法解析)")
    except OSError as error:
        return ReaderReport(f"失敗 ({error.strerror or error})")
    return ReaderReport(f"已執行 ({version})", values)


class InputRejected(ValueError):
    pass


def read_input(path: str) -> bytes:
    content = bytearray()
    # Disable read-ahead so we consume at most one byte beyond the limit.
    with open(path, "rb", buffering=0) as source:
        while len(content) <= MAX_INPUT_BYTES:
            chunk = source.read(MAX_INPUT_BYTES + 1 - len(content))
            if not chunk:
                return bytes(content)
            content.extend(chunk)
        size = os.fstat(source.fileno()).st_size

    prefix = decode_input(bytes(content), prefix_size=MAX_INPUT_BYTES)
    raise input_position_error(
        prefix, MAX_INPUT_BYTES, f"file size {size:,} bytes exceeds limit {MAX_INPUT_BYTES:,} bytes",
    )


def input_position_error(prefix: str, offset: int, reason: str) -> InputRejected:
    line = prefix.count("\n") + 1
    column = len(prefix.rpartition("\n")[2]) + 1
    return InputRejected(f"{reason} at line {line}, column {column}, byte offset {offset} (0-based)")


def decode_input(content: bytes, *, prefix_size: int | None = None) -> str:
    end = len(content) if prefix_size is None else prefix_size
    # The first excess byte is lookahead for a CR at the end of the prefix.
    forbidden = re.search(rb"\x00|\r(?!\n)", content)
    if forbidden and forbidden.start() >= end:
        forbidden = None
    if forbidden:
        end = forbidden.start()

    # Decode before the forbidden byte to detect earlier errors. An incomplete
    # sequence at the size boundary can belong to a character beyond that boundary.
    final = prefix_size is None or forbidden is not None
    try:
        text = getincrementaldecoder("utf-8")().decode(content[:end], final=final)
    except UnicodeDecodeError as error:
        prefix = content[:error.start].decode("utf-8")
        raise input_position_error(prefix, error.start, "invalid UTF-8") from None
    if forbidden:
        reason = "NUL byte" if forbidden[0] == b"\0" else "isolated CR (expected LF after CR)"
        raise input_position_error(text, end, reason)
    return text


def check(content: bytes, *, readers=None) -> CheckReport:
    text = decode_input(content)
    parts = text.split("\n")
    line_count = len(parts) if parts[-1] else len(parts) - 1
    if line_count > MAX_INPUT_LINES:
        start = sum(len(line) + 1 for line in parts[:MAX_INPUT_LINES])
        offset = len(text[:start].encode("utf-8"))
        raise InputRejected(
            f"{line_count:,} lines (limit {MAX_INPUT_LINES:,} lines), "
            f"line {MAX_INPUT_LINES + 1}, column 1, byte offset {offset} (0-based)"
        )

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

    if readers is None:
        readers = [
            ("bash", lambda: read_bash("".join(assignments), keys)),
            ("node", lambda: read_node(text)),
            ("python-dotenv", lambda: read_python_dotenv(text)),
        ]
    reader_reports = {name: collect_reader(read) for name, read in readers}
    reader_values = [reader.values for reader in reader_reports.values() if reader.values is not None]
    if len(reader_values) != len(reader_reports):
        return CheckReport(lines, reader_reports, 4)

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
    return CheckReport(lines, reader_reports, int(any(row.status != "PORTABLE" for row in lines)))


def display_value(key: str | None, reader: ReaderReport) -> str:
    values = reader.values
    if values is None:
        return escape_text(reader.status)
    if key is None:
        return "(no key)"
    if key not in values:
        return "(missing)"
    value = values[key]
    if value is None:
        return "(no value)"
    return quote_text(value)


def print_line(row: LineReport, readers: dict[str, ReaderReport]) -> None:
    if row.diagnostics:
        first, *additional = row.diagnostics
        reason = first.reason
        for issue in additional:
            reason += f" / {issue.reason} (column {issue.column})"
        key = f" {escape_text(row.key)}" if row.key else ""
        print(f"line {row.number}, column {first.column} {row.status}{key}: {reason}")
        print(f"  bash: 未執行：子集外（{reason}）")
    else:
        status = "符合子集，未經全部讀取端確認" if row.status == "SUBSET_UNCONFIRMED" else row.status
        if row.key is None:
            print(f"line {row.number} {status}")
            return
        print(f"line {row.number}")
        suffix = ""
        if row.value is not None:
            suffix = f" {escape_text(row.value)}"
        elif row.status == "READER_DISAGREES_ON_SUBSET":
            suffix = "（讀值或鍵的存在狀態不同，可能受多行引號值影響）"
        print(f"{escape_text(row.key)} {status}{suffix}")
        print(f"  bash: {display_value(row.key, readers['bash'])}")
    for name in ("node", "python-dotenv"):
        print(f"  {name}: {display_value(row.key, readers[name])}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    path = parser.parse_args().file
    try:
        report = check(read_input(path))
    except (InputRejected, OSError) as error:
        reason = error.strerror if isinstance(error, OSError) else str(error)
        print(f"INPUT_REJECTED {escape_text(path)}: {escape_text(reason)}", file=sys.stderr)
        return 3

    for name, reader in report.readers.items():
        label = "node (util.parseEnv)" if name == "node" else name
        print(f"{label}: {escape_text(reader.status)}")
    if report.exit_code == 4:
        print("INCOMPLETE")
    if not report.lines:
        print("沒有任何鍵")
    else:
        for row in report.lines:
            print_line(row, report.readers)
    return report.exit_code


if __name__ == "__main__":
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, note_interrupt)
    try:
        exit_code = main()
        check_interrupted()
    except ReaderInterrupted as error:
        signum = signal.Signals(error.args[0])
        print(f"INCOMPLETE: 收到 {signum.name}", file=sys.stderr)
        exit_code = 128 + signum
    raise SystemExit(exit_code)
