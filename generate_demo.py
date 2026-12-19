"""Record real envparity CLI runs as a standalone visitor page."""

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from envparity import escape_text


ROOT = Path(__file__).resolve().parent
DEMO = ROOT / "demo"
READERS = (
    ("bash", "Bash", "bash"),
    ("node", "Node.js", "node (util.parseEnv)"),
    ("python-dotenv", "python-dotenv", "python-dotenv"),
)


@dataclass(frozen=True)
class Recording:
    name: str
    description: str
    source: str
    stdout: str
    stderr: str
    exit_code: int


class ReplayError(ValueError):
    pass


@dataclass(frozen=True)
class Sample:
    name: str
    description: str
    exit_code: int
    evidence: str
    has_evidence: Callable[[str, list[str]], bool]


def has_portable_key(_source: str, lines: list[str]) -> bool:
    return any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]* PORTABLE .*", line) for line in lines)


def has_reader_difference(_source: str, lines: list[str]) -> bool:
    if any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]* READER_DISAGREES_ON_SUBSET", line) for line in lines):
        return True

    # Adjacent reader rows report the same key. Values are quoted, while missing values use bare labels.
    node_prefix = "  node: "
    dotenv_prefix = "  python-dotenv: "
    for node_row, dotenv_row in zip(lines, lines[1:]):
        if node_row.startswith(node_prefix) and dotenv_row.startswith(dotenv_prefix):
            node = node_row[len(node_prefix):]
            dotenv = dotenv_row[len(dotenv_prefix):]
            if node.startswith(("'", '"')) and dotenv.startswith(("'", '"')) and node != dotenv:
                return True
    return False


def has_bash_exclusion(source: str, lines: list[str]) -> bool:
    source_lines = source.split("\n")
    for heading, bash_row in zip(lines, lines[1:]):
        if not bash_row.startswith("  bash: not run: outside subset ("):
            continue
        match = re.match(r"line ([0-9]+), column [0-9]+, byte offset [0-9]+ \(0-based\) OUTSIDE_SUBSET\b", heading)
        if match and any(token in source_lines[int(match[1]) - 1] for token in ("$(", "`", ";", "|", "&", "<", ">")):
            return True
    return False


SAMPLES = (
    Sample("portable.envfile", "Portable assignments", 0, "a PORTABLE key", has_portable_key),
    Sample("reader-divergence.envfile", "Readers return different values", 1,
           "a reader value difference", has_reader_difference),
    Sample("hostile.envfile", "Hostile lines excluded from Bash", 1,
           "a Bash exclusion on a line with shell syntax", has_bash_exclusion),
)


def current_commit() -> str:
    # A downloaded source archive has no Git metadata; label the page instead of failing the run.
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT, capture_output=True, text=True,
        )
    except FileNotFoundError:
        return "unknown (git not found)"
    if inside.returncode or inside.stdout.strip() != "true":
        return "unknown (no git metadata)"
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT):
        raise ReplayError("Git worktree has uncommitted changes")
    return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()


def record_samples() -> tuple[list[Recording], dict[str, str]]:
    recordings = []
    versions = {}
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONPATH": str(ROOT),
        "PYTHONIOENCODING": "utf-8",
    }
    if "TMPDIR" in os.environ:
        env["TMPDIR"] = os.environ["TMPDIR"]

    for sample in SAMPLES:
        name = sample.name
        content = (DEMO / "examples" / name).read_bytes()
        with TemporaryDirectory(prefix="envparity-replay-") as workdir:
            (Path(workdir) / name).write_bytes(content)
            result = subprocess.run(
                [sys.executable, "-m", "envparity", name], cwd=workdir, env=env, capture_output=True,
            )
        stdout = result.stdout.decode("utf-8")
        stderr = result.stderr.decode("utf-8")
        lines = stdout.split("\n")
        headers = lines[:len(READERS)]
        claim = f'{name}: "{sample.description}" requires exit code {sample.exit_code} with {sample.evidence}'
        if result.returncode not in (0, 1):
            detail = "\n".join([*headers, stderr]).strip()
            raise ReplayError(f"{claim}\nenvparity exited with code {result.returncode}\n{detail}".rstrip())

        for (reader, _, cli_label), header in zip(READERS, headers, strict=True):
            prefix = f"{cli_label}: ran ("
            if not header.startswith(prefix) or not header.endswith(")"):
                raise ReplayError(f"{name}: no successful {cli_label} header: {header}")
            version = header[len(prefix):-1]
            if version != versions.setdefault(reader, version):
                raise ReplayError(f"{name}: {cli_label} version changed during recording")

        source = content.decode("utf-8")
        found = sample.has_evidence(source, lines[len(READERS):])
        if result.returncode != sample.exit_code or not found:
            relation = "with" if found else "without"
            raise ReplayError(f"{claim} (observed exit code {result.returncode} {relation} {sample.evidence})")

        # Keep LF as a line break and use the CLI's notation for other invisible characters.
        visible_source = "\n".join(escape_text(line) for line in source.split("\n"))
        recordings.append(Recording(name, sample.description, visible_source, stdout, stderr, result.returncode))
    return recordings, versions


