#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$(realpath "$0")")/sdk-feeds.sh"

plan=$(realpath "$1")
output=$(realpath -m "$2")
mkdir -p "$output"
work=$(mktemp -d "${RUNNER_TEMP:?}/fm350-sdk-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
cd "$work"

package=luci-app-fm350
version=$(jq -er .version "$plan")
commit=$(jq -er .source_commit "$plan")
expected="$package-$version.apk"
target=https://downloads.immortalwrt.org/snapshots/targets/rockchip/armv8

mkdir sdk
if [[ -n ${OPENWRT_SDK:-} ]]; then
    sdk=${OPENWRT_SDK##*/}
    snapshot=${OPENWRT_SDK_REVISION:?}
    sdk_sha=${OPENWRT_SDK_SHA256:?}
    tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C sdk
else
curl --fail --silent --show-error --location --retry 3 -O "$target/sha256sums"
sdk=$(awk '$2 ~ /^\*immortalwrt-sdk-rockchip-armv8_.*\.Linux-x86_64\.tar\.zst$/ {print substr($2, 2); exit}' sha256sums)
test -n "$sdk"
sdk_sha=$(awk -v name="*$sdk" '$2 == name {print $1}' sha256sums)
curl --fail --silent --show-error --location --retry 3 -O "$target/$sdk" -O "$target/version.buildinfo"
awk -v name="*$sdk" '$2 == name || $2 == "*version.buildinfo"' sha256sums | sha256sum -c -
load_sdk_feed_pins "$target" "$work/sha256sums"
snapshot=$(cat version.buildinfo)
tar --zstd -xf "$sdk" --strip-components=1 -C sdk
rm -- "$sdk"
fi
echo "Building $expected with $snapshot ($sdk)"
mkdir -p "sdk/package/$package"
curl --fail --silent --show-error --location --retry 3 \
    "https://codeload.github.com/LianXia233/luci-app-fm350/tar.gz/$commit" |
    tar -xz --strip-components=1 -C "sdk/package/$package"
sed -i -E "s/^PKG_RELEASE:=[0-9]+$/PKG_RELEASE:=${version##*-r}/" "sdk/package/$package/Makefile"
grep -Fx "PKG_RELEASE:=${version##*-r}" "sdk/package/$package/Makefile"
cp "sdk/package/$package/rust/Cargo.lock" cargo.lock

rustup target add aarch64-unknown-linux-musl
cd sdk
write_sdk_feeds base luci
./scripts/feeds update -a
./scripts/feeds install luci-base
cat > .config <<'EOF'
CONFIG_TARGET_rockchip=y
CONFIG_TARGET_rockchip_armv8=y
CONFIG_PACKAGE_luci-app-fm350=m
# CONFIG_ALL is not set
# CONFIG_ALL_KMODS is not set
# CONFIG_ALL_NONSHARED is not set
EOF
make defconfig
grep -Fx 'CONFIG_PACKAGE_luci-app-fm350=m' .config
# The USB drivers are runtime dependencies. The Rust backend links statically.
test -f private-key.pem || openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
make -j"$(nproc)" -C "package/$package" TOPDIR="$PWD" V=s compile
cmp "$work/cargo.lock" "package/$package/rust/Cargo.lock"
mapfile -t apks < <(find bin -type f -name "$expected")
test "${#apks[@]}" -eq 1
cp "${apks[0]}" "$output/$expected"

backend="package/$package/rust/target/aarch64-unknown-linux-musl/release/fm350d"
file "$backend" | grep -F 'ARM aarch64'
if readelf -l "$backend" | grep -F 'INTERP'; then
    echo "Expected a statically linked fm350d" >&2
    exit 1
fi

digest=$(sha256sum "$output/$expected" | cut -d' ' -f1)
jq --arg apk_digest "sha256:$digest" --arg sdk "$sdk" --arg sdk_sha256 "$sdk_sha" --arg snapshot "$snapshot" \
    '. + {$apk_digest, $sdk, $sdk_sha256, $snapshot}' "$plan" > "$output/build-info.json"
