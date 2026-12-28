"""The release script: its lookups of a pull request and a build, and the commit it releases."""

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
if [[ "$1 $2" == "pr list" ]] && grep -q '^pr create ' "$GH_ASKED"; then
    GH_ANSWER=$GH_AFTER
fi
while [[ "$1" != "--jq" ]]; do shift; done
jq -r "$2" <<<"$GH_ANSWER"
"""


def call(tmp_path, answer, *args, created="", after=None):
    """Source the script, call one of its functions; what it did, and what it asked gh."""
    gh, asked = tmp_path / "gh", tmp_path / "asked"
    gh.write_text(GH, encoding="utf-8")
    gh.chmod(0o755)
    asked.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GH_ANSWER": json.dumps(answer),
        "GH_ASKED": str(asked),
        "GH_CREATED": created,
        "GH_AFTER": json.dumps(after),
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


def pull(url, commit=HEAD, cross=False, base="main"):
    return {
        "url": url,
        "headRefOid": commit,
        "isCrossRepository": cross,
        "baseRefName": base,
    }


def release(tmp_path, answer, **more):
    args = ("release_pull_request", BRANCH, HEAD, "feat(myapp): 1.2.3", "body.md")
    return call(tmp_path, answer, *args, **more)


def test_the_pull_request_a_run_before_opened_is_found_again(tmp_path):
    listed = [pull("cross", cross=True), pull("next", base="next"), pull("own")]
    done, asked = release(tmp_path, listed)
    assert (done.returncode, done.stdout) == (0, "own\n")
    assert f"pr list --head {BRANCH} --base main" in asked
    assert "pr create" not in asked


def test_without_its_own_pull_request_it_opens_one(tmp_path):
    for listed in ([], [pull("cross", cross=True)], [pull("next", base="next")]):
        done, asked = release(tmp_path, listed, created="new", after=[pull("new")])
        assert (done.returncode, done.stdout) == (0, "new\n")
        assert f"pr create --base main --head {BRANCH}" in asked


def test_it_stops_when_the_branch_is_at_another_commit(tmp_path):
    done, asked = release(tmp_path, [pull("other-commit", OTHER)], created="new")
    assert done.returncode == 1 and not done.stdout.strip()
    assert "cannot confirm the pull request" in done.stderr
    assert "pr create" not in asked


def test_it_confirms_the_new_pull_request_before_printing_its_url(tmp_path):
    for after in (
        [],
        [pull("new", OTHER)],
        [pull("next")],
        [pull("new", base="next")],
        [pull("new", cross=True)],
    ):
        done, asked = release(tmp_path, [], created="new", after=after)
        assert done.returncode == 1 and not done.stdout.strip()
        assert asked.count("pr create ") == 1
        assert asked.count("pr list ") == 2


def test_it_stops_when_none_can_be_opened(tmp_path):
    done, _ = release(tmp_path, [])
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


MANIFEST = "kubernetes/apps/custom/myapp/app/helmrelease.yaml"
IMAGE = "ghcr.io/someone/myapp"
VERSION, TAG, RELEASE_BRANCH = "1.2.3", "v1.2.3", "feat/myapp-1.2.3"
DIGEST = "sha256:" + "c" * 64

# Stands in for gh over a whole run: one canned answer per command, and the body it was given.
GH_RUN = """#!/usr/bin/env bash
echo "$*" >>"$GH_ASKED"
command="$1 $2"
if [[ "$command" == "pr create" ]]; then
    while [[ "$1" != "--body-file" ]]; do shift; done
    cp "$2" "$GH_BODY"
    echo "new"
    exit
fi
while [[ "$1" != "--jq" ]]; do shift; done
if [[ "$command" == "pr list" && -f "$GH_BODY" ]]; then
    jq -n --arg head "$(git rev-parse HEAD)" \\
        '[{url:"new", headRefOid:$head, isCrossRepository:false, baseRefName:"main"}]' | jq -r "$2"
    exit
