"""Compare dotenv values across three real readers."""

import argparse
import errno
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from codecs import getincrementaldecoder
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, sleep
from types import FrameType
from typing import TypeAlias, cast


KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXPORT = re.compile(r"export[ \t]+")
# Unicode DerivedCoreProperties.txt: Default_Ignorable_Code_Point.
DEFAULT_IGNORABLE = re.compile(
    r"[\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
    r"\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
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
while IFS= read -r -d '' REPLY; do
    printf '%s\0' "${!REPLY+x}" "${!REPLY}"
done < ./keys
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


ReaderValues: TypeAlias = Mapping[str, str | None]
Reader: TypeAlias = Callable[[], tuple[str, ReaderValues]]

_interrupt_signal: int | None = None


def note_interrupt(signum: int, _frame: FrameType | None) -> None:
    # Defer unwinding so a signal cannot interrupt Popen or group cleanup.
    global _interrupt_signal
    if _interrupt_signal is None:
        _interrupt_signal = signum


def check_interrupted() -> None:
    if _interrupt_signal is not None:
        raise ReaderInterrupted(_interrupt_signal)


def reader_has_exited(process: subprocess.Popen[bytes]) -> bool:
    # Keep the leader's PID reserved until we have signalled its group.
    status = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    # macOS can report a stopped child even with WEXITED.
    return status is not None and status.si_code in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED)


def stop_reader_group(process: subprocess.Popen[bytes]) -> None:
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
            raise OSError("reader process group cleanup timed out")
        sleep(0.01)


@dataclass
class _ReaderBudget:
    timeout: float = READER_TIMEOUT
    deadline: float | None = None

    def start(self) -> float:
        if self.deadline is None:
            self.deadline = monotonic() + self.timeout
        return self.deadline


