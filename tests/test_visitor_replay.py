import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_reader_failure import node_script, write_executable
from test_reader_probe import (
    ROOT, executable_version, require_executable, require_node_parse_env, require_python_dotenv,
)


EXAMPLES = ROOT / "demo" / "examples"
GENERATOR = ROOT / "generate_demo.py"
EXITS = {"portable.envfile": 0, "reader-divergence.envfile": 1, "hostile.envfile": 1}
REPLAY_TITLE = "Recorded replay — not executed in your browser"
HOSTILE_FRAGMENTS = (b"<script>alert(1)</script>", b"\x1b", "\u202e".encode())


class ReplayPage(HTMLParser):
    def __init__(self, raw):
        super().__init__()
        self.text = {}
        self.capture = None
        self.scripts = 0
        self.styles = 0
        self.events = []
        self.external = []
        self.feed(raw.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        self.scripts += tag == "script"
        self.styles += tag == "style"
        for name, value in attrs:
            if name == "id":
                assert value not in self.text, f"duplicate element id {value}"
                self.text[value] = ""
                self.capture = (tag, value)
            if name.startswith("on"):
                self.events.append(name)
            if name in {"src", "srcset", "href", "poster", "data"} and value:
                if any(urlsplit(url).netloc or urlsplit(url).scheme for url in value.split()):
                    self.external.append(value)
        if tag == "style":
            self.capture = (tag, None)

    def handle_endtag(self, tag):
        if self.capture and self.capture[0] == tag:
            self.capture = None

    def handle_data(self, data):
        if self.capture and self.capture[0] == "style":
            self.external.extend(re.findall(r"@import\b|\burl\s*\(", data, re.IGNORECASE))
        elif self.capture:
            self.text[self.capture[1]] += data


def copy_source(root):
    shutil.copytree(EXAMPLES, root / "demo" / "examples")
    for path in (GENERATOR, ROOT / "envparity.py"):
        shutil.copyfile(path, root / path.name)


def run_generator(tmp_path, output, *, bin_dir=None, root=ROOT):
    env = {**os.environ, "TMPDIR": str(tmp_path), "GIT_CEILING_DIRECTORIES": str(root.parent.resolve())}
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    if bin_dir is not None:
        env["PATH"] = str(bin_dir)
    return subprocess.run(
        [sys.executable, str(root / GENERATOR.name), "--output", str(output)], cwd=tmp_path, env=env,
        capture_output=True, encoding="utf-8", timeout=30,
    )


@pytest.fixture(scope="module")
def replay(tmp_path_factory):
    bash = require_executable("bash")
    node = require_node_parse_env()
    versions = {
        "bash": executable_version([bash, "--noprofile", "--norc", "-c", 'printf "%s" "$BASH_VERSION"']),
        "node": executable_version([node, "-p", "process.versions.node"]),
        "python-dotenv": require_python_dotenv(),
    }
    work = tmp_path_factory.mktemp("visitor-replay")
    root = work / "source-archive"
    copy_source(root)
    output_dir = work / "output"
    output_dir.mkdir()
    output = output_dir / "replay.html"
    started = datetime.now(UTC).date()
    result = run_generator(work, output, root=root)
    return result, output, versions, {started, datetime.now(UTC).date()}


def read_replay(replay):
    result, output, _, _ = replay
    assert result.returncode == 0, result.stderr or result.stdout
    assert sorted(output.parent.iterdir()) == [output]
    raw = output.read_bytes()
    return raw, ReplayPage(raw)


def test_replay_records_unknown_provenance_and_reader_versions_without_git_metadata(replay):
    _, _, versions, dates = replay
    _, page = read_replay(replay)
    assert page.text["replay-title"] == REPLAY_TITLE
    assert any(page.text["generated"] == f"{date} UTC" for date in dates)
    assert page.text["commit"] == "unknown (no git metadata)"
    for reader, version in versions.items():
        assert page.text[f"version-{reader}"] == version


@pytest.fixture
def git_checkout(tmp_path):
    require_executable("bash")
    require_node_parse_env()
    require_python_dotenv()
    git = require_executable("git")
    root = tmp_path / "checkout"
    copy_source(root)
    shutil.copyfile(ROOT / ".gitignore", root / ".gitignore")
    # Keep the caller's global hooks and signing settings out of this throwaway repository.
    options = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
               "-c", "user.name=envparity", "-c", "user.email=envparity@example.invalid"]
    for args in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "sample"]):
        subprocess.run([git, *options, *args], cwd=root, check=True, timeout=10)
    return root, git


