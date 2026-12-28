#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
source "$repo/scripts/sdk-feeds.sh"
work=$(mktemp -d "$RUNNER_TEMP/smartdns-sdk.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
sdk="$work/sdk"
feed="$work/packages"
output=$1
mkdir -p "$sdk" "$feed" "$output"

arch=$(jq -r .arch <<< "$BUILD")
recipe=$(jq -r .recipe <<< "$SOURCES")
luci=$(jq -r .luci.commit <<< "$SOURCES")
core_revision=$(jq -r .core.revision <<< "$SOURCES")
ui_version=$(jq -r '.ui | "\(.version)-r\(.revision)"' <<< "$SOURCES")
luci_revision=$(jq -r .luci.revision <<< "$SOURCES")
po_version_prefix=$(jq -r '.luci.po_version_prefix // ""' <<< "$SOURCES")
components=$(jq -r '.components | join(" ")' <<< "$BUILD")
native=false; ui=false; build_luci=false
for component in $components; do
    case $component in
        core) native=true ;;
        ui) native=true; ui=true ;;
        luci) build_luci=true ;;
    esac
done

tar --zstd -xf "$OPENWRT_SDK" -C "$sdk" --strip-components=1

feeds=(base)
packages=()
if $native; then
    feeds+=(packages)
    packages+=(smartdns)
    mkdir "$feed/smartdns"
    makefile="$feed/smartdns/Makefile"
    curl -fLsS --retry 3 "https://raw.githubusercontent.com/pymumu/openwrt-smartdns/$recipe/Makefile" -o "$makefile"
    # Use the Snapshot SDK's Rust toolchain and keep libstd linked into the plugin.
    sed -i -e "s/^PKG_RELEASE:=.*/PKG_RELEASE:=$core_revision/" \
        -e '/^PKG_BUILD_DEPENDS:=PACKAGE_smartdns-ui:rust\/host *$/d' \
        -e 's|^include $(TOPDIR)/feeds/packages/lang/rust/rust-package\.mk$|include $(INCLUDE_DIR)/rust-package.mk|' \
        -e '/^include $(INCLUDE_DIR)\/rust-package\.mk$/i RUST_PREFER_DYNAMIC:=0' \
        -e "/^define Package\/smartdns-ui$/a\  VERSION:=$ui_version" "$makefile"
    if $ui; then
        # The plugin's build.rs generates its bindings with the Rust library and libclang.
        sed -i -e '/^\s*cargo install --force --locked bindgen-cli\s*$/d' \
            -e 's/npm install --prefix/npm ci --prefix/' "$makefile"
        mkdir "$feed/smartdns/patches"
        cp "$repo"/patches/smartdns-ui/*.patch "$feed/smartdns/patches/"
    fi
fi
if $build_luci; then
    feeds+=(luci)
    packages+=(luci-app-smartdns)
    mkdir "$feed/luci-app-smartdns"
    git -C "$feed/luci-app-smartdns" init --quiet
    git -C "$feed/luci-app-smartdns" fetch --quiet --depth=1 https://github.com/pymumu/luci-app-smartdns.git "$luci"
    git -C "$feed/luci-app-smartdns" -c advice.detachedHead=false checkout --quiet --detach FETCH_HEAD
    luci_makefile="$feed/luci-app-smartdns/Makefile"
    sed -i "s/^PKG_RELEASE:=.*/PKG_RELEASE:=$luci_revision/" "$luci_makefile"
    {
        printf 'PKG_PO_VERSION = $(if $(DUMP),x,%s$(strip $(call findrev)))\n' "$po_version_prefix"
        cat "$luci_makefile"
    } > "$work/luci-app-smartdns.mk"
    mv "$work/luci-app-smartdns.mk" "$luci_makefile"
fi

cd "$sdk"
OPENWRT_SDK_FEEDS=$(jq -er '.sdk.feeds' <<< "$BUILD")
write_sdk_feeds "${feeds[@]}"
# Local recipes take precedence over same-named packages in the official feeds.
sed -i "1i src-link smartdnsbuild $feed" feeds.conf
./scripts/feeds update -a
./scripts/feeds install -p smartdnsbuild "${packages[@]}"
if $build_luci; then ./scripts/feeds install -p luci luci-base; fi

select_package() {
    printf 'CONFIG_PACKAGE_%s=m\n' "$1" >> .config
}

touch .config
sed -i -E '/^CONFIG_ALL(=|_)/d; /^CONFIG_PACKAGE_(smartdns|luci-app-smartdns|luci-i18n-smartdns-)[^=]*=/d' .config
printf '%s\n' 'CONFIG_ALL=n' 'CONFIG_ALL_KMODS=n' 'CONFIG_ALL_NONSHARED=n' >> .config
$native && select_package smartdns

if $ui; then
    select_package smartdns-ui
    export NEXT_TELEMETRY_DISABLED=1
fi
if $build_luci; then
    select_package luci-app-smartdns
    select_package luci-i18n-smartdns-zh-cn
    printf '%s\n' 'CONFIG_LUCI_LANG_zh_Hans=y' >> .config
fi

make defconfig
if $native; then
    make -j"$(nproc)" V=s package/feeds/smartdnsbuild/smartdns/compile
fi
if $build_luci; then
    make -j"$(nproc)" V=s package/luci-base/host/compile
    test -x staging_dir/hostpkg/bin/po2lmo
    test -f private-key.pem || openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
    make -C package/feeds/smartdnsbuild/luci-app-smartdns TOPDIR="$PWD" V=s \
        CONFIG_PACKAGE_luci-app-smartdns=m CONFIG_PACKAGE_luci-i18n-smartdns-zh-cn=m compile
fi

package_dir="bin/packages/$arch/smartdnsbuild"
case " $components " in
    *" core "*) cp "$package_dir"/smartdns-[0-9]*.apk "$output/" ;;
esac
case " $components " in
    *" ui "*) cp "$package_dir"/smartdns-ui-*.apk "$output/" ;;
esac
case " $components " in
    *" luci "*) cp "$package_dir"/luci-app-smartdns-*.apk \
        "$package_dir"/luci-i18n-smartdns-zh-cn-*.apk "$output/" ;;
esac
