import json
import string
from functools import lru_cache

import pytest
from hypothesis import given, settings, strategies as st

from envparity import check, read_bash, read_node, read_python_dotenv
from test_grammar import RECEIPT
from test_reader_probe import require_executable, require_node_parse_env, require_python_dotenv


# Independent oracle input from the Bash 3.2 man page (Shell Variables)
# and the GNU Bash 5 manual (Bourne Shell Variables and Bash Variables).
EXCLUDED_KEYS = frozenset("""
    _ auto_resume BASH BASH_ALIASES BASH_ARGC BASH_ARGV BASH_ARGV0 BASH_CMDS
    BASH_COMMAND BASH_COMPAT BASH_ENV BASH_EXECUTION_STRING BASH_LINENO
    BASH_LOADABLES_PATH BASH_MONOSECONDS BASH_REMATCH BASH_SOURCE BASH_SUBSHELL
    BASH_TRAPSIG BASH_VERSINFO BASH_VERSION BASH_XTRACEFD BASHOPTS BASHPID
    CDPATH CHILD_MAX COLUMNS COMP_CWORD COMP_KEY COMP_LINE COMP_POINT COMP_TYPE
    COMP_WORDBREAKS COMP_WORDS COMPREPLY COPROC DIRSTACK EMACS ENV EPOCHREALTIME
    EPOCHSECONDS EUID EXECIGNORE FCEDIT FIGNORE FUNCNAME FUNCNEST GLOBIGNORE
    GLOBSORT GROUPS histchars HISTCMD HISTCONTROL HISTFILE HISTFILESIZE
    HISTIGNORE HISTSIZE HISTTIMEFORMAT HOME HOSTFILE HOSTNAME HOSTTYPE IFS
    IGNOREEOF INPUTRC INSIDE_EMACS LANG LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES
    LC_NUMERIC LC_TIME LINENO LINES MACHTYPE MAIL MAILCHECK MAILPATH MAPFILE
    OLDPWD OPTARG OPTERR OPTIND OSTYPE PATH PIPESTATUS POSIXLY_CORRECT PPID
    PROMPT_COMMAND PROMPT_DIRTRIM PS0 PS1 PS2 PS3 PS4 PWD RANDOM READLINE_ARGUMENT
    READLINE_LINE READLINE_MARK READLINE_POINT REPLY SECONDS SHELL SHELLOPTS
    SHLVL SRANDOM TIMEFORMAT TMOUT TMPDIR UID
""".split()) | {"__proto__"}


@lru_cache(maxsize=1)
def calibrated_alphabet():
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    return "".join(entry["character"] for entry in receipt["characters"] if entry["included"])


@st.composite
def subset_files(draw):
    keys = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,14}", fullmatch=True).filter(
        lambda key: key not in EXCLUDED_KEYS,
    )
    values = st.text(alphabet=calibrated_alphabet(), max_size=24)
    comments = st.text(alphabet=string.ascii_letters + " #é\t", max_size=24).map(lambda text: "#" + text)
    line_count = draw(st.one_of(st.just(0), st.just(50), st.integers(1, 49)))
    line = st.one_of(st.just(""), comments, st.tuples(keys, values))
    rows = draw(st.lists(line, min_size=line_count, max_size=line_count))
    assignments = {}
    lines = []
    for row in rows:
        if isinstance(row, tuple):
            key, value = row
            if key in assignments:
                lines.append("")
                continue
            assignments[key] = value
            lines.append(f"{key}={value}")
        else:
            lines.append(row)
    return "".join(f"{line}\n" for line in lines), assignments


def assert_p1_bytes(text, assignments, reported):
    if not reported:
        return
    bash_source = "".join(f"{key}={value}\n" for key, value in assignments.items())
    readers = {
        "bash": read_bash(bash_source, list(assignments))[1],
        "node": read_node(text)[1],
        "python-dotenv": read_python_dotenv(text)[1],
    }
    for key, expected in reported.items():
        expected_bytes = expected.encode("utf-8")
        for name, values in readers.items():
            value = values.get(key)
            actual_bytes = None if value is None else value.encode("utf-8")
            assert actual_bytes == expected_bytes, (
                f"P1 byte mismatch for {key} with {name}: {text!r}; "
                f"oracle={actual_bytes!r}, report={expected_bytes!r}"
            )


def test_p1_portable_assignments_match_independent_real_reader_bytes():
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()
    examples = 0
    portable_keys = 0
    generated_keys = 0
    line_counts = set()
    key_shapes = set()

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(subset_files())
    def verify(example):
        nonlocal examples, portable_keys, generated_keys
        text, assignments = example
        report = check(text.encode("utf-8"))
        portable = {
            line.key: line.value
            for line in report.lines
            if line.status == "PORTABLE" and line.key is not None
        }
        assert report.exit_code == 0, f"P1 rejected a generated subset file: {text!r}"
        assert portable.keys() == assignments.keys(), f"P1 omitted generated keys: {text!r}"
        assert_p1_bytes(text, assignments, portable)
        examples += 1
        portable_keys += len(portable)
        generated_keys += len(assignments)
        line_counts.add(text.count("\n"))
        for key in portable:
            if len(key) == 1:
                key_shapes.add("single-letter")
            if key.startswith("_"):
                key_shapes.add("leading underscore")

    verify()
    assert portable_keys > 0
    assert key_shapes == {"single-letter", "leading underscore"}
    print(
        f"P1 examples={examples}, generated_keys={generated_keys}, PORTABLE_keys={portable_keys}, "
        f"observed_line_range={min(line_counts)}–{max(line_counts)}, key_shapes={sorted(key_shapes)}"
    )


def test_p1_oracle_shrinks_a_value_admitted_by_a_widened_subset():
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()
    widened_alphabet = calibrated_alphabet() + "#"
    failing_lengths = set()

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(st.integers(min_value=0, max_value=64))
    def verify_widened_subset(length):
        value = "a" * (length - 1) + "#" if length else ""
        # This test-local grammar assumes that every admitted literal is portable.
        assert all(character in widened_alphabet for character in value)
        try:
            assert_p1_bytes(f"K={value}\n", {"K": value}, {"K": value})
        except AssertionError:
            failing_lengths.add(length)
            raise

    with pytest.raises(AssertionError, match="P1 byte mismatch") as rejected:
        verify_widened_subset()
    counterexample = "K=#\n"
    assert repr(counterexample) in str(rejected.value)
    print(f"P1 calibration RED (failing value lengths {sorted(failing_lengths)}): {rejected.value}")

    replay = check(counterexample.encode("utf-8"))
    assert replay.exit_code == 1
    assert [(row.key, row.status, row.diagnostics[0].column) for row in replay.lines] == [
        ("K", "OUTSIDE_SUBSET", 3)
    ]
    control = check(b"K=a\n")
    assert [(row.key, row.status, row.value) for row in control.lines] == [("K", "PORTABLE", "a")]
    assert_p1_bytes("K=a\n", {"K": "a"}, {row.key: row.value for row in control.lines})
    print(f"P1 calibration GREEN: {counterexample!r} is OUTSIDE_SUBSET; 'K=a\\n' is PORTABLE")