def test_clean_git_worktree_records_commit(tmp_path, git_checkout):
    root, git = git_checkout
    commit = subprocess.check_output([git, "rev-parse", "--short", "HEAD"], cwd=root, text=True, timeout=5).strip()
    output = tmp_path / "replay.html"

    result = run_generator(tmp_path, output, root=root)

    assert result.returncode == 0, result.stderr or result.stdout
    assert ReplayPage(output.read_bytes()).text["commit"] == commit


def test_dirty_git_worktree_rejects_replay_and_preserves_page(tmp_path, git_checkout):
    root, _ = git_checkout
    (root / "notes.envfile").write_text("A=1\n", encoding="utf-8")
    output = tmp_path / "replay.html"
    previous = b"<!doctype html><title>Previous replay</title>"
    output.write_bytes(previous)

    result = run_generator(tmp_path, output, root=root)

    assert result.returncode == 1, result.stderr or result.stdout
    assert "Git worktree has uncommitted changes" in result.stderr
    assert output.read_bytes() == previous


def test_replay_matches_direct_cli_for_every_sample(replay, tmp_path):
    _, output, _, _ = replay
    work = output.parent
    raw, page = read_replay(replay)
    names = sorted(path.name for path in EXAMPLES.glob("*.envfile"))
    assert names == sorted(EXITS)
    report_text = {}
    for name in names:
        sample = tmp_path / name
        content = (EXAMPLES / name).read_bytes()
        sample.write_bytes(content)
        result = subprocess.run(
            [sys.executable, "-m", "envparity", name], cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "TMPDIR": str(tmp_path)},
            capture_output=True, timeout=20,
        )
        assert page.text[f"name-{name}"] == name
        expected_input = (content.decode("utf-8").replace("\\", "\\\\")
                          .replace("\r", r"\x0d").replace("\x1b", r"\x1b").replace("\u202e", r"\u202e"))
        assert page.text[f"input-{name}"] == expected_input
        assert page.text[f"stdout-{name}"].encode("utf-8") == result.stdout
        assert page.text.get(f"stderr-{name}", "").encode("utf-8") == result.stderr
        assert int(page.text[f"exit-{name}"]) == result.returncode == EXITS[name]
        report_text[name] = result.stdout.decode("utf-8")

    divergence = report_text["reader-divergence.envfile"]
    assert "  node: 'a'\n  python-dotenv: 'a#b'\n" in divergence
    hostile = report_text["hostile.envfile"]
    assert hostile.count("  bash: not run: outside subset") == len((EXAMPLES / "hostile.envfile").read_bytes().splitlines())
    for path in (work, work.resolve(), tmp_path, ROOT, Path.home()):
        assert os.fsencode(path) not in raw, "local path leaked into replay HTML"


def test_replay_escapes_hostile_content_and_loads_no_resources(replay):
    raw, page = read_replay(replay)
    assert (page.scripts, page.styles, page.events, page.external) == (0, 1, [], [])
    sample = (EXAMPLES / "hostile.envfile").read_bytes()
    assert b"$(touch " in sample
    for fragment in HOSTILE_FRAGMENTS:
        assert fragment in sample
        assert fragment not in raw
    assert "<script>alert(1)</script>" in page.text["input-hostile.envfile"]
    bad = ReplayPage(sample + b'<img src="https://example.invalid/image" onload="alert(1)">')
    assert bad.scripts == 1
    assert bad.events == ["onload"]
    assert bad.external == ["https://example.invalid/image"]


