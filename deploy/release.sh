#!/usr/bin/env bash
# Release this app to the cluster: tag, wait for the image, pin its digest in the cluster
# repository and open the pull request there. Merging that pull request stays with a person.
#
#   deploy/release.sh 0.4.0          # say what would happen
#   deploy/release.sh 0.4.0 --yes    # do it
#
# Run from the app's repository, on an up-to-date main. Safe to run again after a failure:
# a tag that exists is not made twice, and a cluster file already at the version is left alone.
# CLUSTER names the cluster repository's checkout (default: ../talos-cluster).
# Needs git, gh, docker (buildx), jq and python3.
set -euo pipefail

# The build of a tag at its commit: status, URL and conclusion, tab-separated, or three empty
# fields. The conclusion comes last: `read` would close the gap an unfinished run leaves.
build_run() { # <tag> <commit>
	gh run list --workflow docker-publish.yml --event push --branch "$1" --commit "$2" \
		--json headSha,status,url,conclusion \
		--jq "[.[] | select(.headSha == \"$2\")][0] // {} | [.status, .url, .conclusion] | @tsv"
}

# Reuse a pull request to main only while it still names the commit we pushed.
own_pull_request() { # <branch> <commit>
	local open head url
	open="$(gh pr list --head "$1" --base main --state open --limit 100 \
		--json url,isCrossRepository,headRefOid,baseRefName \
		--jq '[.[] | select(.isCrossRepository == false and .baseRefName == "main")][0] |
			select(. != null) | [.headRefOid, .url] | @tsv')" || return 1
	[[ -n "$open" ]] || return 0
	IFS=$'\t' read -r head url <<<"$open"
	if [[ "$head" != "$2" || -z "$url" ]]; then
		echo "cannot confirm the pull request from $1 to main at $2. Check the branch and run again." >&2
		return 1
	fi
	echo "$url"
}

# Print the URL of this release's pull request, opening it if a run before did not.
release_pull_request() { # <branch> <commit> <title> <body file>
	local open created
	open="$(own_pull_request "$1" "$2")" || return 1
	if [[ -z "$open" ]]; then
		if ! created="$(gh pr create --base main --head "$1" --title "$3" --body-file "$4")"; then
			echo "no pull request from $1 at $2, and none could be opened: run again" >&2
			return 1
		fi
		open="$(own_pull_request "$1" "$2")" || return 1
		if [[ -z "$open" || "$open" != "$created" ]]; then
			echo "cannot confirm the new pull request from $1 to main at $2. Check the branch and run again." >&2
			return 1
		fi
	fi
	echo "$open"
}

# Sourced, as the tests do: only the functions above.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
	return 0
fi

version="${1:-}"
go="${2:-}"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || [[ -n "$go" && "$go" != "--yes" ]]; then
	echo "usage: deploy/release.sh <major.minor.patch> [--yes]" >&2
	exit 2
fi

root="$(git rev-parse --show-toplevel)"
cluster="${CLUSTER:-$root/../talos-cluster}"
slug="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
app="${slug#*/}"
image="ghcr.io/$(printf '%s' "$slug" | tr '[:upper:]' '[:lower:]')"
tag="v$version"
manifest="kubernetes/apps/custom/$app/app/helmrelease.yaml"

# Remote branches are read by their full ref names, here and below.
git -C "$root" fetch --quiet --tags origin refs/heads/main
commit="$(git -C "$root" rev-parse refs/remotes/origin/main)"
git -C "$cluster" fetch --quiet origin refs/heads/main
if ! git -C "$cluster" cat-file -e "refs/remotes/origin/main:$manifest" 2>/dev/null; then
	echo "no $manifest in $cluster: is CLUSTER right, and is the app deployed yet?" >&2
	exit 1
fi
# The tag under this app's own image: a manifest can hold other containers' tags too.
now="$(git -C "$cluster" show "refs/remotes/origin/main:$manifest" | awk -v image="$image" '
	$1 == "repository:" && tolower($2) == image { mine = 1; next }
	mine && $1 == "tag:" { print $2; exit }')"
if [[ -z "$now" ]]; then
	echo "no tag under repository: $image in $manifest" >&2
	exit 1
fi

if git -C "$root" rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
	commit="$(git -C "$root" rev-list -n1 "refs/tags/$tag")"
	if ! git -C "$root" merge-base --is-ancestor "$commit" refs/remotes/origin/main; then
		echo "$tag is at $commit, which is not on main: nothing done" >&2
		exit 1
	fi
	tagged=yes
else
	tagged=no
fi

