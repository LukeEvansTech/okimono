"""The release script's lookups: its own pull request, and the build of the tagged commit."""

import json
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "deploy" / "release.sh"
HEAD, OTHER = "a" * 40, "b" * 40
BRANCH = "feat/myapp-1.2.3"

# Stands in for gh: notes what it was asked, and runs the --jq filter over a canned answer.
GH = """#!/usr/bin/env bash
echo "$*" >>"$GH_ASKED"
if [[ "$1 $2" == "pr create" ]]; then
    echo "$GH_CREATED"
    [[ -n "$GH_CREATED" ]]
    exit
fi
while [[ "$1" != "--jq" ]]; do shift; done
jq -r "$2" <<<"$GH_ANSWER"
"""


def call(tmp_path, answer, *args, created=""):
    """Source the script, call one of its functions; what it did, and what it asked gh."""
    gh, asked = tmp_path / "gh", tmp_path / "asked"
    gh.write_text(GH, encoding="utf-8")
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GH_ANSWER": json.dumps(answer),
        "GH_ASKED": str(asked),
        "GH_CREATED": created,
    }
    line = 'source "$1"; shift; "$@"'
    done = subprocess.run(
        ["bash", "-c", line, "test", str(SCRIPT), *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return done, asked.read_text(encoding="utf-8")


def pull(url, commit=HEAD, cross=False):
    return {"url": url, "headRefOid": commit, "isCrossRepository": cross}


def release(tmp_path, answer, **more):
    args = ("release_pull_request", BRANCH, HEAD, "feat(myapp): 1.2.3", "body.md")
    return call(tmp_path, answer, *args, **more)


def test_the_pull_request_a_run_before_opened_is_found_again(tmp_path):
    listed = [pull("other-repo", cross=True), pull("other-commit", OTHER), pull("own")]
    done, asked = release(tmp_path, listed)
    assert (done.returncode, done.stdout) == (0, "own\n")
    assert "pr create" not in asked


def test_without_its_own_pull_request_it_opens_one(tmp_path):
    for listed in ([], [pull("other-repo", cross=True)], [pull("other-commit", OTHER)]):
        done, asked = release(tmp_path, listed, created="new")
        assert (done.returncode, done.stdout) == (0, "new\n")
        assert f"pr create --base main --head {BRANCH}" in asked


def test_it_stops_when_none_can_be_opened(tmp_path):
    done, _ = release(tmp_path, [pull("other-commit", OTHER)])
    assert done.returncode == 1 and not done.stdout.strip()
    assert "none could be opened" in done.stderr


def run(url, commit=HEAD, status="completed", conclusion="success"):
    return {"url": url, "headSha": commit, "status": status, "conclusion": conclusion}


def test_the_build_is_the_one_a_push_started_at_the_tagged_commit(tmp_path):
    listed = [run("other", OTHER, conclusion="failure"), run("own")]
    done, asked = call(tmp_path, listed, "build_run", "v1.2.3", HEAD)
    assert (done.returncode, done.stdout) == (0, "completed\town\tsuccess\n")
    assert f"--event push --branch v1.2.3 --commit {HEAD}" in asked


def test_no_build_yet_reads_as_nothing(tmp_path):
    for listed in ([], [run("other", OTHER)]):
        done, _ = call(tmp_path, listed, "build_run", "v1.2.3", HEAD)
        assert (done.returncode, done.stdout) == (0, "\t\t\n")


def test_an_unfinished_build_keeps_its_url(tmp_path):
    listed = [run("own", status="in_progress", conclusion="")]
    done, _ = call(tmp_path, listed, "build_run", "v1.2.3", HEAD)
    assert done.stdout == "in_progress\town\t\n"