def run_reader(
    command: Sequence[str], *, text: str = "", cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None, budget: _ReaderBudget | None = None,
) -> bytes:
    check_interrupted()
    if budget is None:
        budget = _ReaderBudget()
    # A descendant can inherit stdout or stdin past the leader's exit.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        source.write(text.encode("utf-8"))
        source.seek(0)
        check_interrupted()
        deadline = budget.start()
        if monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, budget.timeout)
        with subprocess.Popen(
            command, stdin=source, stdout=output, stderr=subprocess.DEVNULL,
            cwd=cwd, env={} if env is None else env, start_new_session=True,
        ) as process:
            try:
                while True:
                    check_interrupted()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, budget.timeout)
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
        (workdir / "keys").write_bytes(b"".join(key.encode("utf-8") + b"\0" for key in keys))
        output = run_reader(
            [bash, "--noprofile", "--norc", "-c", BASH_READER, "envparity"],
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


def json_reader_result(
    report: object, value_types: type | tuple[type, ...],
) -> tuple[str, dict[str, str | None]]:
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
    budget = _ReaderBudget()
    release = run_reader([node, "--version"], budget=budget).decode("utf-8").strip()
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?", release, re.ASCII)
    if match is None:
        raise ValueError("invalid Node release")
    version_number = tuple(map(int, match.groups()[:3]))
    minimum = (21, 7, 0) if version_number[0] == 21 else (20, 12, 0)
    if version_number < minimum or match[4]:
        raise ReaderVersionMismatch(release)

    command = [node, "--input-type=module", "-e", NODE_READER]
    output = run_reader(command, text=text, budget=budget)
    version, values = json_reader_result(json.loads(output.decode("utf-8")), str)
    if version != release[1:]:
        raise ValueError("inconsistent Node release")
    return version, cast(dict[str, str], values)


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
    byte_offset: int = 0

    @property
    def position_column(self) -> int:
        return self.diagnostics[0].column if self.diagnostics else self.key_column


@dataclass(frozen=True)
class ReaderReport:
    status: str
    values: ReaderValues | None = None


@dataclass(frozen=True)
class CheckReport:
    lines: list[LineReport]
    readers: dict[str, ReaderReport]
    exit_code: int
    unmatched_keys: dict[str, dict[str, str | None]]


def escape_text(text: str, quote: str = "") -> str:
    if (text.isprintable() and "\\" not in text and (not quote or quote not in text)
            and not DEFAULT_IGNORABLE.search(text)):
        return text

    escaped = []
    for character in text:
        if character in ("\\", quote):
            escaped.append("\\" + character)
        elif not character.isprintable() or DEFAULT_IGNORABLE.fullmatch(character):
            code = ord(character)
            if code <= 0xFF:
                escaped.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                escaped.append(f"\\u{code:04x}")
            else:
                escaped.append(f"\\U{code:08x}")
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
    if code <= 0xFF and not character.isprintable():
        return f"{quote_text(character)} (U+{code:04X})"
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
    # Node versions differ in how util.parseEnv handles this special property.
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
        diagnostics = (issue,) if issue else ()
        equals = content.find("=")
        if equals >= 0:
            diagnostics += (Diagnostic(equals + 1, "COMMENT_WITH_EQUALS"),)
        if diagnostics:
            return LineReport(number, diagnostics=diagnostics, status="OUTSIDE_SUBSET")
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


def collect_reader(read: Reader) -> ReaderReport:
    check_interrupted()
    try:
        version, values = read()
    except FileNotFoundError:
        return ReaderReport("not run: not found")
    except ReaderVersionMismatch as error:
        return ReaderReport(f"not run: unsupported version ({error})")
    except subprocess.TimeoutExpired:
        return ReaderReport("failed (timeout)")
    except subprocess.CalledProcessError as error:
        return ReaderReport(f"failed (exit code {error.returncode})")
    except (ValueError, RecursionError):
        return ReaderReport("failed (unparseable output)")
    except OSError as error:
        return ReaderReport(f"failed ({error.strerror or error})")
    return ReaderReport(f"ran ({version})", values)


class InputRejected(ValueError):
    pass


def _open_input(path: str) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        # A Unix-domain socket can fail to open before there is a descriptor to inspect.
        try:
            mode = os.stat(path).st_mode
        except OSError:
            raise error from None
        if not stat.S_ISREG(mode):
            raise InputRejected(f"not a regular file ({error.strerror})") from None
        raise


def read_input(path: str) -> bytes:
    content = bytearray()
    descriptor = _open_input(path)
    try:
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode):
            reason = f" ({os.strerror(errno.EISDIR)})" if stat.S_ISDIR(mode) else ""
            raise InputRejected(f"not a regular file{reason}")
        # Read from the verified descriptor and consume at most one byte beyond the limit.
        while len(content) <= MAX_INPUT_BYTES:
            chunk = os.read(descriptor, MAX_INPUT_BYTES + 1 - len(content))
            if not chunk:
                return bytes(content)
            content.extend(chunk)
        size = os.fstat(descriptor).st_size
    finally:
        os.close(descriptor)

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


def _split_input(text: str) -> list[str]:
    parts = text.split("\n")
    line_count = len(parts) if parts[-1] else len(parts) - 1
    if line_count > MAX_INPUT_LINES:
        start = sum(len(line) + 1 for line in parts[:MAX_INPUT_LINES])
        offset = len(text[:start].encode("utf-8"))
        raise InputRejected(
            f"{line_count:,} lines (limit {MAX_INPUT_LINES:,} lines), "
            f"line {MAX_INPUT_LINES + 1}, column 1, byte offset {offset} (0-based)"
        )
    return parts


def _classify_lines(parts: list[str]) -> list[LineReport]:
    lines = [classify_line(number, line, True) for number, line in enumerate(parts[:-1], 1)]
    if parts[-1]:
        lines.append(classify_line(len(parts), parts[-1], False))

    counts = Counter(row.key for row in lines if row.key is not None)
    line_offset = 0
    for index, row in enumerate(lines):
        if row.key is not None and counts[row.key] > 1:
            duplicate = Diagnostic(row.key_column, "DUPLICATE_KEY")
            row = replace(row, diagnostics=(duplicate, *row.diagnostics), status="OUTSIDE_SUBSET")
        line = parts[index]
        prefix_size = len(line[:row.position_column - 1].encode("utf-8"))
        lines[index] = replace(row, byte_offset=line_offset + prefix_size)
        line_offset += len(line.encode("utf-8")) + 1
    return lines


