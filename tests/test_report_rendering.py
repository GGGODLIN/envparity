import os
import subprocess
import sys

import pytest

from test_reader_failure import node_script
from test_reader_probe import ROOT, executable_version, require_executable, require_python_dotenv


@pytest.fixture
def versions():
    bash = require_executable("bash")
    node = require_executable("node")
    return (
        executable_version([bash, "--noprofile", "--norc", "-c", 'printf "%s" "$BASH_VERSION"']),
        executable_version([node, "-p", "process.versions.node"]),
        require_python_dotenv(),
    )


def run_report(tmp_path, source, *, bin_dir=None, name="report.envfile"):
    path = tmp_path / name
    path.write_bytes(source)
    return subprocess.run(
        [sys.executable, "-m", "envparity", path.name], cwd=tmp_path,
        env={
            **os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
            **({"PATH": str(bin_dir)} if bin_dir is not None else {}),
        },
        capture_output=True, timeout=20,
    )


def assert_report(result, versions, body, *, exit_code=1, node_status=None):
    bash, node, dotenv = versions
    if node_status is None:
        node_status = f"已執行 ({node})"
    expected = (
        f"bash: 已執行 ({bash})\n"
        f"node (util.parseEnv): {node_status}\n"
        f"python-dotenv: 已執行 ({dotenv})\n"
        f"{body}"
    )
    assert result.returncode == exit_code
    assert result.stderr == b""
    assert result.stdout == expected.encode("utf-8")


def outside_row(key, column, reason, node, dotenv):
    return (
        f"line 1, column {column} OUTSIDE_SUBSET {key}: {reason}\n"
        f"  bash: 未執行：子集外（{reason}）\n"
        f"  node: {node}\n"
        f"  python-dotenv: {dotenv}\n"
    )


def assert_bytes_absent(stdout, stderr, *tokens):
    for token in tokens:
        assert token not in stdout, f"raw {token!r} in stdout"
        assert token not in stderr, f"raw {token!r} in stderr"


def assert_python_row(result, expected):
    assert result.returncode == 1
    assert result.stderr == b""
    assert result.stdout.split(b"\n")[-2] == expected


def test_newline_and_literal_backslash_n_have_distinct_rows(tmp_path, versions):
    newline = run_report(tmp_path, rb'F="a\nb"' + b"\n")
    literal = run_report(tmp_path, rb"F='a\nb'" + b"\n")
    expected = rb"  python-dotenv: 'a\nb'"
    assert_python_row(newline, expected)
    assert_python_row(literal, rb"  python-dotenv: 'a\\nb'")
    with pytest.raises(AssertionError):
        assert_python_row(literal, expected)


def test_trailing_carriage_return_is_hex_escaped(tmp_path, versions):
    result = run_report(tmp_path, rb'R="tail\r"' + b"\n")
    assert_bytes_absent(result.stdout, result.stderr, b"\r")
    assert_report(result, versions, outside_row("R", 3, "QUOTED_VALUE", r"'tail\\r'", r"'tail\x0d'"))


def test_visible_unicode_value_is_preserved(tmp_path, versions):
    expected = outside_row("C", 3, "QUOTED_VALUE", "'中文'", "'中文'")
    result = run_report(tmp_path, 'C="中文"\n'.encode())
    assert_report(result, versions, expected)

    other = run_report(tmp_path, 'C="日文"\n'.encode())
    assert_report(other, versions, outside_row("C", 3, "QUOTED_VALUE", "'日文'", "'日文'"))
    with pytest.raises(AssertionError):
        assert_report(other, versions, expected)


@pytest.mark.parametrize(
    "character, escape",
    [
        pytest.param("\x1b[31m", r"\x1b[31m", id="ansi"),
        pytest.param("\t", r"\x09", id="tab"),
        pytest.param("\x7f", r"\x7f", id="del"),
        pytest.param("\u0085", r"\x85", id="c1"),
        pytest.param("\u202e", r"\u202e", id="bidi"),
        pytest.param("\u200b", r"\u200b", id="zero-width"),
        pytest.param("\u2028", r"\u2028", id="line-separator"),
        pytest.param("\u2029", r"\u2029", id="paragraph-separator"),
    ],
)
def test_value_controls_are_escaped(tmp_path, versions, character, escape):
    result = run_report(tmp_path, f'V="a{character}b"\n'.encode())
    token = character[0].encode()
    assert_bytes_absent(result.stdout, result.stderr, token)
    with pytest.raises(AssertionError, match="raw .* in stdout"):
        assert_bytes_absent(result.stdout + token, result.stderr, token)
    with pytest.raises(AssertionError, match="raw .* in stderr"):
        assert_bytes_absent(result.stdout, result.stderr + token, token)
    assert_report(result, versions, outside_row("V", 3, "QUOTED_VALUE", f"'a{escape}b'", f"'a{escape}b'"))


