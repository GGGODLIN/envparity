import json
import os
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from itertools import product
from pathlib import Path
from time import monotonic, sleep

import pytest

from envparity import check
from test_reader_probe import ROOT, require_executable, require_python_dotenv, run_cli


UNCONFIRMED = "in subset, not confirmed by every reader"


def write_executable(path, body):
    script = path.with_name(path.name + "-script.py")
    script.write_text(body, encoding="utf-8")
    path.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def node_script(bin_dir, *, release="v20.12.0", output='["20.12.0", {"A":"1"}]', code=0):
    write_executable(
        bin_dir / "node",
        f"import sys\n"
        f"if sys.argv[1] == '--version':\n"
        f"    print({release!r})\n"
        f"else:\n"
        f"    print({output!r})\n"
        f"    sys.exit({code})\n",
    )


@pytest.fixture
def isolated_path(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    return bin_dir


def log_cli(label, code, elapsed, stdout, stderr):
    print(f"{label} exit={code} elapsed={elapsed:.6f}s\nstdout:\n{stdout}stderr:\n{stderr}", end="\n")


def observed_cli(tmp_path, bin_dir, *, content=b"A=1\n", label):
    started = monotonic()
    result = run_cli(tmp_path, content, overrides={"PATH": str(bin_dir)})
    log_cli(label, result.returncode, monotonic() - started, result.stdout, result.stderr)
    return result


def assert_incomplete(result):
    assert result.returncode == 4, result.stderr or result.stdout
    assert "INCOMPLETE" in result.stdout.splitlines()
    assert f"A {UNCONFIRMED}" in result.stdout.splitlines()
    assert "A PORTABLE" not in result.stdout
    assert not result.stderr


def test_node_missing_from_path_leaves_assignments_unconfirmed(tmp_path, isolated_path):
    (isolated_path / "bash").symlink_to(require_executable("bash"))
    result = observed_cli(tmp_path, isolated_path, label="node missing")

    assert "node (util.parseEnv): not run: not found" in result.stdout.splitlines()
    assert_incomplete(result)


@pytest.mark.parametrize("release", ["v20.11.1", "v20.12.0-rc.1", "v21.6.2", "v22.0.0-rc.1"])
def test_old_node_reports_its_release(tmp_path, isolated_path, release):
    (isolated_path / "bash").symlink_to(require_executable("bash"))
    node_script(isolated_path, release=release, output=json.dumps([release[1:], {"A": "1"}]))
    result = observed_cli(tmp_path, isolated_path, label=f"old node {release}")

    assert result.returncode == 4
    assert f"node (util.parseEnv): not run: unsupported version ({release})" in result.stdout.splitlines()
    assert_incomplete(result)


@pytest.mark.parametrize(
    "output", ['["20.12.0", {"A":"1"', '["20.12.0", []]', '["20.12.0", {"A":null}]'],
    ids=["truncated", "wrong-shape", "invalid-value-type"],
)
def test_invalid_node_output_is_a_reader_failure(tmp_path, isolated_path, output):
    (isolated_path / "bash").symlink_to(require_executable("bash"))
    node_script(isolated_path, output=output)
    result = observed_cli(tmp_path, isolated_path, label="invalid node output")

    assert "node (util.parseEnv): failed (unparseable output)" in result.stdout.splitlines()
    assert_incomplete(result)
    assert "  node: (missing)" not in result.stdout


def test_invalid_bash_field_is_a_reader_failure(tmp_path, isolated_path):
    write_executable(isolated_path / "bash", 'import sys\nsys.stdout.buffer.write(b"5.2.0\\0?\\0\\0")\n')
    node_script(isolated_path)
    result = observed_cli(tmp_path, isolated_path, label="invalid Bash output")

    assert "bash: failed (unparseable output)" in result.stdout.splitlines()
    assert_incomplete(result)


def test_nonzero_reader_exit_reports_its_exit_code(tmp_path, isolated_path):
    (isolated_path / "bash").symlink_to(require_executable("bash"))
    node_script(isolated_path, code=7)
    result = observed_cli(tmp_path, isolated_path, label="node exit 7")

    assert "node (util.parseEnv): failed (exit code 7)" in result.stdout.splitlines()
    assert_incomplete(result)


def test_reader_failure_and_outside_subset_are_both_reported(tmp_path, isolated_path):
    require_python_dotenv()
    (isolated_path / "bash").symlink_to(require_executable("bash"))
    node_script(isolated_path, code=7)
    result = observed_cli(tmp_path, isolated_path, label="mixed failure", content=b"A=1\nB='x'\n")

    assert result.returncode == 4
    assert "line 2, column 3, byte offset 6 (0-based) OUTSIDE_SUBSET B: QUOTED_VALUE" in result.stdout.splitlines()
    assert "  node: failed (exit code 7)" in result.stdout.splitlines()
    assert "  python-dotenv: 'x'" in result.stdout.splitlines()
    assert_incomplete(result)


def tracked_bash(bin_dir, receipt, outcome):
    write_executable(
        bin_dir / "bash",
        f"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
receipt = Path({str(receipt)!r})
pending = receipt.with_suffix('.pending')
pending.write_text(json.dumps([os.getpid(), child.pid, os.getcwd()]))
pending.replace(receipt)
if {outcome!r} == 'success':
    sys.stdout.buffer.write(b'5.2.0\\0x\\0' + b'1\\0')
elif {outcome!r} == 'failure':
    sys.exit(7)
elif {outcome!r} == 'stopped':
    os.kill(os.getpid(), signal.SIGSTOP)
else:
    time.sleep(30)
""",
    )


def is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def recorded_processes(receipt):
    leader, child, cwd = json.loads(receipt.read_text(encoding="utf-8"))
    return (leader, child), Path(cwd)


def wait_for_receipt(receipt):
    deadline = monotonic() + 3
    while not receipt.exists() and monotonic() < deadline:
        sleep(0.01)
    return recorded_processes(receipt)


def assert_reclaimed(label, receipt):
    pids, cwd = recorded_processes(receipt)
    deadline = monotonic() + 0.5
    live = [pid for pid in pids if is_alive(pid)]
    while live and monotonic() < deadline:
        sleep(0.01)
        live = [pid for pid in pids if is_alive(pid)]
    print(f"{label}: observed_pids={len(pids)} remaining_pids={len(live)} cwd_exists={cwd.exists()}")
    assert not live and not cwd.exists(), f"remaining_pids={len(live)} cwd_exists={cwd.exists()}"


@contextmanager
def track_process(command, *, cwd, env, receipt):
    with subprocess.Popen(
        command, cwd=cwd, env=env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    ) as process:
        try:
            yield process
        except BaseException:
            if process.poll() is None:
                process.kill()
            if receipt.exists():
                pids, _ = recorded_processes(receipt)
                for pid in pids:
                    if pid != process.pid:
                        with suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
            raise


@pytest.mark.parametrize("ending", ["success", "failure", "timeout", "stopped", "SIGINT", "SIGTERM"])
def test_cli_reclaims_reader_group_and_directory(tmp_path, isolated_path, ending):
    if ending == "success":
        require_python_dotenv()
    node_script(isolated_path)
    receipt = tmp_path / "reader-processes.json"
    tracked_bash(isolated_path, receipt, ending)
    source = tmp_path / "probe.envfile"
    source.write_bytes(b"A=1\n")
    started = monotonic()
    with track_process(
        [sys.executable, "-m", "envparity", str(source)], cwd=ROOT,
        env={**os.environ, "PATH": str(isolated_path), "TMPDIR": str(tmp_path)}, receipt=receipt,
    ) as cli:
        if ending in {"SIGINT", "SIGTERM"}:
            pids, cwd = wait_for_receipt(receipt)
            assert all(map(is_alive, pids)) and cwd.is_dir()
            cli.send_signal(getattr(signal, ending))
        stdout, stderr = cli.communicate(timeout=7)
        elapsed = monotonic() - started
        log_cli(ending, cli.returncode, elapsed, stdout, stderr)
        assert_reclaimed(ending, receipt)

        if ending in {"timeout", "stopped"}:
            assert cli.returncode == 4
            assert "bash: failed (timeout)" in stdout.splitlines()
            assert 5 <= elapsed <= 6
            assert f"A {UNCONFIRMED}" in stdout.splitlines()
        elif ending == "success":
            assert cli.returncode == 0
            assert "A PORTABLE 1" in stdout.splitlines()
        elif ending == "failure":
            assert cli.returncode == 4
            assert "bash: failed (exit code 7)" in stdout.splitlines()
        else:
            assert cli.returncode == {"SIGINT": 130, "SIGTERM": 143}[ending]
            assert f"INCOMPLETE: received {ending}" in stderr.splitlines()
            assert "Traceback" not in stdout + stderr


def test_slow_readers_each_get_a_full_deadline(tmp_path, isolated_path):
    require_python_dotenv()
    write_executable(
        isolated_path / "bash",
        'import sys, time\ntime.sleep(3)\nsys.stdout.buffer.write(b"5.2.0\\0x\\0" + b"1\\0")\n',
    )
    write_executable(
        isolated_path / "node",
        "import sys, time\nif sys.argv[1] == '--version':\n    print('v22.0.0')\n"
        'else:\n    time.sleep(3)\n    print(\'["22.0.0", {"A":"1"}]\')\n',
    )

    result = observed_cli(tmp_path, isolated_path, label="two slow readers")

    assert result.returncode == 0, result.stdout
    assert "A PORTABLE 1" in result.stdout.splitlines()


def test_stalled_readers_start_and_finish_within_one_timeout_window(tmp_path, isolated_path):
    require_python_dotenv()
    receipt = tmp_path / "reader-processes.json"
    tracked_bash(isolated_path, receipt, "timeout")
    launched = tmp_path / "node-started"
    write_executable(
        isolated_path / "node",
        f"from pathlib import Path\nimport os, time\nPath({str(launched)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n",
    )

    started = monotonic()
    result = observed_cli(tmp_path, isolated_path, label="two stalled readers")
    elapsed = monotonic() - started

    assert_reclaimed("two stalled readers", receipt)
    assert launched.is_file(), "Node was reported as timed out without starting"
    assert not is_alive(int(launched.read_text()))
    assert_incomplete(result)
    assert "bash: failed (timeout)" in result.stdout.splitlines()
    assert "node (util.parseEnv): failed (timeout)" in result.stdout.splitlines()
    assert "  python-dotenv: '1'" in result.stdout.splitlines()
    assert elapsed <= 6, f"two stalled readers took {elapsed:.3f}s"


def test_node_version_probe_and_parse_share_only_nodes_deadline(tmp_path, isolated_path):
    require_python_dotenv()
    write_executable(
        isolated_path / "bash",
        'import sys, time\ntime.sleep(2)\nsys.stdout.buffer.write(b"5.2.0\\0x\\0" + b"1\\0")\n',
    )
    parsed = tmp_path / "node-parse-started"
    write_executable(
        isolated_path / "node",
        f"import sys, time\nfrom pathlib import Path\n"
        f"if sys.argv[1] == '--version':\n"
        f"    time.sleep(2)\n    print('v22.0.0')\n"
        f"else:\n    Path({str(parsed)!r}).touch()\n    time.sleep(30)\n",
    )

    started = monotonic()
    result = observed_cli(tmp_path, isolated_path, label="Node version uses reader deadline")
    elapsed = monotonic() - started

    assert parsed.exists()
    assert_incomplete(result)
    assert "bash: ran (5.2.0)" in result.stdout.splitlines()
    assert "node (util.parseEnv): failed (timeout)" in result.stdout.splitlines()
    assert "  python-dotenv: '1'" in result.stdout.splitlines()
    assert elapsed <= 6, f"version probe and parse took {elapsed:.3f}s"


def test_cleanup_check_detects_a_leftover_child_and_directory(tmp_path, isolated_path):
    receipt = tmp_path / "reader-processes.json"
    tracked_bash(isolated_path, receipt, "timeout")
    cwd = tmp_path / "reader-workdir"
    cwd.mkdir()
    with track_process([str(isolated_path / "bash")], cwd=cwd, env={}, receipt=receipt) as reader:
        pids, observed_cwd = wait_for_receipt(receipt)
        assert all(map(is_alive, pids)) and observed_cwd == cwd
        reader.kill()
        reader.wait(timeout=2)
        with pytest.raises(AssertionError, match="remaining_pids=1 cwd_exists=True") as rejected:
            assert_reclaimed("cleanup calibration RED", receipt)
        print(f"cleanup calibration RED detected: {rejected.value.args[0].splitlines()[0]}")
        os.killpg(reader.pid, signal.SIGKILL)
    cwd.rmdir()
    assert_reclaimed("cleanup calibration GREEN", receipt)


OUTCOMES = ("甲", "乙", "缺席", "逾時", "失敗")
SUCCESS_CODES = {
    ("甲", "甲", "甲"): 0,
    ("乙", "乙", "乙"): 0,
    ("甲", "甲", "乙"): 1,
    ("甲", "乙", "甲"): 1,
    ("乙", "甲", "甲"): 1,
    ("乙", "乙", "甲"): 1,
    ("乙", "甲", "乙"): 1,
    ("甲", "乙", "乙"): 1,
}


def stub_reader(name, outcome):
    def read():
        if outcome == "缺席":
            raise FileNotFoundError(name)
        if outcome == "逾時":
            raise subprocess.TimeoutExpired(name, 5)
        if outcome == "失敗":
            raise subprocess.CalledProcessError(7, name)
        return "test version", {"A": outcome}

    return name, read


def check_with_outcomes(outcomes):
    return check(b"A=1\n", readers=[
        stub_reader(name, outcome)
        for name, outcome in zip(("bash", "node", "python-dotenv"), outcomes, strict=True)
    ]).exit_code


def assert_p4(outcomes, actual):
    expected = SUCCESS_CODES.get(outcomes, 4)
    assert actual == expected, f"P4 {outcomes}: expected {expected}, got {actual}"


def test_p4_exhausts_all_three_reader_outcomes():
    counts = {0: 0, 1: 0, 4: 0}
    for outcomes in product(OUTCOMES, repeat=3):
        actual = check_with_outcomes(outcomes)
        assert_p4(outcomes, actual)
        counts[actual] += 1
    assert counts == {0: 2, 1: 6, 4: 117}
    print(f"P4 {sum(counts.values())}/125 passed, exit counts={counts}")


def test_p4_oracle_rejects_a_timeout_counted_as_a_success():
    outcomes = ("甲", "甲", "逾時")
    erroneously_successful = tuple("甲" if status == "逾時" else status for status in outcomes)
    with pytest.raises(AssertionError, match="expected 4, got 0") as rejected:
        assert_p4(outcomes, check_with_outcomes(erroneously_successful))
    print(f"P4 calibration RED: {rejected.value.args[0].splitlines()[0]}")
    assert_p4(outcomes, check_with_outcomes(outcomes))
    print(f"P4 calibration GREEN: {outcomes}: expected 4, got 4")
