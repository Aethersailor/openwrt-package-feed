#!/usr/bin/env bash

# Called in a verified SDK. The base feed belongs to the target revision and
# the remaining feeds get their independent commit IDs from feeds.buildinfo.
write_sdk_feeds() {
    local feed line url
    : > feeds.conf
    for feed in "$@"; do
        if [[ $feed == base ]]; then
            line=$(awk '$1 ~ /^src-git/ && $(NF-1) == "base" {print; exit}' feeds.conf.default)
            if [[ -n ${OPENWRT_SDK_COMMIT:-} && -n $line ]]; then
                url=${line##* }
                line="${line% *} ${url%%[;^]*}^${OPENWRT_SDK_COMMIT}"
            fi
        else
            line=$(awk -v name="$feed" '$1 ~ /^src-git/ && $2 == name {print; exit}' <<< "${OPENWRT_SDK_FEEDS:?}")
        fi
        [[ $line =~ \^[0-9a-f]{40}$ ]] || { echo "Missing pinned SDK feed: $feed" >&2; return 1; }
        printf '%s\n' "$line" >> feeds.conf
    done
}

# Standalone callers download their own SDK and its adjacent checksum list.
load_sdk_feed_pins() {
    local url=$1 sums=$2 pins
    pins=$(dirname "$sums")/feeds.buildinfo
    curl -fsSL --retry 3 "$url/feeds.buildinfo" -o "$pins"
    local digest
    digest=$(awk '$2 == "*feeds.buildinfo" || $2 == "feeds.buildinfo" {print $1}' "$sums")
    printf '%s  %s\n' "$digest" "$pins" | sha256sum -c - >&2
    OPENWRT_SDK_FEEDS=$(cat "$pins")
}

fetch_recipe_tree() (
    local repository=$1 commit=$2 path=$3 destination=$4 checkout
    checkout=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/package-tree-XXXXXX")
    trap 'rm -rf -- "$checkout"' EXIT
    git -C "$checkout" init --quiet
    git -C "$checkout" remote add origin "https://github.com/$repository.git"
    git -C "$checkout" sparse-checkout set --no-cone "/$path/"
    git -C "$checkout" fetch --quiet --no-tags --depth=1 --filter=blob:none origin "$commit"
    git -C "$checkout" -c advice.detachedHead=false checkout --quiet --detach "$commit"
    mkdir -p "$destination"
    cp -a "$checkout/$path/." "$destination/"
)
