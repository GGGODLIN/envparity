import errno
import os
import socket
import subprocess
import sys
from time import perf_counter

import pytest

from test_reader_probe import ROOT, require_executable, require_node_parse_env, require_python_dotenv


@pytest.fixture
def observe_cli(tmp_path):
    # Observe launch attempts at the CLI process boundary, including readers off PATH.
    (tmp_path / "sitecustomize.py").write_text(
        """
import os
import sys

trace_path = os.environ['ENVPARITY_TEST_TRACE']

def trace_launch(event, args):
    if event == 'subprocess.Popen':
        name = os.path.basename(args[0])
        if name == 'node' and args[1][1:] == ['--version']:
            name = 'node --version'
        with open(trace_path, 'a', encoding='utf-8') as trace:
            trace.write(name + '\\n')

sys.addaudithook(trace_launch)
""",
        encoding="utf-8",
    )
    trace = tmp_path / "reader-launches"

    def run(*args, timeout=20):
        trace.write_text("", encoding="utf-8")
        start = perf_counter()
        result = subprocess.run(
            [sys.executable, "-m", "envparity", *map(str, args)],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(tmp_path), "ENVPARITY_TEST_TRACE": str(trace)},
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
        elapsed = perf_counter() - start
        return result, trace.read_text(encoding="utf-8").splitlines(), elapsed

    return run


@pytest.fixture
def real_readers():
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()


def assert_rejected(observation, *details):
    result, launches, elapsed = observation
    output = result.stdout + result.stderr
    assert result.returncode == 3, f"exit={result.returncode}, launches={launches}, output={output[:500]!r}"
    assert "INPUT_REJECTED" in output
    for detail in details:
        assert detail in output
    assert "Traceback" not in output
    assert not launches
    print(f"exit={result.returncode} launches={launches} elapsed={elapsed:.6f}s\n{output.rstrip()}")


def assert_readers_ran(result):
    assert result.returncode == 0, (result.stdout.splitlines()[:4], result.stderr)
    header = result.stdout.splitlines()[:3]
    assert header[0].startswith("bash: ran (")
    assert header[1].startswith("node (util.parseEnv): ran (")
    assert header[2].startswith("python-dotenv: ran (")


@pytest.mark.usefixtures("real_readers")
def test_reader_launch_audit_sees_three_readers_for_legal_input(tmp_path, observe_cli):
    path = tmp_path / "legal.envfile"
    path.write_bytes(b"A=1\n")

    result, launches, _ = observe_cli(path)

    assert_readers_ran(result)
    assert "A PORTABLE 1" in result.stdout.splitlines()
    assert sorted(launches) == sorted(["bash", "node --version", "node", os.path.basename(sys.executable)])
    print(f"legal control exit={result.returncode} launches={launches}")


@pytest.mark.parametrize(
    "payload, reason",
    [
        pytest.param(b"\xff\xfe", "invalid UTF-8", id="invalid-utf8"),
        pytest.param(b"\0x", "NUL", id="nul"),
        pytest.param(b"\rx", "isolated CR", id="isolated-cr"),
        pytest.param(b"\r", "isolated CR", id="trailing-cr"),
    ],
)
def test_invalid_bytes_are_rejected_at_their_first_offset(tmp_path, observe_cli, payload, reason):
    path = tmp_path / "invalid.envfile"
    path.write_bytes(b"A=1\r\n#\xc3\xa9" + payload)

    assert_rejected(observe_cli(path), reason, "line 2", "column 3", "byte offset 8", "0-based")


@pytest.mark.usefixtures("real_readers")
def test_one_mib_is_accepted(tmp_path, observe_cli):
    limit = 1_048_576
    path = tmp_path / "exact-size.envfile"
    source = b"".join(f"K{index:05d}=".encode() + b"x" * 8184 + b"\n" for index in range(128))
    assert len(source) == limit
    path.write_bytes(source)

    result, _, _ = observe_cli(path)

    assert_readers_ran(result)
    assert result.stdout.count(" PORTABLE ") == 128
    assert f"K00127 PORTABLE {'x' * 8184}" in result.stdout.splitlines()


def test_one_byte_over_limit_reports_actual_size_and_location(tmp_path, observe_cli):
    path = tmp_path / "one-byte-over.envfile"
    source = b"".join(f"K{index:05d}=".encode() + b"x" * 504 + b"\n" for index in range(2048))
    path.write_bytes(source[:-1] + b"x\n")

    assert_rejected(
        observe_cli(path), "1,048,577 bytes", "limit 1,048,576 bytes",
        "line 2048, column 513, byte offset 1048576 (0-based)",
    )


