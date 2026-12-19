import json
import subprocess

import pytest

import envparity
from test_reader_probe import ROOT, require_node_parse_env, run_cli


RECEIPT = ROOT / "safe-characters.json"


def test_safe_characters_match_the_real_reader_receipt():
    assert RECEIPT.is_file(), "no character calibration receipt"
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    readers = {"bash", "node", "python-dotenv"}
    assert receipt["versions"].keys() == readers
    assert all(receipt["versions"].values())
    assert [entry["character"] for entry in receipt["characters"]] == [
        chr(code) for code in range(0x21, 0x7F)
    ]
    for entry in receipt["characters"]:
        character = entry["character"]
        matches = []
        for position, literal in zip(
            ("start", "middle", "end"),
            (character, f"a{character}b", f"ab{character}"),
            strict=True,
        ):
            probe = entry["positions"][position]
            assert probe.keys() == readers
            matches.extend(outcome == {"value": literal} for outcome in probe.values())
        assert entry["included"] == all(matches), character
    admitted = {entry["character"] for entry in receipt["characters"] if entry["included"]}
    assert admitted
    assert set(envparity.SAFE_VALUE_CHARACTERS) == admitted


@pytest.mark.usefixtures("real_readers")
def test_inline_hash_reports_reader_values_and_column(tmp_path):
    result = run_cli(tmp_path, b"A=abc#123\n")
    assert result.returncode == 1
    assert "line 1, column 6, byte offset 5 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '#'" in result.stdout
    assert "  bash: not run: outside subset (UNSAFE_VALUE_CHARACTER '#')" in result.stdout
    assert "  node: 'abc'\n  python-dotenv: 'abc#123'" in result.stdout


@pytest.mark.usefixtures("real_readers")
def test_crlf_assignment_reports_the_cr_column(tmp_path):
    result = run_cli(tmp_path, b"D=x\r\n")
    assert result.returncode == 1
    assert "line 1, column 4, byte offset 3 (0-based) OUTSIDE_SUBSET D: CRLF" in result.stdout
    assert "  bash: not run: outside subset (CRLF)" in result.stdout


@pytest.mark.usefixtures("real_readers")
def test_bom_is_an_invalid_key_character(tmp_path):
    result = run_cli(tmp_path, "\ufeffA=x\n".encode())
    assert result.returncode == 1
    assert "line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET \\ufeffA: INVALID_KEY_CHARACTER '\\uFEFF' (U+FEFF)" in result.stdout
    assert "  node: 'x'\n  python-dotenv: 'x'" in result.stdout


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize(
    "source,key,column,reason",
    [
        (b"export A=1\n", "A", 1, "EXPORT_PREFIX"),
        (b"A='x'\n", "A", 3, "QUOTED_VALUE"),
        (b'A="x"\n', "A", 3, "QUOTED_VALUE"),
        (b"A =x\n", "A", 2, "WHITESPACE_BEFORE_EQUALS"),
        (b"A= x\n", "A", 3, "WHITESPACE_AFTER_EQUALS"),
        (b"K-1=v\n", "K-1", 2, "INVALID_KEY_CHARACTER '-'"),
        (b"=v\n", "", 1, "EMPTY_KEY"),
        (b"NAKED\n", "NAKED", 6, "MISSING_EQUALS"),
        ("A=é\n".encode(), "A", 3, "UNSAFE_VALUE_CHARACTER '\\u00E9' (U+00E9)"),
        (b" A=x\n", "A", 1, "INVALID_KEY_CHARACTER ' '"),
        (b"A=x~+\n", "A", 4, "UNSAFE_VALUE_CHARACTER '~'"),
    ],
)
def test_rejected_syntax_reports_its_reason_and_location(tmp_path, source, key, column, reason):
    result = run_cli(tmp_path, source)
    assert result.returncode == 1
    subject = f" {key}" if key else ""
    assert f"line 1, column {column}, byte offset {column - 1} (0-based) OUTSIDE_SUBSET{subject}: {reason}" in result.stdout
    assert f"  bash: not run: outside subset ({reason})" in result.stdout
    if not key:
        assert "  node: (no key)\n  python-dotenv: (no key)" in result.stdout


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize("source,bare_line", [(b"A\nA=1\n", 1), (b"A=1\nA\n", 2)])
def test_bare_key_counts_as_a_duplicate(tmp_path, source, bare_line):
    result = run_cli(tmp_path, source)
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    for number, offset in enumerate((0, 2 if bare_line == 1 else 4), 1):
        reason = "DUPLICATE_KEY"
        if number == bare_line:
            reason += " / MISSING_EQUALS (column 2)"
        assert f"line {number}, column 1, byte offset {offset} (0-based) OUTSIDE_SUBSET A: {reason}" in lines
        assert f"  bash: not run: outside subset ({reason})" in lines