@pytest.mark.parametrize(
    "character, key_escape, diagnostic",
    [
        pytest.param("\x1b[31m", r"\x1b[31m", r"'\x1b'", id="ansi"),
        pytest.param("\u202e", r"\u202e", r"'\u202E' (U+202E)", id="bidi"),
    ],
)
def test_key_and_diagnostic_escape_file_text(tmp_path, versions, character, key_escape, diagnostic):
    token = character[0].encode()
    key = run_report(tmp_path, f"K{character}Z=x\n".encode())
    assert_bytes_absent(key.stdout, key.stderr, token)
    assert_report(key, versions, outside_row(
        f"K{key_escape}Z", 2, f"INVALID_KEY_CHARACTER {diagnostic}", "'x'", "'x'",
    ))

    value = run_report(tmp_path, f"K=a{character}z\n".encode())
    assert_bytes_absent(value.stdout, value.stderr, token)
    assert_report(value, versions, outside_row(
        "K", 4, f"UNSAFE_VALUE_CHARACTER {diagnostic}", f"'a{key_escape}z'", f"'a{key_escape}z'",
    ))


def test_rejected_input_path_cannot_write_terminal_controls(tmp_path):
    result = run_report(tmp_path, b"X=\0\n", name="report\x1b[31m\u202e.envfile")
    assert_bytes_absent(result.stdout, result.stderr, b"\x1b", "\u202e".encode())
    assert result.returncode == 3
    assert result.stdout == b""
    assert result.stderr == (
        b"INPUT_REJECTED report\\x1b[31m\\u202e.envfile: "
        b"NUL byte at line 1, column 3, byte offset 2 (0-based)\n"
    )


def test_missing_empty_and_reader_failure_have_distinct_statuses(tmp_path, versions):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bash").symlink_to(require_executable("bash"))
    source = b"__proto__=\n"
    failed = "失敗 (結束碼 7)"
    node_script(bin_dir, code=7)
    result = run_report(tmp_path, source, bin_dir=bin_dir)
    assert_report(result, versions, "INCOMPLETE\n" + outside_row(
        "__proto__", 1, "NODE_SPECIAL_NAME", failed, "''",
    ), exit_code=4, node_status=failed)

    absent = run_report(tmp_path, source)
    expected_missing = outside_row("__proto__", 1, "NODE_SPECIAL_NAME", "(missing)", "''")
    assert_report(absent, versions, expected_missing)

    node_script(bin_dir, output='["20.12.0", {"__proto__":""}]')
    present = run_report(tmp_path, source, bin_dir=bin_dir)
    stub_versions = (versions[0], "20.12.0", versions[2])
    assert_report(present, stub_versions, outside_row("__proto__", 1, "NODE_SPECIAL_NAME", "''", "''"))
    with pytest.raises(AssertionError):
        assert_report(present, stub_versions, expected_missing)
    with pytest.raises(AssertionError):
        assert_report(result, versions, "INCOMPLETE\n" + expected_missing, exit_code=4, node_status=failed)


@pytest.mark.parametrize(
    "release, reason",
    [
        pytest.param(None, "未執行：找不到", id="missing"),
        pytest.param("v20.11.1", "未執行：版本不符 (v20.11.1)", id="old"),
    ],
)
def test_node_header_identifies_why_the_reader_did_not_run(tmp_path, versions, release, reason):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bash").symlink_to(require_executable("bash"))
    if release is not None:
        node_script(bin_dir, release=release)
    result = run_report(tmp_path, b"A=1\n", bin_dir=bin_dir)
    expected = (
        "INCOMPLETE\nline 1\nA 符合子集，未經全部讀取端確認\n"
        f"  bash: '1'\n  node: {reason}\n  python-dotenv: '1'\n"
    )
    assert_report(result, versions, expected, exit_code=4, node_status=reason)
    with pytest.raises(AssertionError):
        assert_report(result, versions, expected, exit_code=4, node_status="已執行 (20.12.0)")


def test_multiline_value_explains_a_reader_disagreement(tmp_path, versions):
    result = run_report(tmp_path, b'A="first\nB=1\nlast"\n')
    assert_report(result, versions,
        outside_row("A", 3, "QUOTED_VALUE", r"'first\nB=1\nlast'", r"'first\nB=1\nlast'")
        + "line 2\nB READER_DISAGREES_ON_SUBSET（讀值或鍵的存在狀態不同，可能受多行引號值影響）\n"
        "  bash: '1'\n  node: (missing)\n  python-dotenv: (missing)\n"
        "line 3, column 5 OUTSIDE_SUBSET: INVALID_KEY_CHARACTER '\"'\n"
        "  bash: 未執行：子集外（INVALID_KEY_CHARACTER '\"'）\n"
        "  node: (no key)\n  python-dotenv: (no key)\n",
    )
