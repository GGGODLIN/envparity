"""Handwritten CLI expectations for the documented dotenv cases."""

import errno
import os
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class NamedCase:
    name: str
    source: bytes
    exit_code: int
    expected: tuple[str, ...]
    description: str
    mode: Literal["file", "missing", "directory", "fifo", "stdin", "extra-node-key"] = "file"
    exact_body: bool = False


CASES = (
    NamedCase("Empty file", b"", 0, ("no keys",), "A zero-byte file has no keys.", exact_body=True),
    NamedCase("Newline only", b"\n", 0, ("line 1 PORTABLE",), "A blank line has no key.", exact_body=True),
    NamedCase("Comment only", b"# NOTE\n", 0, ("line 1 PORTABLE",), "A comment has no key.", exact_body=True),
    NamedCase(
        "Comment with equals", b"# NOTE=x\n", 1,
        ("line 1, column 7, byte offset 6 (0-based) OUTSIDE_SUBSET: COMMENT_WITH_EQUALS",),
        "An equals sign disqualifies the comment even if the installed data readers ignore it.",
    ),
    NamedCase(
        "UTF-8 BOM", b"\xef\xbb\xbfA=1\n", 1,
        (r"line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET \ufeffA: INVALID_KEY_CHARACTER '\uFEFF' (U+FEFF)",),
        "A BOM in the first key is reported at column one.",
    ),
    NamedCase(
        "CRLF", b"A=1\r\n", 1,
        ("line 1, column 4, byte offset 3 (0-based) OUTSIDE_SUBSET A: CRLF", "  bash: not run: outside subset (CRLF)"),
        "CRLF is diagnosed at the CR and is excluded from bash input.",
    ),
    NamedCase(
        "Isolated CR", b"A=x\ry\n", 3,
        ("isolated CR (expected LF after CR) at line 1, column 4, byte offset 3 (0-based)",),
        "A CR without LF rejects the entire file.",
    ),
    NamedCase(
        "NUL byte", b"A=x\0y\n", 3,
        ("NUL byte at line 1, column 4, byte offset 3 (0-based)",),
        "The rejection points to the NUL byte.",
    ),
    NamedCase(
        "Invalid UTF-8", b"#\xc3\xa9\xff\n", 3,
        ("invalid UTF-8 at line 1, column 3, byte offset 3 (0-based)",),
        "A multibyte character separates the character column from the byte offset.",
    ),
    NamedCase(
        "Long key", b"A" * 1_048_573 + b"=1\n", 0,
        ("line 1", "A" * 1_048_573 + " PORTABLE 1", "  bash: '1'", "  node: '1'", "  python-dotenv: '1'"),
        "A single key fills a legal 1 MiB file without exceeding Bash's argument size limit.", exact_body=True,
    ),
    NamedCase(
        "Non-regular file", b"", 3, ("not a regular file",),
        "A FIFO without a writer is immediately rejected.", mode="fifo",
    ),
    NamedCase(
        "Over 1 MiB", b"#" + b"x" * 1_048_576, 3,
        ("file size 1,048,577 bytes exceeds limit 1,048,576 bytes", "byte offset 1048576 (0-based)"),
        "One byte over the size limit is enough for rejection.",
    ),
    NamedCase(
        "Over 10,000 lines", b"\n" * 10_001, 3,
        ("10,001 lines (limit 10,000 lines), line 10001, column 1, byte offset 10000 (0-based)",),
        "Blank lines count toward the limit.",
    ),
    NamedCase(
        "Missing path", b"", 3, (os.strerror(errno.ENOENT),),
        "An absent file produces a system error.", mode="missing",
    ),
    NamedCase(
        "Directory path", b"", 3, (os.strerror(errno.EISDIR),),
        "A directory produces a system error.", mode="directory",
    ),
    NamedCase(
        "Line without equals", b"NAKED\n", 1,
        ("line 1, column 6, byte offset 5 (0-based) OUTSIDE_SUBSET NAKED: MISSING_EQUALS",),
        "A bare key has no assignment separator.",
    ),
    NamedCase(
        "Empty key", b"=v\n", 1,
        ("line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET: EMPTY_KEY", "  node: (no key)", "  python-dotenv: (no key)"),
        "An equals sign alone does not name a key.",
    ),
    NamedCase(
        "Hyphenated key", b"K-1=v\n", 1,
        ("line 1, column 2, byte offset 1 (0-based) OUTSIDE_SUBSET K-1: INVALID_KEY_CHARACTER '-'",),
        "A hyphen is invalid in a key even though it is allowed in a value.",
    ),
    NamedCase(
        "Whitespace around equals", b"A =x\nB= y\n", 1,
        ("line 1, column 2, byte offset 1 (0-based) OUTSIDE_SUBSET A: WHITESPACE_BEFORE_EQUALS",
         "line 2, column 3, byte offset 7 (0-based) OUTSIDE_SUBSET B: WHITESPACE_AFTER_EQUALS"),
        "Whitespace on either side of the separator yields a distinct reason.",
    ),
    NamedCase(
        "Duplicate key", b"KEY=x\nKEY=y\n", 1,
        ("line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET KEY: DUPLICATE_KEY",
         "line 2, column 1, byte offset 6 (0-based) OUTSIDE_SUBSET KEY: DUPLICATE_KEY", "  node: 'y'", "  python-dotenv: 'y'"),
        "Both occurrences are excluded and the data readers report the final value.",
    ),
    NamedCase(
        "Export prefix", b"export A=1\n", 1,
        ("line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET A: EXPORT_PREFIX", "  bash: not run: outside subset (EXPORT_PREFIX)"),
        "The export directive is outside the subset.",
    ),
    NamedCase(
        "Inline hash without whitespace", b"A=abc#123\n", 1,
        ("line 1, column 6, byte offset 5 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '#'", "  node: 'abc'",
         "  python-dotenv: 'abc#123'"),
        "Node stops at the hash and python-dotenv keeps it in the value.",
    ),
    NamedCase(
        "Double-quoted backslash-n", rb'F="a\nb"' + b"\n", 1,
        ("line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET F: QUOTED_VALUE", r"  node: 'a\x0ab'", r"  python-dotenv: 'a\x0ab'"),
        "The data readers display the decoded newline as an escape.",
    ),
    NamedCase(
        "Single-quoted value", b"A='a b'\n", 1,
        ("line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET A: QUOTED_VALUE", "  node: 'a b'", "  python-dotenv: 'a b'"),
        "Single quotes are outside the subset even when the data readers agree.",
    ),
    NamedCase(
        "Dollar sign in value", b"A=a$b\n", 1,
        ("line 1, column 4, byte offset 3 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '$'", "  node: 'a$b'", "  python-dotenv: 'a$b'"),
        "A dollar sign is excluded from the literal alphabet.",
    ),
    NamedCase(
        "Leading tilde", b"A=~/x\n", 1,
        ("line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '~'", "  node: '~/x'", "  python-dotenv: '~/x'"),
        "The tilde is outside the subset and never expanded by bash.",
    ),
    NamedCase(
        "Multiline quoted value", b'A="first\nB=1\nlast"\nC=2\n', 1,
        (
            "line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET A: QUOTED_VALUE",
            "line 2, column 1, byte offset 9 (0-based)\nB READER_DISAGREES_ON_SUBSET\n  bash: '1'\n  node: (missing)\n  python-dotenv: (missing)",
            "line 4\nC PORTABLE 2",
        ),
        "The data readers absorb B into A's value, while the following C is a separate key.",
    ),
    NamedCase(
        "Non-ASCII value", "A=é\n".encode("utf-8"), 1,
        (r"line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET A: UNSAFE_VALUE_CHARACTER '\u00E9' (U+00E9)",
         "  node: 'é'", "  python-dotenv: 'é'"),
        "Valid UTF-8 can be decoded and shown without qualifying for the ASCII subset.",
    ),
    NamedCase(
        "Rewrite suggestions", b'A="x"\n', 1,
        ("line 1, column 3, byte offset 2 (0-based) OUTSIDE_SUBSET A: QUOTED_VALUE", "  bash: not run: outside subset (QUOTED_VALUE)",
         "  node: 'x'", "  python-dotenv: 'x'"),
        "The report contains only the diagnostic and reader values, and the input stays intact.", exact_body=True,
    ),
    NamedCase(
        "Extra reader keys", b"A=1\n", 1,
        ("line 1", "A PORTABLE 1", "  bash: '1'", "  node: '1'", "  python-dotenv: '1'",
         "Reader keys not matched to a line", "  node: 'EXTRA' = 'unexpected'"),
        "The report shows both the portable key and the extra key returned by the test Node reader.",
        mode="extra-node-key", exact_body=True,
    ),
    NamedCase(
        "Bash 5.x runtime", b"BASHOPTS=literal\n", 1,
        ("line 1, column 1, byte offset 0 (0-based) OUTSIDE_SUBSET BASHOPTS: SHELL_SPECIAL_NAME",),
        "The installed bash is used. This checks a name from the 5.x manual, independent of the installed version.",
    ),
    NamedCase(
        "Other encodings", b"\xff\xfeA\x00=\x001\x00\n\x00", 3,
        ("invalid UTF-8 at line 1, column 1, byte offset 0 (0-based)",),
        "UTF-16LE with a BOM is rejected at the first byte.",
    ),
    NamedCase(
        "Non-LF line endings", b"A=1\r\nB=2\n", 1,
        ("line 1, column 4, byte offset 3 (0-based) OUTSIDE_SUBSET A: CRLF", "B PORTABLE 2"),
        "The CRLF line is diagnosed while the LF assignment is compared normally.",
    ),
    NamedCase(
        "Standard input", b"A=1\n", 3, (os.strerror(errno.ENOENT),),
        "With no file named dash, the path operand '-' is rejected even with valid data on stdin.", mode="stdin",
    ),
    NamedCase(
        "Windows", b"# sample\r\n", 1, ("line 1, column 9, byte offset 8 (0-based) OUTSIDE_SUBSET: CRLF",),
        "This checks a Windows-style line ending on the test host. Windows execution is outside scope.",
    ),
    NamedCase(
        "Variable interpolation", b"BASE=example\nREF=${BASE}\n", 1,
        ("BASE PORTABLE example", "line 2, column 5, byte offset 17 (0-based) OUTSIDE_SUBSET REF: UNSAFE_VALUE_CHARACTER '$'",
         "  node: '${BASE}'", "  python-dotenv: 'example'"),
        "Reader values can show interpolation, but the reference receives no portability verdict.",
    ),
)
