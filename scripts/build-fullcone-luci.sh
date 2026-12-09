#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
plan=$1
output=$2
work=$(mktemp -d "${RUNNER_TEMP:?}/fullcone-luci-sdk-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/sdk"
tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C "$work/sdk"
cp -a "$repo/packages/fullcone" "$work/local"
cd "$work/sdk"
read -r timestamp commit < <(git -C "$repo" log -1 --format='%ct %h' -- packages/fullcone/luci-app-fullcone)
printf -v version '%s.%05d~%s' "$(date -u -d "@$timestamp" '+%y.%j')" "$((timestamp % 86400))" "$commit"
sed -i "/^include .*\/luci.mk/i PKG_SRC_VERSION:=$version\nPKG_PO_VERSION:=$version" \
    "$work/local/luci-app-fullcone/Makefile"

{
    printf 'src-git --root=package base https://github.com/openwrt/openwrt.git^%s\n' "$(jq -er .commit "$plan")"
    jq -r .feeds "$plan" | awk '$2 == "packages" || $2 == "luci"'
    printf 'src-link fullcone %s\n' "$work/local"
} > feeds.conf
./scripts/feeds update -a
./scripts/feeds install -p fullcone fullconenat-nft luci-app-fullcone
printf 'CONFIG_ALL=n\nCONFIG_ALL_KMODS=n\nCONFIG_ALL_NONSHARED=n\nCONFIG_PACKAGE_luci-app-fullcone=m\nCONFIG_LUCI_LANG_zh_Hans=y\n' > .config
make defconfig
make -j"$(nproc)" V=s package/luci-base/host/compile
test -x staging_dir/hostpkg/bin/po2lmo
test -f private-key.pem || openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
# Package LuCI without traversing its runtime dependency on the kernel module.
make -C package/feeds/fullcone/luci-app-fullcone TOPDIR="$PWD" CONFIG_PACKAGE_luci-i18n-fullcone-zh-cn=m compile V=s
find bin -type f \( -name 'luci-app-fullcone-*.apk' -o -name 'luci-i18n-fullcone-zh-cn-*.apk' \) \
    -exec cp -t "$output" {} +
