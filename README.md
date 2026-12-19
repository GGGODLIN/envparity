# envparity

```sh
./test.sh
.venv/bin/python -m envparity path/to/file
```

Run both commands from the repository root. `./test.sh` creates `.venv`, installs the pinned dependencies from [requirements.txt](/requirements.txt), and runs the test suite. Use Python 3.11 or newer, Bash, and Node.js 20.12+ on the 20.x line, 21.7+ on the 21.x line, or 22+. If `python3` is older than 3.11 (Ubuntu 22.04 ships 3.10), install Python 3.11 or newer with its venv module and run `PYTHON=python3.11 ./test.sh`. Use stable Node.js releases. If Node.js is missing or unsupported, tests that require it are skipped with a reason. On Debian or Ubuntu, install the `python3-venv` package first; a fresh Ubuntu 24.04 image does not include it.

## Precision

envparity is a dotenv checker for the Precision lane of the Code Olympics Winter Championship 2026. Bash, Node.js, and python-dotenv can read different values from the same file without reporting an error. In this project's calibration, the value `a#b` in `K=a#b` was `a#b` in Bash and python-dotenv, while Node's `util.parseEnv` returned `a`. The CLI flags this line as `OUTSIDE_SUBSET`, shows both parser values, and keeps the line out of Bash. [Calibration receipt](/safe-characters.json)

## Portable subset

Input is UTF-8. The portable subset accepts blank lines, comments beginning with `#` in column 1 that contain no `=`, and plain `KEY=VALUE` assignments on LF lines. The final line can omit its LF. Keys match `[A-Za-z_][A-Za-z0-9_]*`. Assignments have no whitespace around `=`. Every occurrence of a repeated key is outside the subset, including a bare key without `=`. Bash special names and Node's `__proto__` are excluded.

A value is empty or unquoted and composed only of these literal characters.

```text
!%*+,-./0123456789:=?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[]^_abcdefghijklmnopqrstuvwxyz{}
```

The calibration tested each visible non-space ASCII character at the start, middle, and end of a value. A character qualified when all three readers returned the literal value in all three positions. The receipt records the observed values and versions for Bash 3.2.57, Node 24.22.1, and python-dotenv 1.2.2. [Calibration receipt](/safe-characters.json)

## Reader design

- Bash sources a temporary file containing only accepted plain assignments. A separate file supplies NUL-delimited key names, so even a maximum-size key does not become a command-line argument. Bash runs in a private temporary directory with profiles disabled and a disabled search path.
- Node uses `util.parseEnv` on the original file content. The file reaches Node as data after startup, so an assignment such as `NODE_OPTIONS=...` stays data. The CLI does not use `--env-file`.
- python-dotenv also parses the original content. All three reader processes start with fresh environments. Bash receives a controlled `PATH` that points to a nonexistent directory.
- The report shows each reader's version or the reason for failure. A missing, unsupported, timed-out, or broken reader makes the comparison `INCOMPLETE`. A line that fits the grammar needs all three reader results before it can be marked `PORTABLE`. The readers run concurrently with a five-second deadline per reader. Node's version probe and parse share Node's deadline.
- Inputs over 1 MiB or 10,000 lines, non-regular files, and files containing invalid UTF-8, NUL, or an isolated CR are rejected before comparison. Input-byte errors and line diagnostics show the line and column (both 1-based) and the byte offset from the start of the UTF-8 file (0-based).

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | All readers succeeded, every line is within the subset and agrees, and no reader returned an unmatched key. An empty file qualifies after all three readers succeed. |
| `1` | Comparison finished with at least one `OUTSIDE_SUBSET` or `READER_DISAGREES_ON_SUBSET` line, or a reader key without a matching source line. |
| `2` | Command usage error. |
| `3` | `INPUT_REJECTED` for an unreadable path or invalid file. |
| `4` | `INCOMPLETE` because at least one reader was unavailable, unsupported, timed out, or failed. This code takes precedence over `1`. |
| `130`, `143` | Interrupted by `SIGINT` or `SIGTERM`, respectively. |

## How the tests check it

- The named case table records synthetic input bytes, expected CLI verdicts and exit codes, and an explanation. The README check rejects an empty case list, unknown names, and duplicate names. Its controls empty a list and insert unknown or repeated names into copies of the README text. [Case table](/tests/named_cases.py) · [CLI and README tests](/tests/test_named_cases.py)
- P1 uses Hypothesis to generate 50 files of up to 50 lines. Each file must produce exit code `0`, every generated key must be reported as portable, and every reported value must match the three real readers byte-for-byte. It also checks that the run actually found portable keys. A test-only alphabet that admits `#` shrinks to `K=#`, which Node reads as empty. [Portability tests](/tests/test_portability.py)
- P3 enumerates hostile forms in key and value positions, checking the Bash verdict, the data readers, and the absence of a harmless marker file. A separate test feeds a marker-writing line directly to Bash and observes the marker. The normal CLI excludes that line. [Hostile-input tests](/tests/test_hostile_content.py)
- P4 enumerates all 125 combinations of two successful values, absence, timeout, and failure across three test readers. A separate CLI test removes Node from `PATH`. The calibration treats a timeout as success and the expected exit-code check catches it. [Reader-failure tests](/tests/test_reader_failure.py)

