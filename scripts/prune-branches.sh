#!/bin/sh
set -eu

# Honor origin's branch mappings and exclusions without fetching into local branches or tags.
refspecs=$(git config --get-all remote.origin.fetch \
    '^([+]?refs/heads/[^:]+:refs/remotes/origin/|\^refs/heads/)') || {
    echo 'No branch fetch mapping found for origin.' >&2
    exit 1
}
printf '%s\n' "$refspecs" |
    git fetch --prune --no-prune-tags --no-tags --refmap= --stdin origin
main=$(git rev-parse --verify refs/remotes/origin/main)

# Emit a flag instead of parsing worktree paths, which can contain whitespace.
format='%(refname:lstrip=2) %(upstream) %(if)%(worktreepath)%(then)in-use%(end)'
branches=$(git for-each-ref --format="$format" refs/heads)
while read -r branch upstream in_use; do
    [ "$branch" != main ] && [ -z "$in_use" ] || continue
    case "$upstream" in
        refs/remotes/origin/*) ;;
        *) continue ;;
    esac
    if git show-ref --verify --quiet "$upstream"; then
        continue
    fi

    # With a missing upstream, git branch -d checks HEAD. Also require origin/main.
    if git merge-base --is-ancestor "refs/heads/$branch" "$main" &&
        git merge-base --is-ancestor "refs/heads/$branch" HEAD; then
        git branch -d -- "$branch"
    else
        printf 'Kept %s (not merged into both origin/main and HEAD).\n' "$branch"
    fi
done <<EOF
$branches
EOF