def escape_block(text: str) -> str:
    # Keep meaningful line-end spaces in the parsed text without adding them to the HTML source.
    return re.sub(r" +$", lambda match: "&#32;" * len(match[0]), escape(text, quote=True), flags=re.MULTILINE)


def render_sample(recording: Recording) -> str:
    name = escape(recording.name, quote=True)
    description = escape(recording.description, quote=True)
    source = escape_block(recording.source)
    stdout = escape_block(recording.stdout)
    exit_code = escape(str(recording.exit_code), quote=True)
    stderr = ""
    if recording.stderr:
        stderr = f"""
        <h3>CLI stderr</h3>
        <pre><code id="stderr-{name}">{escape_block(recording.stderr)}</code></pre>"""
    return f"""
  <article aria-labelledby="name-{name}">
    <header>
      <h2 id="name-{name}">{name}</h2>
      <p>{description} <span class="exit">Exit code <strong id="exit-{name}">{exit_code}</strong></span></p>
    </header>
    <div class="recording">
      <section>
        <h3>Input</h3>
        <pre><code id="input-{name}">{source}</code></pre>
      </section>
      <section>
        <h3>CLI stdout</h3>
        <pre><code id="stdout-{name}">{stdout}</code></pre>{stderr}
      </section>
    </div>
  </article>"""


def render_page(date: str, commit: str, versions: dict[str, str], recordings: list[Recording]) -> str:
    version_rows = "\n".join(
        f'      <div><dt>{escape(label, quote=True)}</dt>'
        f'<dd id="version-{reader}">{escape(versions[reader], quote=True)}</dd></div>'
        for reader, label, _ in READERS
    )
    samples = "\n".join(map(render_sample, recordings))
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>envparity · Recorded replay</title>
<style>
  :root {{ color-scheme: light; font-family: system-ui, sans-serif; color: #192a32; background: #f4f7f5; }}
  body {{ margin: 0; }}
  main {{ max-width: 76rem; margin: auto; padding: clamp(1rem, 4vw, 3rem); }}
  h1 {{ margin: .3rem 0 1rem; font-size: clamp(1.7rem, 4vw, 2.7rem); line-height: 1.15; }}
  .project {{ margin: 0; color: #245b4a; font: 700 1rem ui-monospace, monospace; }}
  dl {{ display: flex; flex-wrap: wrap; gap: .8rem 2rem; margin: 1.4rem 0 2.2rem; }}
  dt {{ color: #435963; font-size: .85rem; }}
  dd {{ margin: .2rem 0 0; font: .9rem ui-monospace, monospace; }}
  article {{ margin: 1rem 0; padding: clamp(.9rem, 3vw, 1.6rem); border: 1px solid #ccd9d3; border-radius: .7rem; background: #fff; }}
  h2 {{ margin: 0; font: 700 1.1rem ui-monospace, monospace; overflow-wrap: anywhere; }}
  article p {{ margin: .5rem 0 1rem; }}
  .exit {{ display: inline-block; margin-inline-start: .35rem; padding: .18rem .5rem; border-radius: .3rem; background: #e8f2ec; }}
  .recording {{ display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); gap: 1rem; }}
  h3 {{ font-size: .95rem; margin: .55rem 0; }}
  pre {{ margin: 0; padding: .9rem; border-radius: .4rem; background: #edf2f0; white-space: pre-wrap; overflow-wrap: anywhere; }}
  code {{ font: .88rem/1.55 ui-monospace, SFMono-Regular, Consolas, monospace; }}
  @media (max-width: 48rem) {{ .recording {{ grid-template-columns: minmax(0, 1fr); }} }}
</style>
</head>
<body>
<main>
  <header>
    <p class="project">envparity</p>
    <h1 id="replay-title">Recorded replay — not executed in your browser</h1>
    <p>The CLI compared three dotenv samples using real readers. Backslashes and invisible characters in the input are shown as escapes.</p>
    <dl>
      <div><dt>Generated</dt><dd id="generated">{escape(date, quote=True)} UTC</dd></div>
      <div><dt>Source commit</dt><dd id="commit">{escape(commit, quote=True)}</dd></div>
{version_rows}
    </dl>
  </header>
{samples}
</main>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEMO / "index.html", help="path for the generated HTML page")
    args = parser.parse_args()
    try:
        commit = current_commit()
        recordings, versions = record_samples()
        date = datetime.now(UTC).date().isoformat()
        html = render_page(date, commit, versions, recordings)
        # Replace the published file only once all capture and rendering steps have succeeded.
        with TemporaryDirectory(prefix=".replay-", dir=args.output.parent) as pending:
            staged = Path(pending) / "index.html"
            staged.write_text(html, encoding="utf-8", newline="\n")
            staged.replace(args.output)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"Replay not written: {error}", file=sys.stderr)
        return 1
    print(f"Wrote {args.output} ({len(recordings)} examples, {commit})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