@pytest.mark.parametrize(
    "payload, reason",
    [(b"\xff\0", "invalid UTF-8"), (b"\0\xff", "NUL byte"), (b"\r\xff", "isolated CR")],
    ids=["invalid-utf8", "nul", "isolated-cr"],
)
def test_oversized_file_reports_an_earlier_byte_error(tmp_path, observe_cli, payload, reason):
    path = tmp_path / "invalid-and-oversized.envfile"
    path.write_bytes(b"A=1\r\n#\xc3\xa9" + payload + b"x" * 1_048_576)

    assert_rejected(observe_cli(path), reason, "line 2, column 3, byte offset 8 (0-based)")


@pytest.mark.parametrize(
    "ending, column",
    [(b"\r\n", 1_048_576), ("€".encode(), 1_048_575)],
    ids=["split-crlf", "split-utf8"],
)
def test_oversized_prefix_uses_character_columns_at_split_sequences(tmp_path, observe_cli, ending, column):
    path = tmp_path / "split-at-limit.envfile"
    path.write_bytes(b"#\xc3\xa9" + b"x" * 1_048_572 + ending)

    assert_rejected(
        observe_cli(path), "limit 1,048,576 bytes",
        f"line 1, column {column}, byte offset 1048576 (0-based)",
    )


@pytest.mark.usefixtures("real_readers")
def test_ten_thousand_lines_are_accepted_and_one_more_is_rejected(tmp_path, observe_cli):
    path = tmp_path / "exact-lines.envfile"
    source = b"".join(f"K{index:05d}=x\n".encode() for index in range(10_000))
    path.write_bytes(source)

    result, _, _ = observe_cli(path)

    assert_readers_ran(result)
    assert result.stdout.count(" PORTABLE ") == 10_000
    assert "line 10000\nK09999 PORTABLE x\n" in result.stdout

    path = tmp_path / "one-line-over.envfile"
    path.write_bytes(source + b"K10000=x")
    assert_rejected(
        observe_cli(path), "10,001 lines", "limit 10,000 lines", "line 10001", "column 1", "byte offset 90000",
    )


def test_100_mib_is_rejected_in_under_one_second(tmp_path, observe_cli):
    path = tmp_path / "100-mib.envfile"
    with path.open("wb") as stream:
        # Match the first 1 MiB plus one byte of the replay without writing the rest.
        stream.write(b"A=" + b"x" * 1_048_575)
        stream.truncate(100 * 1024 * 1024)

    observation = observe_cli(path)

    assert_rejected(
        observation, "104,857,600 bytes", "limit 1,048,576 bytes",
        "line 1, column 1048577, byte offset 1048576 (0-based)",
    )
    assert observation[2] < 1, f"100 MiB rejection took {observation[2]:.6f}s"


@pytest.mark.parametrize(
    "kind, code",
    [("missing", errno.ENOENT), ("directory", errno.EISDIR), ("unreadable", errno.EACCES)],
)
def test_file_errors_report_the_path_and_system_reason(tmp_path, observe_cli, kind, code):
    path = tmp_path / kind
    if kind == "directory":
        path.mkdir()
    elif kind == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root can read files with mode 000")
        path.write_bytes(b"A=1\n")
        path.chmod(0)

    assert_rejected(observe_cli(path), str(path), os.strerror(code))


def test_fifo_without_a_writer_is_rejected_without_starting_readers(tmp_path, observe_cli):
    path = tmp_path / "fifo"
    os.mkfifo(path)
    try:
        observation = observe_cli(path, timeout=1)
    finally:
        path.unlink()
    assert_rejected(observation, str(path), "not a regular file")


def test_device_is_rejected_without_starting_readers(observe_cli):
    assert_rejected(observe_cli(os.devnull, timeout=1), os.devnull, "not a regular file")


def test_socket_is_rejected_without_starting_readers(tmp_path, observe_cli):
    with socket.socket(socket.AF_UNIX) as listener:
        # Use a relative socket name to stay within the Unix-domain pathname limit.
        previous = os.getcwd()
        os.chdir(tmp_path)
        try:
            listener.bind("socket")
        finally:
            os.chdir(previous)
        path = tmp_path / "socket"
        assert_rejected(observe_cli(path, timeout=1), str(path), "not a regular file")


@pytest.mark.parametrize("args", [(), ("first", "second")], ids=["missing", "extra"])
def test_wrong_argument_count_prints_usage(observe_cli, args):
    result, launches, _ = observe_cli(*args)
    assert result.returncode == 2
    assert result.stderr.startswith("usage: ")
    assert "Traceback" not in result.stderr
    assert not launches
    print(f"exit={result.returncode} launches={launches}\n{result.stderr.rstrip()}")


@pytest.mark.usefixtures("real_readers")
def test_empty_file_reports_no_keys_after_three_successful_reads(tmp_path, observe_cli):
    path = tmp_path / "empty.envfile"
    path.write_bytes(b"")

    result, _, _ = observe_cli(path)

    assert_readers_ran(result)
    assert result.stdout.splitlines()[3:] == ["no keys"]
    print(f"empty file exit={result.returncode}\n{result.stdout.rstrip()}")
