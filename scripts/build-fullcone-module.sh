#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
plan=$1
output=$2
work=$(mktemp -d "${RUNNER_TEMP:?}/fullcone-module-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/sdk" "$work/upstream" "$work/upstream/patches"
tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C "$work/sdk"
cd "$work/sdk"

upstream=$(jq -er '.tasks[0].source.immortal' "$plan")
url="https://raw.githubusercontent.com/immortalwrt/immortalwrt/$upstream/package/network/utils/fullconenat-nft"
while read -r file digest; do
    curl -fsSL --retry 3 "$url/$file" -o "$work/upstream/$file"
    [[ $(git hash-object "$work/upstream/$file") == "$digest" ]]
done < <(jq -r '.tasks[0].source.module_files | to_entries[] | [.key, .value] | @tsv' "$plan")

module=package/fullconenat-nft
cp -a "$repo/packages/fullcone/fullconenat-nft" "$module"
cp "$work/upstream/patches/"*.patch "$module/patches/"
mv "$module/patches/020-preserve-conntrack-notifier.patch" "$module/patches/999-preserve-conntrack-notifier.patch"
sed -nE '/^PKG_(SOURCE_URL|SOURCE_DATE|SOURCE_VERSION|MIRROR_HASH):=/p' "$work/upstream/Makefile" > "$work/source"
[[ $(wc -l < "$work/source") == 4 ]]
sed -i -E '/^PKG_(SOURCE_URL|SOURCE_DATE|SOURCE_VERSION|MIRROR_HASH):=/d' "$module/Makefile"
sed -i "/^PKG_SOURCE_PROTO:=git/r $work/source" "$module/Makefile"
sed -i -E "s/^PKG_RELEASE:=[0-9]+$/PKG_RELEASE:=$BUILD_REVISION/" "$module/Makefile"

linux=$(jq -er .linux "$plan")
kernel_config=$(find build_dir -path "*/linux-$linux/.config" -type f)
grep -Fx 'CONFIG_NF_CONNTRACK_EVENTS=y' "$kernel_config"
test -s "$(dirname "$kernel_config")/Module.symvers"
grep -F "$(jq -er .vermagic "$plan")" include/kernel.mk
: > feeds.conf
printf 'CONFIG_ALL=n\nCONFIG_ALL_KMODS=n\nCONFIG_ALL_NONSHARED=n\nCONFIG_PACKAGE_kmod-nft-fullcone=m\n' > .config
make defconfig
test -f private-key.pem || openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
# Build the native dependency APKs so OpenWrt can verify the module's imported .ko files.
make -j"$(nproc)" -C package/kernel/linux TOPDIR="$PWD" V=s -f Makefile -f - fullcone-deps <<'MAKE'
fullcone-deps: $(PACK_kernel) $(PACK_kmod-nft-nat) $(PACK_kmod-nf-conntrack-netlink)
MAKE
# The official SDK supplies the configured kernel tree and symbol versions for external modules.
make -j"$(nproc)" -C "$module" TOPDIR="$PWD" V=s compile

mapfile -t apks < <(find bin -type f -name 'kmod-nft-fullcone-*.apk')
[[ ${#apks[@]} == 1 ]]
mkdir "$work/module"
staging_dir/host/bin/apk --allow-untrusted extract --no-chown --destination "$work/module" "${apks[0]}"
ko="$work/module/lib/modules/$linux/nft_fullcone.ko"
vermagic=$(modinfo -F vermagic "$ko")
[[ ${vermagic%% *} == "$linux" ]]
case $(jq -er .arch "$plan") in
    x86_64) readelf -h "$ko" | grep -Eq 'Machine:.*X86-64' ;;
    aarch64_generic) readelf -h "$ko" | grep -Eq 'Machine:.*AArch64' ;;
    *) exit 1 ;;
esac
cp "${apks[0]}" "$output/"