echo "app      $app"
echo "release  $tag at $(git -C "$root" log --oneline -1 "$commit")"
echo "tag      $([[ $tagged == yes ]] && echo 'exists already' || echo 'to be made and pushed')"
echo "cluster  $now  ->  $version@sha256:<digest of the build>"
if [[ "$go" != "--yes" ]]; then
	echo "nothing done: run again with --yes"
	exit 0
fi

if [[ $tagged == no ]]; then
	git -C "$root" tag -a "$tag" "$commit" -m "$tag"
fi
# Pushed every time: a tag made by a run whose push failed is still only here.
git -C "$root" push --quiet origin "$tag"

echo "waiting for the image build of $tag"
deadline=$((SECONDS + 1800))
while :; do
	run="$(build_run "$tag" "$commit")"
	IFS=$'\t' read -r status url conclusion <<<"$run"
	if [[ "$status" == completed ]]; then
		if [[ "$conclusion" != success ]]; then
			echo "the build ended as $conclusion: $url" >&2
			exit 1
		fi
		break
	fi
	if ((SECONDS > deadline)); then
		echo "no finished build after 30 minutes: ${url:-no run found for $tag at $commit}" >&2
		exit 1
	fi
	sleep 20
done

digest="$(docker buildx imagetools inspect "$image:$version" --format '{{json .Manifest}}' | jq -r .digest)"
if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
	echo "could not read the digest of $image:$version" >&2
	exit 1
fi
pin="$version@$digest"
if [[ "$now" == "$pin" ]]; then
	echo "the cluster is already at $pin: nothing to do"
	exit 0
fi

work="$(mktemp -d)"
branch="feat/$app-$version"
cleanup() {
	git -C "$cluster" worktree remove --force "$work/cluster" 2>/dev/null || true
	rm -rf "$work"
}
trap cleanup EXIT
# Build the expected tree from main, never from the contents of a retry branch.
main="$(git -C "$cluster" rev-parse refs/remotes/origin/main)"
base="$main"
retry=""
if git -C "$cluster" ls-remote --exit-code --heads origin "refs/heads/$branch" >/dev/null 2>&1; then
	git -C "$cluster" fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch"
	retry="$(git -C "$cluster" rev-parse "refs/remotes/origin/$branch")"
	base="$(git -C "$cluster" merge-base "$main" "$retry")"
	if ! git -C "$cluster" diff --quiet "$base" "$main" -- "$manifest"; then
		echo "$manifest changed on main since $branch was created: review the branch" >&2
		exit 1
	fi
fi
git -C "$cluster" worktree add --quiet --detach "$work/cluster" "$base"
python3 - "$work/cluster/$manifest" "$pin" "$image" <<'PY'
import re
import sys

path, pin, image = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(path, encoding="utf-8").read()
mine = r"(?mi)^( +repository: +" + re.escape(image) + r" *\n +tag: ).*$"
new, count = re.subn(mine, lambda m: m.group(1) + pin, text, count=1)
if count != 1:
    sys.exit(f"no image tag line to change in {path}")
open(path, "w", encoding="utf-8").write(new)
PY
git -C "$work/cluster" add -- "$manifest"
expected="$(git -C "$work/cluster" write-tree)"
if [[ -n "$retry" && "$retry" != "$base" ]]; then
	# An interrupted run may have pushed the pin before opening its pull request.
	if [[ "$(git -C "$cluster" rev-parse "$retry^{tree}")" != "$expected" ]]; then
		echo "$branch contains changes other than the expected image pin" >&2
		exit 1
	fi
	git -C "$work/cluster" switch --quiet --detach "$retry"
else
	git -C "$work/cluster" commit --quiet -m "feat($app): $version" -- "$manifest"
fi
head="$(git -C "$work/cluster" rev-parse HEAD)"
if [[ "$(git -C "$cluster" rev-parse "$head^{tree}")" != "$expected" ]]; then
	echo "release commit differs from the expected image pin" >&2
	exit 1
fi
git -C "$work/cluster" push --quiet origin "$head:refs/heads/$branch"

cat >"$work/body.md" <<BODY
## Summary

Moves \`$app\` to \`$version\`, built from $slug@$commit.

\`\`\`diff
 $manifest
-              tag: $now
+              tag: $pin
\`\`\`

## Evidence

- **Before:** \`${now%%@*}\` running.
  **After:** the image is pinned to the index digest of the \`$version\` build: $url

## Merge Danger

**Door:** two-way

Putting the old tag and digest back returns the previous version.

**Blast Radius:** small

One app.
BODY
(cd "$work/cluster" && release_pull_request "$branch" "$head" "feat($app): $version" "$work/body.md")
echo "merge that pull request, then check the rollout:"
echo "  flux reconcile ks $app -n custom --with-source && kubectl -n custom rollout status deploy/$app"
