#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$(realpath "$0")")/sdk-feeds.sh"

source_commit=$1
version=$2
output=$(realpath -m "$3")
work=$(mktemp -d "${RUNNER_TEMP:?}/pushbot-bark-crypto-sdk-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
cd "$work"

package=pushbot-bark-crypto
arch=aarch64_generic
target=https://downloads.immortalwrt.org/snapshots/targets/rockchip/armv8
mkdir sdk
if [[ -n ${OPENWRT_SDK:-} ]]; then
    sdk=${OPENWRT_SDK##*/}
    snapshot=${OPENWRT_SDK_REVISION:?}
    sdk_digest=${OPENWRT_SDK_SHA256:?}
    tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C sdk
else
curl -fsSL --retry 3 -O "$target/sha256sums"
sdk=$(awk '$2 ~ /^\*immortalwrt-sdk-rockchip-armv8_.*\.Linux-x86_64\.tar\.zst$/ {print substr($2, 2); exit}' sha256sums)
test -n "$sdk"
curl -fsSL --retry 3 -O "$target/$sdk" -O "$target/version.buildinfo"
awk -v name="*$sdk" '$2 == name || $2 == "*version.buildinfo"' sha256sums | sha256sum -c -
load_sdk_feed_pins "$target" "$work/sha256sums"
snapshot=$(cat version.buildinfo)
sdk_digest=$(awk -v name="*$sdk" '$2 == name {print $1}' sha256sums)

tar --zstd -xf "$sdk" --strip-components=1 -C sdk
rm -- "$sdk"
fi
mkdir -p "sdk/package/$package"
curl -fsSL --retry 3 "https://codeload.github.com/zzsj0928/$package/tar.gz/$source_commit" |
    tar -xz --strip-components=1 -C "sdk/package/$package"
sed -i -E "s/^PKG_RELEASE:=[0-9]+$/PKG_RELEASE:=${version##*-r}/" "sdk/package/$package/Makefile"

cd sdk
write_sdk_feeds base
./scripts/feeds update base
./scripts/feeds install -p base libopenssl
cat > .config <<'EOF'
CONFIG_TARGET_rockchip=y
CONFIG_TARGET_rockchip_armv8=y
CONFIG_PACKAGE_pushbot-bark-crypto=m
# CONFIG_ALL is not set
# CONFIG_ALL_KMODS is not set
# CONFIG_ALL_NONSHARED is not set
# CONFIG_SIGN_EACH_PACKAGE is not set
EOF
make defconfig
grep -Fx 'CONFIG_PACKAGE_pushbot-bark-crypto=m' .config
make "package/$package/compile" -j"$(nproc)" V=s

filename="$package-$version.apk"
shopt -s nullglob
apks=(bin/packages/"$arch"/*/"$filename")
test "${#apks[@]}" -eq 1
mkdir -p "$output"
cp "${apks[0]}" "$output/$filename"
apk_digest=$(sha256sum "$output/$filename" | cut -d' ' -f1)
jq -n --arg version "$version" --arg architecture "$arch" --arg source_commit "$source_commit" \
    --arg snapshot "$snapshot" --arg sdk "$sdk" --arg sdk_sha256 "$sdk_digest" \
    --arg apk_digest "sha256:$apk_digest" \
    '{$version, $architecture, $source_commit, $snapshot, $sdk, $sdk_sha256, $apk_digest}' \
    > "$output/build-info.json"