@pytest.mark.parametrize(
    "mode,reason", [
        ("old", "not run: unsupported version (v20.11.1)"),
        ("missing", "not run: not found"),
        ("failed", "failed (exit code 7)"),
        ("timeout", "failed (timeout)"),
    ],
)
def test_incomplete_replay_preserves_existing_page(tmp_path, mode, reason):
    output = tmp_path / "replay.html"
    previous = b"<!doctype html><title>Previous replay</title>"
    output.write_bytes(previous)
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "bash").symlink_to(require_executable("bash"))
    if mode == "old":
        node_script(tools, release="v20.11.1")
    elif mode == "failed":
        node_script(tools, code=7)
    elif mode == "timeout":
        write_executable(
            tools / "node", "import sys, time\nif sys.argv[1] == '--version':\n"
            "    print('v20.12.0')\nelse:\n    time.sleep(15)\n",
        )

    root = tmp_path / "source-archive"
    copy_source(root)
    result = run_generator(tmp_path, output, bin_dir=tools, root=root)

    assert result.returncode != 0
    assert f"node (util.parseEnv): {reason}" in result.stderr
    assert output.read_bytes() == previous
    print(f"{mode}: exit={result.returncode}\n{result.stderr}", end="")


@pytest.fixture
def copied_generator(tmp_path, replay):
    previous, _ = read_replay(replay)
    root = tmp_path / "source-archive"
    copy_source(root)
    output = tmp_path / "replay.html"
    output.write_bytes(previous)

    def generate(name, content):
        (root / "demo" / "examples" / name).write_bytes(content)
        result = run_generator(tmp_path, output, root=root)
        return result, output.read_bytes(), previous

    return generate


@pytest.mark.parametrize(
    "name,content,claim,observed", [
        pytest.param("portable.envfile", b"GREETING=hello world\n", "Portable assignments",
                     "observed exit code 1 without a PORTABLE key", id="portable-outside-subset"),
        pytest.param("portable.envfile", b"# comment only\n", "Portable assignments",
                     "observed exit code 0 without a PORTABLE key", id="portable-no-assignment"),
        pytest.param("reader-divergence.envfile", b'GREETING="READER_DISAGREES_ON_SUBSET"\n',
                     "Readers return different values", "observed exit code 1 without a reader value difference",
                     id="divergence-identical-values"),
        pytest.param("hostile.envfile", b"GREETING=hello\n", "Hostile lines excluded from Bash",
                     "observed exit code 0 without a Bash exclusion", id="hostile-no-exclusion"),
    ],
)
def test_replay_rejects_mislabeled_examples(copied_generator, name, content, claim, observed):
    result, output, previous = copied_generator(name, content)

    assert result.returncode != 0, result.stderr or result.stdout
    assert name in result.stderr
    assert claim in result.stderr
    assert observed in result.stderr
    assert output == previous
    print(f"{name}: exit={result.returncode}\n{result.stderr}", end="")


@pytest.mark.parametrize("content", [b'K="x"\n', b'# comment with ;\nK="x"\n'])
def test_replay_rejects_hostile_sample_without_shell_syntax_on_excluded_line(copied_generator, content):
    name = "hostile.envfile"
    result, output, previous = copied_generator(name, content)

    assert result.returncode == 1, result.stderr or result.stdout
    assert name in result.stderr
    assert "Hostile lines excluded from Bash" in result.stderr
    assert output == previous


def test_replay_accepts_a_disagreement_on_the_subset(copied_generator):
    name = "reader-divergence.envfile"
    result, output, _ = copied_generator(name, b'A="first\nB=1\nlast"\nC=2\n')

    assert result.returncode == 0, result.stderr or result.stdout
    page = ReplayPage(output)
    assert page.text[f"exit-{name}"] == "1"
    assert ("\nline 2, column 1, byte offset 9 (0-based)\nB READER_DISAGREES_ON_SUBSET\n"
            in page.text[f"stdout-{name}"])


def assert_demo_public_url(demo):
    assert re.search(r"^Public URL: (?:added after deployment|https://\S+)$", demo, re.MULTILINE)


def test_readme_links_replay_and_documents_regeneration():
    demo = (ROOT / "README.md").read_text(encoding="utf-8").split("\n## Demo\n", 1)[1]
    assert "](/demo/index.html)" in demo
    assert "recorded replay" in demo.lower()
    assert ".venv/bin/python generate_demo.py" in demo
    assert_demo_public_url(demo)


@pytest.mark.parametrize("url", ["added after deployment", "https://example.invalid/demo/"])
def test_readme_demo_url_accepts_pre_and_post_deployment(url):
    assert_demo_public_url(f"Public URL: {url}\n")
    with pytest.raises(AssertionError):
        assert_demo_public_url("Public URL: http://example.invalid/demo/\n")