@pytest.mark.usefixtures("real_readers")
def test_both_duplicate_assignments_report_the_readers_final_value(tmp_path):
    result = run_cli(tmp_path, b"KEY=x\nKEY=y\n")
    assert result.returncode == 1
    for number, offset in enumerate((0, 6), 1):
        assert (
            f"line {number}, column 1, byte offset {offset} (0-based) OUTSIDE_SUBSET KEY: DUPLICATE_KEY\n"
            "  bash: not run: outside subset (DUPLICATE_KEY)\n"
            "  node: 'y'\n  python-dotenv: 'y'"
        ) in result.stdout


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize("source", [b"\n", b"# NOTE", b"# NOTE\n\n"])
def test_blank_and_comment_lines_are_portable_without_keys(tmp_path, source):
    result = run_cli(tmp_path, source)
    assert result.returncode == 0, result.stdout
    assert result.stdout.splitlines()[3:] == [
        f"line {number} PORTABLE" for number in range(1, source.count(b"\n") + int(not source.endswith(b"\n")) + 1)
    ]


@pytest.mark.usefixtures("real_readers")
def test_comment_with_equals_reports_the_separator_without_a_key(tmp_path):
    result = run_cli(tmp_path, b"# NOTE=x\n")
    assert "line 1, column 7, byte offset 6 (0-based) OUTSIDE_SUBSET: COMMENT_WITH_EQUALS" in result.stdout.splitlines()
    assert result.returncode == 1


@pytest.mark.usefixtures("real_readers")
def test_portable_assignments_keep_original_line_numbers_and_empty_values(tmp_path):
    result = run_cli(tmp_path, b"FIRST=one\nMID='a b'\nLAST=\nFINAL=with-dash\n")
    assert result.returncode == 1
    for number, key, value in [(1, "FIRST", "one"), (3, "LAST", ""), (4, "FINAL", "with-dash")]:
        assert (
            f"line {number}\n{key} PORTABLE {value}\n"
            f"  bash: {value!r}\n  node: {value!r}\n  python-dotenv: {value!r}"
        ) in result.stdout
    assert "line 2, column 5, byte offset 14 (0-based) OUTSIDE_SUBSET MID: QUOTED_VALUE" in result.stdout


@pytest.mark.usefixtures("real_readers")
def test_subset_diagnostics_count_utf8_bytes_and_original_line_endings(tmp_path):
    result = run_cli(tmp_path, "# 中文\n# é\r\nA=x#y\n".encode())

    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert "line 2, column 4, byte offset 13 (0-based) OUTSIDE_SUBSET: CRLF" in lines
    assert "line 3, column 4, byte offset 18 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '#'" in lines


@pytest.mark.usefixtures("real_readers")
def test_reader_disagreement_on_assignment_inside_multiline_value(tmp_path):
    result = run_cli(tmp_path, 'A="中文\nB=1\nlast"\nC=2\n'.encode())
    assert result.returncode == 1
    assert (
        "line 2, column 1, byte offset 10 (0-based)\nB READER_DISAGREES_ON_SUBSET\n"
        "  bash: '1'\n  node: (missing)\n  python-dotenv: (missing)"
    ) in result.stdout
    assert "line 4\nC PORTABLE 2" in result.stdout


@pytest.mark.usefixtures("real_readers")
@pytest.mark.parametrize("key", ["_", "RANDOM", "UID", "PATH", "BASH", "BASHOPTS", "BASH_ENV"])
def test_shell_special_names_are_reported_without_sourcing(tmp_path, key):
    result = run_cli(tmp_path, f"{key}=value\n".encode())
    assert result.returncode == 1
    assert f"line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET {key}: SHELL_SPECIAL_NAME" in result.stdout
    assert "  bash: not run: outside subset (SHELL_SPECIAL_NAME)" in result.stdout
    assert "  node: 'value'\n  python-dotenv: 'value'" in result.stdout


def real_node_values(source):
    node = require_node_parse_env()
    output = subprocess.check_output(
        [node, "-e", "console.log(JSON.stringify(require('node:util').parseEnv(require('node:fs').readFileSync(0, 'utf8'))))"],
        input=source, env={}, timeout=5,
    )
    return json.loads(output)


@pytest.mark.usefixtures("real_readers")
def test_node_special_name_reports_the_installed_readers_value(tmp_path):
    source = b"__proto__=x\n"
    values = real_node_values(source)
    expected = repr(values["__proto__"]) if "__proto__" in values else "(missing)"
    result = run_cli(tmp_path, source)
    assert result.returncode == 1
    assert "line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET __proto__: NODE_SPECIAL_NAME" in result.stdout
    assert "  bash: not run: outside subset (NODE_SPECIAL_NAME)" in result.stdout
    assert f"  node: {expected}\n  python-dotenv: 'x'" in result.stdout
