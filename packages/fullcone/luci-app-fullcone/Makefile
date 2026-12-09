# SPDX-License-Identifier: Apache-2.0

include $(TOPDIR)/rules.mk

LUCI_TITLE:=LuCI configuration for FullCone NAT on OpenWrt
LUCI_DEPENDS:=+luci-base +luci-app-firewall +firewall4 +kmod-nft-fullcone
LUCI_PKGARCH:=all
PKG_LICENSE:=Apache-2.0

define Package/luci-app-fullcone/conffiles
/etc/config/fullcone
endef

include $(TOPDIR)/feeds/luci/luci.mk

# call BuildPackage - OpenWrt buildroot signature
