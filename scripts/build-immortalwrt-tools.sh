#!/usr/bin/env bash
set -euo pipefail

plan=$(realpath "$1")
output=$(realpath -m "$2")
arch=$3
scripts=$(dirname "$(realpath "$0")")
work=$(mktemp -d "${RUNNER_TEMP:?}/immortalwrt-tools-sdk-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$output"
cd "$work"

base=https://downloads.openwrt.org
version=$(jq -er .inputs.openwrt_version "$plan")
target=$(jq -er --arg arch "$arch" '.inputs.targets[$arch].target' "$plan")
revision=$(jq -er .build_revision "$plan")
sdk_path="releases/$version/targets/$target"
sdk_url="$base/$sdk_path"
sdk_mirror="https://downloads.staging.openwrt.org/$sdk_path"

download_sdk_file() {
    local filename=$1
    local -a limits=(--connect-timeout 10 --max-time 300 --speed-limit 16384 --speed-time 25)
    echo "Downloading $target $filename"
    if ! curl -fsSL "${limits[@]}" -o "$filename" "$sdk_url/$filename"; then
        echo "Retrying $filename on the alternate OpenWrt download server"
        curl -fsSL "${limits[@]}" -o "$filename" "$sdk_mirror/$filename"
    fi
}

mkdir sdk
if [[ -n ${OPENWRT_SDK:-} ]]; then
    sdk_sha=${OPENWRT_SDK_SHA256:?}
    sdk_revision=${OPENWRT_SDK_REVISION:?}
    tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C sdk
else
download_sdk_file sha256sums
archive=$(awk -v prefix="*openwrt-sdk-$version-${target//\//-}_" \
    'index($2,prefix)==1 && $2 ~ /\.Linux-x86_64\.tar\.zst$/ {print substr($2,2)}' sha256sums)
test -n "$archive"
sdk_sha=$(awk -v name="*$archive" '$2==name {print $1}' sha256sums)
download_sdk_file version.buildinfo
if ! python3 "$scripts/download_openwrt.py" "$sdk_url/$archive" "$archive"; then
    python3 "$scripts/download_openwrt.py" "$sdk_mirror/$archive" "$archive"
fi
awk -v name="*$archive" '$2==name || $2=="*version.buildinfo"' sha256sums | sha256sum -c -
sdk_revision=$(cat version.buildinfo)
tar --zstd -xf "$archive" --strip-components=1 -C sdk
rm -- "$archive"
fi
cd sdk

./scripts/feeds update base packages luci
./scripts/feeds install luci-base
if [[ $target == x86/64 ]]; then
    ./scripts/feeds install ethtool lm-sensors
fi
mkdir -p package/immortal-luci/applications
ln -s ../../feeds/luci/luci.mk package/immortal-luci/luci.mk

sources=()
while IFS=$'\t' read -r name repository path commit; do
    sources+=("$name")
    directory="package/$name"
    if [[ $path == applications/* ]]; then
        directory="package/immortal-luci/$path"
    fi
    mkdir -p "$directory"
    upstream_archive="$work/$name.tar.gz"
    curl -fsSL --retry 3 "https://codeload.github.com/$repository/tar.gz/$commit" -o "$upstream_archive"
    member="${repository##*/}-$commit/$path"
    slashes=${member//[^\/]/}
    tar -xzf "$upstream_archive" --strip-components="$(( ${#slashes} + 1 ))" -C "$directory" "$member"
    rm -- "$upstream_archive"

    apk_version=$(jq -er --arg name "$name" '.versions[$name]' "$plan")
    # Use the same package version for the application and its translation.
    {
        printf 'PKG_VERSION:=%s\nPKG_RELEASE:=%s\n' "${apk_version%-r*}" "$revision"
        if [[ $path == applications/* ]]; then
            printf 'PKG_PO_VERSION:=%s\nLUCI_URL:=https://github.com/%s\n' "$apk_version" "$repository"
        fi
        sed -E '/^PKG_(VERSION|RELEASE)[[:space:]]*:?=/d' "$directory/Makefile"
    } > "$directory/Makefile.packaging"
    mv "$directory/Makefile.packaging" "$directory/Makefile"
done < <(jq -r --arg arch "$arch" '
    .inputs as $inputs | $inputs.targets[$arch].sources[] as $name
    | $inputs.sources[$name] | [$name, .repository, .path, .commit] | @tsv
' "$plan")

cat > .config <<EOF
CONFIG_TARGET_${target%/*}=y
CONFIG_TARGET_${target//\//_}=y
# CONFIG_ALL is not set
# CONFIG_ALL_KMODS is not set
# CONFIG_ALL_NONSHARED is not set
EOF
printf 'CONFIG_PACKAGE_%s=m\n' "${sources[@]}" >> .config
make defconfig
targets=()
for name in "${sources[@]}"; do
    grep -E "^CONFIG_PACKAGE_$name=[my]$" .config
    targets+=("package/$name/compile")
done
# The SDK drops LuCI's hidden i18n options while generating .config.
mapfile -t translations < <(jq -r --arg arch "$arch" '.inputs.targets[$arch].translations[]' "$plan")
translation_config=()
for name in "${translations[@]}"; do
    translation_config+=("CONFIG_PACKAGE_$name=m")
done
make -j"$(nproc)" V=s "${targets[@]}" "${translation_config[@]}"

apk="$PWD/staging_dir/host/bin/apk"
local_apks=()
for name in "${sources[@]}" "${translations[@]}"; do
    apk_version=$(jq -er --arg name "$name" '.versions[$name]' "$plan")
    mapfile -t built < <(find bin -type f -name "$name-$apk_version.apk")
    test "${#built[@]}" -eq 1
    apk_file="$output/$name-$arch.apk"
    cp "${built[0]}" "$apk_file"
    local_apks+=("$apk_file")
    digest=$(sha256sum "$apk_file" | cut -d' ' -f1)
    "$apk" adbdump --format json "$apk_file" |
        jq -ec --arg name "$name" --arg version "$apk_version" --arg arch "$arch" --arg digest "sha256:$digest" '
            .info | select(.name == $name and .version == $version and (.arch == "noarch" or .arch == $arch))
            | {key: .name, value: {version, arch, $digest}}
        '
done > "$work/packages.jsonl"

# Test the candidate with the corresponding official repositories.
trees=(snapshots)
[[ $version == SNAPSHOT ]] || trees=("releases/$version" snapshots)
for tree in "${trees[@]}"; do
    repo="$base/$tree"
    check_root="$work/check-${tree##*/}"
    mkdir "$check_root"
    "$apk" --root "$check_root" --initdb --usermode --no-cache --arch "$arch" --repositories-file /dev/null add
    "$apk" --no-cache --allow-untrusted --arch "$arch" --root "$check_root" \
        --repositories-file /dev/null \
        --repository "$repo/targets/$target/packages/packages.adb" \
        --repository "$repo/packages/$arch/base/packages.adb" \
        --repository "$repo/packages/$arch/luci/packages.adb" \
        --repository "$repo/packages/$arch/packages/packages.adb" \
        add --simulate "${local_apks[@]}"
done

jq -n --arg arch "$arch" --arg sdk_revision "$sdk_revision" --arg sdk_sha256 "$sdk_sha" \
    --slurpfile packages "$work/packages.jsonl" \
    '{($arch): {$sdk_revision, $sdk_sha256, packages: ($packages | from_entries)}}' > "$output/build-$arch.json"
