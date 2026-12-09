#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
plan=$1
output=$2
work=$(mktemp -d "${RUNNER_TEMP:?}/fullcone-sdk-XXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/sdk" "$work/local"
tar --zstd -xf "$OPENWRT_SDK" --strip-components=1 -C "$work/sdk"
cd "$work/sdk"
commit=$(jq -er .commit "$plan")
targets=()
packages=()

{
    printf 'src-git --root=package base https://github.com/openwrt/openwrt.git^%s\n' "$commit"
    jq -r .feeds "$plan" | awk '$2 == "packages" || $2 == "luci"'
    printf 'src-link fullcone %s\n' "$work/local"
} > feeds.conf

if upstream=$(jq -er '.tasks[].source.immortal // empty' "$plan" | head -1) && [[ -n $upstream ]]; then
    mkdir "$work/immortal"
    curl -fsSL --retry 3 "https://codeload.github.com/immortalwrt/immortalwrt/tar.gz/$upstream" |
        tar -xz --wildcards --strip-components=1 -C "$work/immortal" -- \
            '*/package/network/utils/fullconenat-nft/*' \
            '*/package/libs/libnftnl/patches/*fullcone*.patch' \
            '*/package/network/utils/nftables/patches/*fullcone*.patch'
fi

selected() {
    jq -e --arg name "$1" 'any(.tasks[]; .name == $name)' "$plan" >/dev/null
}

if selected fullcone-module; then
    cp -a "$repo/packages/fullcone/fullconenat-nft" "$work/local/"
    module="$work/local/fullconenat-nft"
    upstream="$work/immortal/package/network/utils/fullconenat-nft"
    cp "$upstream/patches/"*.patch "$module/patches/"
    mv "$module/patches/020-preserve-conntrack-notifier.patch" "$module/patches/999-preserve-conntrack-notifier.patch"
    sed -nE '/^PKG_(SOURCE_URL|SOURCE_DATE|SOURCE_VERSION|MIRROR_HASH):=/p' \
        "$upstream/Makefile" > "$work/module-source"
    [[ $(wc -l < "$work/module-source") == 4 ]]
    sed -i -E '/^PKG_(SOURCE_URL|SOURCE_DATE|SOURCE_VERSION|MIRROR_HASH):=/d' "$module/Makefile"
    sed -i "/^PKG_SOURCE_PROTO:=git/r $work/module-source" "$module/Makefile"
    version=$(jq -er .linux "$plan")
    vermagic=$(jq -er .vermagic "$plan")
    grep -F "$vermagic" include/kernel.mk
    config=$(find build_dir -path "*/linux-$version/.config" -type f)
    grep -Fx 'CONFIG_NF_CONNTRACK_EVENTS=y' "$config"
    sed -i -E "s/^PKG_RELEASE:=[0-9]+$/PKG_RELEASE:=$BUILD_REVISION/" "$module/Makefile"
    packages+=(fullconenat-nft)
    targets+=(package/fullconenat-nft/compile)
fi

if selected fullcone-luci; then
    if ! selected fullcone-module; then
        cp -a "$repo/packages/fullcone/fullconenat-nft" "$work/local/"
        packages+=(fullconenat-nft)
    fi
    cp -a "$repo/packages/fullcone/luci-app-fullcone" "$work/local/"
    # LuCI's native timestamps must not depend on when an SDK was unpacked.
    relative=packages/fullcone/luci-app-fullcone
    read -r timestamp commit_id < <(git -C "$repo" log -1 --format='%ct %h' -- "$relative")
    printf -v luci_version '%s.%05d~%s' "$(date -u -d "@$timestamp" '+%y.%j')" "$((timestamp % 86400))" "$commit_id"
    sed -i "/^include .*\/luci.mk/i PKG_SRC_VERSION:=$luci_version\nPKG_PO_VERSION:=$luci_version" \
        "$work/local/luci-app-fullcone/Makefile"
    packages+=(luci-app-fullcone)
    targets+=(package/luci-app-fullcone/compile)
fi

./scripts/feeds update -a
[[ $(git -C feeds/base rev-parse HEAD) == "$commit" ]]
if selected fullcone-nft; then
    for path in libs/libnftnl network/utils/nftables; do
        mkdir -p "feeds/base/$path/patches"
        cp "$work/immortal/package/$path/patches/"*fullcone*.patch "feeds/base/$path/patches/"
        sed -i -E "s/^PKG_RELEASE:=[0-9]+$/PKG_RELEASE:=$BUILD_REVISION/" "feeds/base/$path/Makefile"
    done
    recipe=feeds/base/libs/libnftnl/Makefile
    if ! grep -Fqx 'PKG_FIXUP:=autoreconf' "$recipe"; then
        sed -i '/^PKG_RELEASE:=/a PKG_FIXUP:=autoreconf' "$recipe"
    fi
    packages+=(libnftnl nftables)
    targets+=(package/libnftnl/compile package/nftables/compile)
fi
./scripts/feeds update -i
./scripts/feeds install "${packages[@]}"

cat > .config <<'EOF'
CONFIG_ALL=n
CONFIG_ALL_KMODS=n
CONFIG_ALL_NONSHARED=n
EOF
if selected fullcone-module; then printf 'CONFIG_PACKAGE_kmod-nft-fullcone=m\n' >> .config; fi
if selected fullcone-nft; then printf 'CONFIG_PACKAGE_libnftnl=m\nCONFIG_PACKAGE_nftables-json=m\n' >> .config; fi
if selected fullcone-luci; then
    printf 'CONFIG_PACKAGE_luci-app-fullcone=m\nCONFIG_PACKAGE_luci-i18n-fullcone-zh-cn=m\nCONFIG_LUCI_LANG_zh_Hans=y\n' >> .config
fi
make defconfig
make -j"$(nproc)" V=s "${targets[@]}"

while read -r name; do
    mapfile -t candidates < <(find bin -type f -name "$name-[0-9]*.apk")
    [[ ${#candidates[@]} == 1 ]]
    if [[ $name == kmod-nft-fullcone ]]; then
        mkdir "$work/module"
        staging_dir/host/bin/apk --allow-untrusted extract --no-chown --destination "$work/module" "${candidates[0]}"
        module="$work/module/lib/modules/$version/nft_fullcone.ko"
        test -s "$module"
        module_vermagic=$(modinfo -F vermagic "$module")
        [[ ${module_vermagic%% *} == "$version" ]]
        case $(jq -r .arch "$plan") in
            x86_64) readelf -h "$module" | grep -Eq 'Machine:.*X86-64' ;;
            aarch64_generic) readelf -h "$module" | grep -Eq 'Machine:.*AArch64' ;;
            *) exit 1 ;;
        esac
    fi
    cp "${candidates[0]}" "$output/"
done < <(jq -r '.tasks[].outputs[]' "$plan")