def _read_all(text: str, parts: list[str], lines: list[LineReport]) -> dict[str, ReaderReport]:
    assignments = []
    keys = []
    for row in lines:
        if row.key is not None and not row.diagnostics:
            assignments.append(parts[row.number - 1] + "\n")
            keys.append(row.key)
    bash_source = "".join(assignments)
    return _collect_readers([
        ("bash", lambda: read_bash(bash_source, keys)),
        ("node", lambda: read_node(text)),
        ("python-dotenv", lambda: read_python_dotenv(text)),
    ])


def _collect_readers(readers: Iterable[tuple[str, Reader]]) -> dict[str, ReaderReport]:
    # Join every worker on interruption so its reader group and files are reclaimed.
    with ThreadPoolExecutor(max_workers=3) as executor:
        pending = [(name, executor.submit(collect_reader, read)) for name, read in readers]
        return {name: result.result() for name, result in pending}


def _compare_readers(lines: list[LineReport], reader_reports: dict[str, ReaderReport]) -> CheckReport:
    reader_values = [reader.values for reader in reader_reports.values() if reader.values is not None]
    unmatched_keys = _unmatched_reader_keys(lines, reader_reports)
    if len(reader_values) != len(reader_reports):
        return CheckReport(lines, reader_reports, 4, unmatched_keys)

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
    has_differences = bool(unmatched_keys) or any(row.status != "PORTABLE" for row in lines)
    return CheckReport(lines, reader_reports, int(has_differences), unmatched_keys)


def _unmatched_reader_keys(
    lines: list[LineReport], readers: dict[str, ReaderReport],
) -> dict[str, dict[str, str | None]]:
    line_keys = {row.key for row in lines if row.key is not None}
    unmatched = {}
    for name, reader in readers.items():
        if reader.values is not None:
            extras = {key: reader.values[key] for key in sorted(reader.values.keys() - line_keys)}
            if extras:
                unmatched[name] = extras
    return unmatched


def check(content: bytes, *, readers: Iterable[tuple[str, Reader]] | None = None) -> CheckReport:
    text = decode_input(content)
    parts = _split_input(text)
    lines = _classify_lines(parts)
    if readers is None:
        reader_reports = _read_all(text, parts, lines)
    else:
        reader_reports = _collect_readers(readers)
    return _compare_readers(lines, reader_reports)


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
    position = f"line {row.number}"
    if row.diagnostics or row.status == "READER_DISAGREES_ON_SUBSET":
        position += f", column {row.position_column}, byte offset {row.byte_offset} (0-based)"
    if row.diagnostics:
        first, *additional = row.diagnostics
        reason = first.reason
        for issue in additional:
            reason += f" / {issue.reason} (column {issue.column})"
        key = f" {escape_text(row.key)}" if row.key else ""
        print(f"{position} {row.status}{key}: {reason}")
        print(f"  bash: not run: outside subset ({reason})")
    else:
        status = "in subset, not confirmed by every reader" if row.status == "SUBSET_UNCONFIRMED" else row.status
        if row.key is None:
            print(f"{position} {status}")
            return
        print(position)
        suffix = f" {escape_text(row.value)}" if row.value is not None else ""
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
        print(f"INPUT_REJECTED {path}: {escape_text(reason)}", file=sys.stderr)
        return 3

    for name, reader in report.readers.items():
        label = "node (util.parseEnv)" if name == "node" else name
        print(f"{label}: {escape_text(reader.status)}")
    if report.exit_code == 4:
        print("INCOMPLETE")
    if not report.lines:
        print("no keys")
    else:
        for row in report.lines:
            print_line(row, report.readers)
    if report.unmatched_keys:
        print("Reader keys not matched to a line")
        for name, keys in report.unmatched_keys.items():
            for key, value in keys.items():
                rendered = "(no value)" if value is None else quote_text(value)
                print(f"  {name}: {quote_text(key)} = {rendered}")
    return report.exit_code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, note_interrupt)
    try:
        exit_code = main()
        check_interrupted()
    except ReaderInterrupted as error:
        signum = signal.Signals(error.args[0])
        print(f"INCOMPLETE: received {signum.name}", file=sys.stderr)
        exit_code = 128 + signum
    raise SystemExit(exit_code)
