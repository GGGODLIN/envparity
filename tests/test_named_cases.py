import os
import re
import subprocess
import sys
from collections import Counter

import pytest

from named_cases import CASES
from test_reader_failure import node_script
from test_reader_probe import ROOT, require_executable, require_node_parse_env, require_python_dotenv


HANDLED = "Handled cases"
UNHANDLED = "Unhandled cases and known limitations"
SPEC_CASE_NAMES = {
    "Empty file", "Newline only", "Comment only", "Comment with equals", "UTF-8 BOM", "CRLF", "Isolated CR", "NUL byte",
    "Invalid UTF-8", "Over 1 MiB", "Over 10,000 lines", "Missing path", "Directory path",
    "Line without equals", "Empty key", "Hyphenated key", "Whitespace around equals", "Duplicate key",
    "Export prefix", "Inline hash without whitespace", "Double-quoted backslash-n", "Single-quoted value",
    "Dollar sign in value", "Leading tilde", "Multiline quoted value", "Long key", "Non-regular file",
}


def read_readme():
    path = ROOT / "README.md"
    assert path.is_file(), "README.md is missing"
    return path.read_text(encoding="utf-8")


def readme_section(text, heading):
    matches = re.findall(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert len(matches) == 1, f"expected one README section named {heading!r}"
    return matches[0]


def assert_readme_case_lists(text):
    listed = []
    for heading in (HANDLED, UNHANDLED):
        section = readme_section(text, heading)
        bullets = [line for line in section.splitlines() if line.startswith("- ")]
        assert bullets, f"empty README case list in {heading}"
        for bullet in bullets:
            match = re.fullmatch(r"- \*\*(.+?)\*\*(?: .+)?", bullet)
            assert match, f"expected a bold case name in {bullet!r}"
            listed.append(match[1])

    duplicates = sorted(name for name, count in Counter(listed).items() if count > 1)
    assert not duplicates, f"duplicate README case names: {duplicates}"
    unknown = sorted(set(listed) - {case.name for case in CASES})
    assert not unknown, f"README case names missing from the table: {unknown}"


def test_readme_case_lists_match_table():
    text = read_readme()
    assert_readme_case_lists(text)
    handled = readme_section(text, HANDLED)
    for name in ("Long key", "Non-regular file", "Extra reader keys"):
        assert f"- **{name}**" in handled


@pytest.mark.parametrize("heading", [HANDLED, UNHANDLED])
def test_readme_sync_rejects_an_empty_case_list(heading):
    text = read_readme()
    section = readme_section(text, heading)
    empty = "\n".join(line for line in section.splitlines() if not line.startswith("- "))
    broken = text.replace(f"## {heading}\n{section}", f"## {heading}\n{empty}\n\n", 1)

    with pytest.raises(AssertionError, match=f"empty README case list in {heading}") as rejected:
        assert_readme_case_lists(broken)
    print(f"README control: {str(rejected.value).splitlines()[0]}")


@pytest.mark.parametrize(
    "name, reason",
    [
        ("Undocumented control case", "README case names missing from the table"),
        ("Empty file", "duplicate README case names"),
    ],
)
def test_readme_sync_rejects_an_unknown_or_repeated_name(name, reason):
    text = read_readme()
    heading = f"## {UNHANDLED}\n"
    broken = text.replace(heading, f"{heading}\n- **{name}**\n", 1)

    with pytest.raises(AssertionError, match=reason) as rejected:
        assert_readme_case_lists(broken)
    assert name in str(rejected.value)
    print(f"README control: {str(rejected.value).splitlines()[0]}")


def test_named_case_table_covers_spec_cases_once():
    names = [case.name for case in CASES]
    assert len(set(names)) == len(names)
    assert SPEC_CASE_NAMES <= set(names)


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_named_case_through_cli(tmp_path, case):
    if case.exit_code in {0, 1}:
        require_executable("bash")
        if case.mode != "extra-node-key":
            require_node_parse_env()
        require_python_dotenv()

    path = tmp_path / ("-" if case.mode == "stdin" else "probe.envfile")
    if case.mode in {"file", "extra-node-key"}:
        path.write_bytes(case.source)
    elif case.mode == "directory":
        path.mkdir()

    elif case.mode == "fifo":
        os.mkfifo(path)

    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    if case.mode == "extra-node-key":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "bash").symlink_to(require_executable("bash"))
        node_script(bin_dir, output='["20.12.0", {"A":"1", "EXTRA":"unexpected"}]')
        env["PATH"] = str(bin_dir)

    try:
        result = subprocess.run(
            [sys.executable, "-m", "envparity", path.name], cwd=tmp_path, env=env,
            input=case.source if case.mode == "stdin" else b"", capture_output=True,
            timeout=1 if case.mode == "fifo" else 20,
        )
    finally:
        if case.mode == "fifo":
            path.unlink()
    stdout = result.stdout.decode("utf-8")
    stderr = result.stderr.decode("utf-8")
    assert result.returncode == case.exit_code, case.description
    if case.exit_code == 3:
        assert not stdout
        assert stderr.startswith(f"INPUT_REJECTED {path.name}: ")
        assert len(stderr.splitlines()) == 1
        for expected in case.expected:
            assert expected in stderr
    else:
        assert not stderr
        bash, node, dotenv, *body = stdout.splitlines()
        assert bash.startswith("bash: ran (")
        assert node.startswith("node (util.parseEnv): ran (")
        assert dotenv.startswith("python-dotenv: ran (")
        if case.exact_body:
            assert tuple(body) == case.expected, case.description
        else:
            report = "\n".join(body)
            for expected in case.expected:
                assert f"\n{expected}\n" in f"\n{report}\n"
    if case.mode in {"file", "extra-node-key"}:
        assert path.read_bytes() == case.source, "the CLI changed its input file"
