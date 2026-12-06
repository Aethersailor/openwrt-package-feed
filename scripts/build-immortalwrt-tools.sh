#!/usr/bin/env bash
set -euo pipefail

plan=$(realpath "$1")
output=$(realpath -m "$2")
work=$(mktemp -d "${RUNNER_TEMP:?}/immortalwrt-tools-sdk-XXXXXX")
mkdir -p "$output"
cd "$work"

base=https://downloads.openwrt.org
version=$(jq -er .inputs.openwrt_version "$plan")
target=$(jq -er .inputs.target "$plan")
arch=$(jq -er .inputs.architecture "$plan")
revision=$(jq -er .build_revision "$plan")
download="$base/releases/$version/targets/$target"
curl -fsSL --retry 3 -O "$download/sha256sums"
archive=$(awk -v prefix="*openwrt-sdk-$version-${target//\//-}_" \
    'index($2,prefix)==1 && $2 ~ /\.Linux-x86_64\.tar\.zst$/ {print substr($2,2)}' sha256sums)
test -n "$archive"
sdk_sha=$(awk -v name="*$archive" '$2==name {print $1}' sha256sums)
curl -fsSL --retry 3 -O "$download/$archive" -O "$download/version.buildinfo"
awk -v name="*$archive" '$2==name || $2=="*version.buildinfo"' sha256sums | sha256sum -c -
sdk_revision=$(cat version.buildinfo)
mkdir sdk
tar --zstd -xf "$archive" --strip-components=1 -C sdk
rm -- "$archive"
cd sdk

./scripts/feeds update base packages luci
./scripts/feeds install luci-base
mkdir -p package/immortal-luci/applications
ln -s ../../feeds/luci/luci.mk package/immortal-luci/luci.mk

while IFS=$'\t' read -r name repository path commit; do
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
done < <(jq -r '.inputs.sources | to_entries[] | [.key, .value.repository, .value.path, .value.commit] | @tsv' "$plan")

cat > .config <<EOF
CONFIG_TARGET_rockchip=y
CONFIG_TARGET_rockchip_armv8=y
# CONFIG_ALL is not set
# CONFIG_ALL_KMODS is not set
# CONFIG_ALL_NONSHARED is not set
EOF
mapfile -t sources < <(jq -r '.inputs.sources | keys[]' "$plan")
mapfile -t packages < <(jq -r '.versions | keys[]' "$plan")
printf 'CONFIG_PACKAGE_%s=m\n' "${sources[@]}" >> .config
make defconfig
targets=()
for name in "${sources[@]}"; do
    grep -E "^CONFIG_PACKAGE_$name=[my]$" .config
    targets+=("package/$name/compile")
done
# The SDK drops LuCI's hidden i18n options while generating .config.
make -j"$(nproc)" V=s "${targets[@]}" \
    CONFIG_PACKAGE_luci-i18n-cpufreq-zh-cn=m CONFIG_PACKAGE_luci-i18n-ramfree-zh-cn=m

apk="$PWD/staging_dir/host/bin/apk"
for name in "${packages[@]}"; do
    apk_version=$(jq -er --arg name "$name" '.versions[$name]' "$plan")
    mapfile -t built < <(find bin -type f -name "$name-$apk_version.apk")
    test "${#built[@]}" -eq 1
    cp "${built[0]}" "$output/$name.apk"
    digest=$(sha256sum "$output/$name.apk" | cut -d' ' -f1)
    "$apk" adbdump --format json "$output/$name.apk" |
        jq -ec --arg name "$name" --arg version "$apk_version" --arg arch "$arch" --arg digest "sha256:$digest" '
            .info | select(.name == $name and .version == $version and (.arch == "noarch" or .arch == $arch))
            | {key: .name, value: {version, arch, $digest}}
        '
done > "$work/packages.jsonl"

# Test the exact same APKs with the two official systems' dependencies.
for tree in "releases/$version" snapshots; do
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
        add --simulate "$output"/*.apk
done

jq --arg sdk_revision "$sdk_revision" --arg sdk_sha256 "$sdk_sha" \
    --slurpfile packages "$work/packages.jsonl" \
    '. + {$sdk_revision, $sdk_sha256, packages: ($packages | from_entries)}' "$plan" > "$output/build-info.json"
