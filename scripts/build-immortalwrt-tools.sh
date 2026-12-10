#!/usr/bin/env bash
set -euo pipefail

plan=$(realpath "$1")
output=$(realpath -m "$2")
arch=$3
scripts=$(dirname "$(realpath "$0")")
source "$scripts/sdk-feeds.sh"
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
load_sdk_feed_pins "$sdk_url" "$work/sha256sums"
sdk_revision=$(cat version.buildinfo)
tar --zstd -xf "$archive" --strip-components=1 -C sdk
rm -- "$archive"
fi
cd sdk

mapfile -t sources < <(jq -r --arg arch "$arch" '.inputs.targets[$arch].sources[]' "$plan")
feeds=(base)
has_luci=false
x86_autocore=false
for name in "${sources[@]}"; do
    if [[ $name == luci-app-* ]]; then has_luci=true; fi
    if [[ $name == autocore && $target == x86/64 ]]; then x86_autocore=true; fi
done
if $x86_autocore; then feeds+=(packages); fi
if $has_luci; then feeds+=(luci); fi
write_sdk_feeds "${feeds[@]}"
./scripts/feeds update -a
if $has_luci; then
    ./scripts/feeds install -p luci luci-base
    mkdir -p package/immortal-luci/applications
    ln -s ../../feeds/luci/luci.mk package/immortal-luci/luci.mk
fi
if $x86_autocore; then
    ./scripts/feeds install ethtool lm-sensors
fi

directories=()
while IFS=$'\t' read -r name repository path commit; do
    directory="package/$name"
    if [[ $path == applications/* ]]; then
        directory="package/immortal-luci/$path"
    fi
    directories+=("$directory")
    fetch_recipe_tree "$repository" "$commit" "$path" "$directory"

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
if $has_luci; then
    make -j"$(nproc)" V=s package/luci-base/host/compile
    test -x staging_dir/hostpkg/bin/po2lmo
fi
test -f private-key.pem || openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
# The SDK drops LuCI's hidden i18n options while generating .config.
mapfile -t translations < <(jq -r --arg arch "$arch" '.inputs.targets[$arch].translations[]' "$plan")
translation_config=()
for name in "${translations[@]}"; do
    translation_config+=("CONFIG_PACKAGE_$name=m")
done
for i in "${!directories[@]}"; do
    make -C "${directories[i]}" TOPDIR="$PWD" V=s "CONFIG_PACKAGE_${sources[i]}=m" "${translation_config[@]}" compile
done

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

if [[ " ${sources[*]} " == *" luci-app-cpufreq "* && " ${sources[*]} " != *" cpufreq "* ]]; then
    # A LuCI-only update uses the cpufreq package already available to clients.
    feed="https://aethersailor.github.io/openwrt-package-feed/openwrt/apk/snapshots/packages/$arch"
    mkdir "$work/published-deps"
    "$apk" --arch "$arch" --keys-dir "$scripts/../keys" --repositories-file /dev/null \
        --repository "$feed/packages.adb" --no-cache fetch --output "$work/published-deps" cpufreq
    dep=("$work/published-deps"/cpufreq-*.apk)
    [[ ${#dep[@]} == 1 ]]
    "$apk" --keys-dir "$scripts/../keys" verify "${dep[0]}"
    local_apks+=("${dep[0]}")
fi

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