## Handled cases

- **Empty file** reports zero keys after all three readers succeed.
- **Newline only** is a portable blank line.
- **Comment only** is a portable comment without a key.
- **Comment with equals** is outside the portable subset. Node.js 22.12.0 reads `# NOTE=x` as the key `# NOTE`.
- **UTF-8 BOM** is diagnosed at the first key character.
- **CRLF** marks the line outside the portable subset.
- **Isolated CR** rejects the file and identifies the byte.
- **NUL byte** rejects the file and identifies the byte.
- **Invalid UTF-8** rejects the file at the first invalid sequence.
- **Long key** compares a 1 MiB file containing one long key and a one-character value across all three readers.
- **Non-regular file** rejects a FIFO without waiting for a writer, and rejects devices and sockets.
- **Over 1 MiB** rejects the file and gives its size and the limit.
- **Over 10,000 lines** rejects the file and identifies the first excess line.
- **Missing path** reports a file-open error.
- **Directory path** reports a file-open error.
- **Line without equals** reports the missing assignment separator.
- **Empty key** reports a missing key before `=`.
- **Hyphenated key** identifies the invalid key character.
- **Whitespace around equals** distinguishes whitespace before and after `=`.
- **Duplicate key** marks all matching occurrences outside the subset.
- **Extra reader keys** lists each reader's keys and values without matching source-line keys, with the same escaping as the per-line report.
- **Inline hash without whitespace** reports the differing parser values.
- **Dollar sign in value** marks the value outside the subset.
- **Leading tilde** marks the value outside the subset before Bash can expand it.

## Unhandled cases and known limitations

- **Export prefix** is outside the subset. The tool gives no portability verdict for it.
- **Double-quoted backslash-n** is outside the subset. All double-quoted values receive the same subset exclusion.
- **Single-quoted value** is outside the subset. All single-quoted values receive the same subset exclusion.
- **Multiline quoted value** can cause a plain assignment on the next line to be labeled `READER_DISAGREES_ON_SUBSET`. Node and python-dotenv read that line as part of the preceding quoted value, while Bash receives only the lines that qualify as plain assignments.
- **Non-ASCII value** is outside the subset. The tool decodes valid UTF-8 but gives no portability verdict for these values.
- **Rewrite suggestions** are outside scope. The CLI diagnoses the file and leaves it untouched.
- **Bash 5.x runtime** was not used for the character calibration, which ran with Bash 3.2.57 on macOS. The special-name list follows both the Bash 3.2 and Bash 5 manuals. On a clean Ubuntu 24.04 machine with Bash 5.2.21 and Python 3.12.3, `./test.sh` ran in a fresh `git clone` of commit dccc77d. With Node.js 22.12.0 the full suite, including the property test against the real readers, passed 217 of 217. Without Node.js, and with Node.js 18.19.1, 75 tests passed and 142 were skipped with a reason.
- **Other encodings** are unsupported. Input decoding uses UTF-8 only.
- **Non-LF line endings** are outside the portable subset. CRLF is diagnosed per line and isolated CR rejects the file.
- **Standard input** is unsupported. The argument `-` is treated as a file path.
- **Windows** is outside the supported platform scope.
- **Variable interpolation** is outside the portable comparison. The data readers can still show their own parsed values for an excluded line.

## AI tools

A human chose the contest lane (Precision), the time budget, and the recorded replay page. Claude Code agents running in an unattended auto mode did the rest: they picked the project idea and narrowed its scope after an ideation round across several models, drafted the specification, split it into tickets, implemented the tool and tests, and reviewed the changes. Independent agents ran blind checks against the specification, and GPT and Gemini models voted blind on the implementation choices the specification left open. After the implementation was finished, the human confirmed the project idea.

## Demo

The [recorded replay](/demo/index.html) shows three sample inputs and the results captured from real CLI runs. Open the HTML directly in a browser. The page runs offline.

Regenerate it from the repository root with the same environment as the CLI.

```sh
.venv/bin/python generate_demo.py
```

The generator records the source commit from a clean Git worktree. From a source archive it records `unknown (no git metadata)`. If the worktree has uncommitted changes or a reader fails, the generator reports the reason and preserves the previous page.

Public URL: https://envparity.vercel.app/