fi
jq --arg command "$command" '.[$command]' <<<"$GH_ANSWER" | jq -r "$2"
"""
DOCKER = f"""#!/usr/bin/env bash
echo '{{"digest": "{DIGEST}"}}'
"""


class Checkouts:
    """An app and a cluster repository, each a checkout with a bare origin of its own."""

    def __init__(self, tmp_path):
        self.path = tmp_path
        self.asked, self.body = tmp_path / "asked", tmp_path / "body"
        tools = tmp_path / "bin"
        tools.mkdir()
        for name, text in (("gh", GH_RUN), ("docker", DOCKER)):
            (tools / name).write_text(text, encoding="utf-8")
            (tools / name).chmod(0o755)
        self.env = {
            **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "CLUSTER": str(tmp_path / "cluster"),
            "GH_ASKED": str(self.asked),
            "GH_BODY": str(self.body),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        for role in ("AUTHOR", "COMMITTER"):
            self.env[f"GIT_{role}_NAME"] = "Someone"
            self.env[f"GIT_{role}_EMAIL"] = "someone@example.test"
        for name in ("app", "cluster"):
            self.git(".", "init", "--quiet", "--bare", "--initial-branch=main", f"{name}.git")
            self.git(".", "clone", "--quiet", f"{name}.git", name)
            self.git(name, "symbolic-ref", "HEAD", "refs/heads/main")
        self.main = self.commit("app", "first", push=True)
        manifest = tmp_path / "cluster" / MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            f"          image:\n            repository: {IMAGE}\n            tag: 1.2.2\n",
            encoding="utf-8",
        )
        self.git("cluster", "add", MANIFEST)
        self.cluster_main = self.commit("cluster", "first", push=True)

    def git(self, folder, *args):
        done = subprocess.run(
            ["git", *args],
            env=self.env,
            cwd=self.path / folder,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, name, subject, push=False):
        """A new commit on the checkout's branch, pushed to main or only here."""
        self.git(name, "commit", "--quiet", "--allow-empty", "-m", subject)
        if push:
            self.git(name, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        return self.git(name, "rev-parse", "HEAD")

    def off_main(self, name):
        """A commit that is only in the checkout, which goes back to main after it."""
        self.git(name, "switch", "--quiet", "--detach")
        commit = self.commit(name, "elsewhere")
        self.git(name, "switch", "--quiet", "main")
        return commit

    def refs(self, name):
        """What the origin holds: each ref and its commit."""
        lines = self.git(".", "ls-remote", f"{name}.git").splitlines()
        return {ref: commit for commit, ref in (line.split("\t") for line in lines)}

    def release(self, built):
        """Run the script for real, against these repositories, with a build of one commit."""
        answer = {
            "repo view": {"nameWithOwner": "someone/myapp"},
            "run list": [run("build", built)],
            "pr list": [],
        }
        return subprocess.run(
            ["bash", str(SCRIPT), VERSION, "--yes"],
            env={**self.env, "GH_ANSWER": json.dumps(answer)},
            cwd=self.path / "app",
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


def test_a_version_tag_on_main_is_released(tmp_path):
    repos = Checkouts(tmp_path)
    repos.git("app", "tag", "-a", TAG, "-m", TAG)
    repos.commit("app", "second", push=True)
    done = repos.release(built=repos.main)
    assert done.returncode == 0, done.stderr
    assert "exists already" in done.stdout
    assert repos.refs("app")[f"refs/tags/{TAG}^{{}}"] == repos.main
    pinned = repos.git("cluster.git", "show", f"refs/heads/{RELEASE_BRANCH}:{MANIFEST}")
    assert f"tag: {VERSION}@{DIGEST}" in pinned
    assert f"someone/myapp@{repos.main}" in repos.body.read_text(encoding="utf-8")


def test_a_version_tag_that_is_not_on_main_stops_it(tmp_path):
    repos = Checkouts(tmp_path)
    elsewhere = repos.off_main("app")
    repos.git("app", "tag", "-a", TAG, elsewhere, "-m", TAG)
    repos.git("app", "tag", "origin/main", elsewhere)
    before = repos.refs("app"), repos.refs("cluster")
    done = repos.release(built=elsewhere)
    assert done.returncode == 1
    assert f"{TAG} is at {elsewhere}, which is not on main" in done.stderr
    assert (repos.refs("app"), repos.refs("cluster")) == before
    assert "pr create" not in repos.asked.read_text(encoding="utf-8")


def test_a_tag_named_like_a_remote_branch_is_not_read_for_it(tmp_path):
    repos = Checkouts(tmp_path)
    for name in ("app", "cluster"):
        repos.git(name, "tag", "origin/main", repos.off_main(name))
    done = repos.release(built=repos.main)
    assert done.returncode == 0, done.stderr
    assert repos.refs("app")[f"refs/tags/{TAG}^{{}}"] == repos.main
    parent = repos.git("cluster.git", "rev-parse", f"refs/heads/{RELEASE_BRANCH}^")
    assert parent == repos.cluster_main


def test_a_tag_named_like_the_release_branch_is_not_read_for_it(tmp_path):
    repos = Checkouts(tmp_path)
    repos.git("cluster", "push", "--quiet", "origin", f"main:refs/heads/{RELEASE_BRANCH}")
    repos.git("cluster", "tag", f"origin/{RELEASE_BRANCH}", repos.off_main("cluster"))
    done = repos.release(built=repos.main)
    assert done.returncode == 0, done.stderr
    parent = repos.git("cluster.git", "rev-parse", f"refs/heads/{RELEASE_BRANCH}^")
    assert parent == repos.cluster_main


def test_retry_reuses_only_the_expected_pin(tmp_path):
    repos = Checkouts(tmp_path)
    first = repos.release(built=repos.main)
    assert first.returncode == 0, first.stderr
    pushed = repos.refs("cluster")
    repos.asked.unlink()
    repos.body.unlink()
    again = repos.release(built=repos.main)
    assert again.returncode == 0, again.stderr
    assert repos.refs("cluster") == pushed
    assert "pr create" in repos.asked.read_text(encoding="utf-8")


def test_retry_rejects_unrelated_edits_before_pushing(tmp_path):
    for name in ("other.yaml", MANIFEST):
        folder = tmp_path / Path(name).stem
        folder.mkdir()
        repos = Checkouts(folder)
        target = folder / "cluster" / name
        with target.open("a", encoding="utf-8") as stream:
            stream.write("unrelated: true\n")
        repos.git("cluster", "add", name)
        repos.commit("cluster", "unrelated change")
        repos.git("cluster", "push", "origin", f"HEAD:refs/heads/{RELEASE_BRANCH}")
        before = repos.refs("cluster")
        done = repos.release(built=repos.main)
        assert done.returncode != 0
        assert "other than the expected image pin" in done.stderr
        assert repos.refs("cluster") == before
        assert "pr create" not in repos.asked.read_text(encoding="utf-8")
