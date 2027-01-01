# Aethersailor OpenWrt Package Feed

本源是由 Aethersailor 维护的第三方 APK 软件源，面向官方 OpenWrt 主线 SNAPSHOT，补充官方源尚未收录或更新滞后的软件包。 [OpenWrt 官方下载](https://downloads.openwrt.org/)

本源按架构发布签名索引，共用内容相同的 APK 文件。本源可与官方软件源同时启用，也可配合 `owut` 和允许使用本源的 Attended Sysupgrade（ASU）服务，在升级固件时保留插件。

安装新软件包或升级指定软件包时，如果多个已启用的软件源提供同名包，`apk` 默认优先选择可满足依赖和版本约束的较高版本。添加软件源后，可用 `apk policy 包名` 查看各来源的候选版本。

[软件源首页](https://aethersailor.github.io/openwrt-package-feed/) · [当前发布状态](https://aethersailor.github.io/openwrt-package-feed/release-state.json) · [签名公钥](keys/aethersailor-feed.pem)

## 通过 SSH 添加软件源

SNAPSHOT 索引路径为 `openwrt/apk/snapshots/packages/<架构>/packages.adb`。每个目录同时提供供 `owut` 读取的 `index.json`。

在官方主线 SNAPSHOT 上，以 `root` 登录后执行下列命令。命令按设备架构选择索引，并替换配置文件中本源的旧地址。

```sh
(
  set -e
  base='https://aethersailor.github.io/openwrt-package-feed'
  key=/etc/apk/keys/aethersailor-feed.pem
  list=/etc/apk/repositories.d/customfeeds.list
  . /etc/openwrt_release
  if [ "$DISTRIB_RELEASE" != SNAPSHOT ]; then
    printf '%s\n' '此软件源适用于官方 OpenWrt 主线 SNAPSHOT。' >&2
    exit 1
  fi
  url="$base/openwrt/apk/snapshots/packages/$DISTRIB_ARCH/packages.adb"
  wget -O /dev/null "$url"
  tmp_key=$(mktemp "${key}.XXXXXX")
  tmp_list=''
  trap 'rm -f "$tmp_key" "$tmp_list"' EXIT
  tmp_list=$(mktemp "${list}.XXXXXX")
  wget -O "$tmp_key" "$base/keys/aethersailor-feed.pem"
  printf '%s  %s\n' '7f3c86c80ac9b37a41874c8739df14bae73a004b6725b64c3b257719e31cd184' "$tmp_key" | sha256sum -c -
  if [ -f "$list" ]; then
    awk -v prefix="$base/" '{
        repo = ($1 ~ /^@/ ? $2 : $1)
        if (index(repo, prefix) != 1) print
    }' "$list" > "$tmp_list"
  fi
  printf '%s\n' "$url" >> "$tmp_list"
  chmod 644 "$tmp_key" "$tmp_list"
  mv -f "$tmp_key" "$key"
  mv -f "$tmp_list" "$list"
  apk update
)
```

以 Aurora 主题为例，查看可用版本和来源，然后安装。更新已安装的软件包时，可单独指定包名，例如 `apk upgrade luci-theme-aurora`。

```sh
apk policy luci-theme-aurora
apk add luci-theme-aurora
```

## FullCone

FullCone 收录在 SNAPSHOT 索引中，覆盖 `x86/64` 和 `rockchip/armv8`。每个目标采用与官方当前固件内核 ABI 匹配的一批构建。FullCone 版 `nftables-json` 和 `libnftnl11` 会和官方同名包一起参与 APK 选包。

1. 按前文添加通用源。
2. 运行 `apk list --installed --manifest kernel`，到[软件源首页的 FullCone 列表](https://aethersailor.github.io/openwrt-package-feed/#fullcone)核对目标和完整内核包版本。
3. 安装套装。

```sh
apk update
apk add --upgrade kmod-nft-fullcone libnftnl11 nftables-json \
    luci-app-fullcone luci-i18n-fullcone-zh-cn
```

规则启用、历史批次手动安装和回退见[上游说明](https://github.com/Aethersailor/openwrt-fullcone#openwrt-fullcone-nat)。

## 升级固件时保留插件

Attended Sysupgrade 会把目标版本、设备型号和要保留的软件包清单提交给 ASU 服务。服务端使用目标固件对应的 ImageBuilder，从可用软件源解析依赖，并把软件包安装到新的升级镜像中。刷写时，`sysupgrade` 将备份列表中的配置恢复到新系统，软件包和配置分别通过镜像和备份保留。[ASU 构建实现](https://github.com/openwrt/asu/blob/de08b1dd64e4ed9ebc8413cd67e9459892708213/asu/build.py)

### 安装升级工具

`owut` 提供 SSH 命令，`luci-app-attendedsysupgrade` 提供 LuCI 中的「系统 → 值守式系统升级」页面。`owut` 随 SNAPSHOT 索引发布。

刷新索引，查看 `owut` 候选版本，再安装或更新升级工具。

```sh
apk update
apk policy owut
apk add --upgrade owut luci-app-attendedsysupgrade luci-i18n-attendedsysupgrade-zh-cn
```

### 让 ASU 服务使用本源

路由器上的 `apk update` 成功后，ASU 服务仍需允许 ImageBuilder 访问本源。可通过 ASU 的 API 查看当前的 `server.repository_allow_list`。[OpenWrt ASU](https://sysupgrade.openwrt.org/api/v1/overview)

要在固件升级时保留本源中的插件，请部署自建 ASU，并在服务端 `asu.toml` 的 `repository_allow_list` 中加入下列 URL 前缀。保留白名单中的其他条目。保存后重启 ASU 服务和构建进程，使新配置生效。[ASU 部署说明](https://github.com/openwrt/asu) · [白名单实现](https://github.com/openwrt/asu/blob/de08b1dd64e4ed9ebc8413cd67e9459892708213/asu/repositories.py)

```toml
repository_allow_list = [
    "https://aethersailor.github.io/openwrt-package-feed/openwrt/apk/",
]
```

查看路由器当前使用的 ASU 地址。

```sh
uci get attendedsysupgrade.server.url
```

如需切换到已放行本源的 ASU，将示例地址换成实际服务地址后执行。

```sh
uci set attendedsysupgrade.server.url='https://asu.example.org'
uci commit attendedsysupgrade
```

### 在 owut 中启用额外软件源

设置 `repositories_mode=append` 后，`owut` 会把额外 APK 软件源和签名公钥提交给 ASU，构建时同时使用服务端默认源。检查请求中是否包含本源的 `packages.adb` URL、公钥和需要保留的插件。[owut 软件源处理](https://github.com/efahl/owut/blob/55ed17f8199719ad4c4f3ff6881b5648fae1f612/files/owut#L809-L927) · [请求字段](https://github.com/efahl/owut/blob/55ed17f8199719ad4c4f3ff6881b5648fae1f612/files/owut#L2053-L2084)

```sh
uci -q get attendedsysupgrade.owut >/dev/null ||
  uci set attendedsysupgrade.owut='owut'
uci set attendedsysupgrade.owut.repositories_mode='append'
uci commit attendedsysupgrade

owut check
owut blob
```

把本源配置和公钥加入固件升级备份列表，并确认下面的检查输出包含两个路径。插件在其他路径存放的数据也应按需备份。

```sh
for path in /etc/apk/repositories.d/customfeeds.list /etc/apk/keys/aethersailor-feed.pem; do
  grep -Fqx "$path" /etc/sysupgrade.conf 2>/dev/null ||
    printf '\n%s\n' "$path" >> /etc/sysupgrade.conf
done

sysupgrade -l | grep -E '^/etc/apk/(repositories\.d/customfeeds\.list|keys/aethersailor-feed\.pem)$'
```

确认目标版本正确、检查结果没有需要处理的缺包或降级后，请求构建并下载镜像。

```sh
owut download
```

下载和校验成功后，再执行安装。此命令会刷写固件并重启路由器。

```sh
owut install
```

构建前可通过 `owut blob` 核对提交给 ASU 的 SNAPSHOT 索引地址、公钥和目标固件版本。

### LuCI 会使用 repositories_mode 吗？

LuCI Attended Sysupgrade 和 `owut` 共用 `attendedsysupgrade.server.url`。OpenWrt 当前的 LuCI 页面自行向 ASU 提交请求，从 `owut` 配置中只读取根文件系统大小。启用 `repositories_mode=append` 后，请通过 `owut` 请求构建，它会提交额外软件源和公钥。[OpenWrt LuCI 源码](https://github.com/openwrt/luci/blob/85c7f60405d8f6dab5b2805151d9b334731ba0a3/applications/luci-app-attendedsysupgrade/htdocs/luci-static/resources/view/attendedsysupgrade/overview.js#L717-L746)

## 收录软件包

各架构可用的软件包和版本见[软件源首页](https://aethersailor.github.io/openwrt-package-feed/)。点开软件名称可查看用途、包名和上游仓库。

<details>
<summary>SubConverter-Extended · <code>subconverter-extended</code></summary>

面向多个代理客户端的订阅转换后端，支持 Mihomo Proxy Provider 和客户端原生远程资源。同步上游稳定版。[上游仓库](https://github.com/Aethersailor/SubConverter-Extended)

</details>

<details>
<summary>Rule-Bot Client · <code>luci-app-rule-bot-client</code></summary>

收集 Mihomo 中命中兜底规则 `MATCH` 的域名，默认保存在本地，可选发送到 Rule-Bot。同步上游稳定版。[上游仓库](https://github.com/Aethersailor/Rule-Bot-Client)

</details>

<details>
<summary>OpenClash · <code>luci-app-openclash</code></summary>

在 LuCI 中管理 Mihomo 代理及规则。同步项目发布的 dev APK。[上游仓库](https://github.com/vernesong/OpenClash) · [dev 包](https://github.com/vernesong/OpenClash/tree/package/dev)

</details>

<details>
<summary>OWUT · <code>owut</code></summary>

向 ASU 请求构建固件，并下载、校验和安装镜像。主线 SNAPSHOT 跟随 OpenWrt 官方 `master` 配方分支，以官方 SNAPSHOT SDK 生成 `noarch` APK。安装阶段直接调用 `sysupgrade`，避免配置备份耗时触发 `rpcd` 超时。ASU 请求由独立的 `curl` 进程处理，避免 `owut` 因混用不同版本的 `libubox` 卡在读取概览、查询构建状态或下载镜像。 [官方配方](https://github.com/openwrt/packages/tree/master/utils/owut) · [上游仓库](https://github.com/efahl/owut) · [构建工作流](.github/workflows/schedule-feed.yml)

</details>

<details>
<summary>Aurora · <code>luci-theme-aurora</code></summary>

支持深色和浅色模式的 LuCI 主题。使用上游发布的通用 APK。[上游仓库](https://github.com/eamonxg/luci-theme-aurora)

</details>

<details>
<summary>7Dollar · <code>luci-theme-7dollar</code></summary>

提供卡片式首页、分组菜单和深浅色模式的 LuCI 主题。同步上游发布的通用 APK。[上游仓库](https://github.com/itsmaiGe/luci-theme-7dollar)

</details>

<details>
<summary>Argon · <code>luci-theme-argon</code></summary>

同步原作者同一 Release 的主题和简中包 `luci-i18n-argon-config-zh-cn`。旧版独立设置插件的升级步骤见上游发布说明。 [上游发布](https://github.com/jerrykuku/luci-theme-argon/releases)

</details>

<details>
<summary>Vantage · <code>luci-theme-vantage</code>、<code>luci-app-vantage</code></summary>

LuCI 主题与仪表盘可分别安装。主题和仪表盘的简体中文包分别为 `luci-i18n-vantage-theme-zh-cn` 和 `luci-i18n-vantage-zh-cn`。同步上游发布的 APK。[上游仓库](https://github.com/anothaDev/luci-theme-vantage)

</details>

<details>
<summary>FM350-GL 模组管理 · <code>luci-app-fm350</code></summary>

在 LuCI 中管理 Fibocom FM350-GL 5G 模组。`aarch64_cortex-a53` 使用上游 APK。本仓库使用官方 OpenWrt SNAPSHOT SDK 补充上游暂缺的 `aarch64_generic` APK。 [上游仓库](https://github.com/LianXia233/luci-app-fm350) · [构建工作流](.github/workflows/schedule-feed.yml)

</details>

<details>
<summary>LuCI 蓝牙管理 · <code>luci-app-bluetooth</code></summary>

在 LuCI 中管理蓝牙适配器、设备配对和音频。本仓库为 `aarch64_generic`、`aarch64_cortex-a53` 和 `x86_64` 构建插件、简体中文包 `luci-i18n-bluetooth-zh-cn` 及依赖 `expect`、`bluez-alsa`、`bluez-alsa-utils`。蓝牙和音频内核模块来自设备固件对应的官方源。[上游仓库](https://github.com/sbwml/luci-app-bluetooth) · [构建工作流](.github/workflows/build-bluetooth.yml)

</details>

<details>
<summary>西瓜皮 V3 状态屏 · <code>luci-app-xgp-v3-screen</code></summary>

通过 `spidev` 驱动西瓜皮 V3 的板载 GC9307 屏幕，提供英文 LuCI 配置页。需要简体中文时可另装 `luci-i18n-xgp-v3-screen-zh-cn`。主包和语言包均由 `aarch64_generic` 索引提供。 [维护仓库](https://github.com/Aethersailor/xgp-v3-screen) · [源码快照](https://aethersailor.github.io/openwrt-package-feed/)

</details>

<details>
<summary>Argon ONE V3 风扇控制 · <code>luci-app-argononev3-fancontrol</code></summary>

在 LuCI 中管理 Raspberry Pi 5 的 Argon ONE V3 外壳风扇。同步上游的 `aarch64_cortex-a76` APK，仅适用于配有该外壳的设备。安装前请按上游说明启用 I²C，并安装 `i2c-tools`。[上游仓库](https://github.com/ciwga/luci-app-argononev3-fancontrol)

</details>

<details>
<summary>GPoint GNSS · <code>luci-app-gpoint</code></summary>

在 LuCI 中查看 GNSS 定位信息。支持 u-blox VK-172 接收器、Quectel EC25 / RM520N 和 Sierra Wireless EM7455 等设备。同步上游发布的通用 APK，完整型号清单见[上游仓库](https://github.com/Kodo-kakaku/luci-app-gpoint)。

</details>

<details>
<summary>Hiveton H5000M 风扇控制 · <code>luci-app-h5000m-fancontrol</code></summary>

在 LuCI 中查看温度并设置风扇曲线。同步上游发布的 APK 和简体中文包，适用于提供 `pwm-fan` 控制节点的 H5000M。固件保留设备树中的主动散热映射时，内核仍会参与调速。[上游仓库](https://github.com/FAN789/luci-app-h5000m-fancontrol)

</details>

<details>
<summary>AirPi AP3000M 风扇控制 · <code>luci-app-airpi-fancontrol</code></summary>

同步上游主包，由 `aarch64_cortex-a53` 索引提供。适用于使用硬件 PWM 的 AP3000M，例如 8 GB eMMC 版本。使用软件 GPIO PWM 的机型需要另行取得与固件内核 ABI 匹配的驱动。 [上游仓库](https://github.com/LianXia233/luci-app-airpi3000m-fancontrol)

</details>

<details>
<summary>鼎桥 MT5700M 模组管理 · <code>luci-app-mt5700m</code></summary>

同步上游的应用、简体中文包和 `mt5700m-transport`，三个包均由 `aarch64_cortex-a53` 索引提供。USB 内核模块来自目标固件对应的官方 SNAPSHOT 源。 [上游仓库](https://github.com/FAN789/luci-app-mt5700m)

</details>

<details>
<summary>MosDNS · <code>mosdns</code>、<code>luci-app-mosdns</code></summary>

同步上游归档中的 MosDNS 本体、LuCI、简体中文包、`geo2txt`、`v2ray-geoip` 和 `v2ray-geosite`，覆盖 `x86_64`、`aarch64_generic` 和 `aarch64_cortex-a53`。 [上游仓库](https://github.com/sbwml/luci-app-mosdns)

</details>

<details>
<summary>Cloudflare IP 优选与 Rill · <code>luci-app-cloudflare-ip</code></summary>

安装 `luci-app-cloudflare-ip` 时，APK 会一并安装同版本的 `cloudflare-ip-mark-exec`。原生优选可单独运行。需要辅助排序时，另装 `rill-runtime` 和 `rill-runtime-manager`。[CFI 上游](https://github.com/hello-yunshu/luci-app-cloudflare-ip) · [Rill 上游](https://github.com/hello-yunshu/rill-openwrt-packages)

| 软件包 | 收录架构 |
|---|---|
| CFI、Mark 执行器、Rill 管理组件 | `x86_64`、`aarch64_generic`、`aarch64_cortex-a53`、`aarch64_cortex-a72`、`aarch64_cortex-a76`、`arm_cortex-a7_neon-vfpv4`、`arm_cortex-a15_neon-vfpv4`、`arm_cortex-a9`、`arm_cortex-a9_vfpv3-d16`、`mips_24kc`、`mipsel_24kc` |
| Rill 运行时 | `x86_64`、`aarch64_generic`、`aarch64_cortex-a53`、`aarch64_cortex-a72`、`aarch64_cortex-a76`、`arm_cortex-a7_neon-vfpv4` |

每小时检查 [Yun 滚动 APK 索引](https://github.com/hello-yunshu/yun-openwrt-packages)，用[上游公钥](keys/yun/yun-feed.pem)验证索引并按索引校验包。CFI 和 Mark 同步更新，运行时和管理组件各自跟踪版本。上游暂时缺包或验证失败时保留上次成功发布的整组包。

设备可通过系统软件包管理器从本源升级。Rill 管理组件内置的更新功能要求匹配固件版本的 Yun 源和公钥，仅启用本源时可能显示 `feed-not-configured`。

</details>

<details>
<summary>Bandix · <code>luci-app-bandix</code></summary>

按设备或接口查看实时流量、连接和历史统计。同步核心服务 `bandix`、LuCI 界面和简体中文包。[核心服务](https://github.com/timsaya/openwrt-bandix) · [LuCI 界面](https://github.com/timsaya/luci-app-bandix)

</details>

<details>
<summary>Traffic Control · <code>luci-app-trafficctl</code></summary>

按设备查看流量，设置限速、流量整形和联网规则。同步 LuCI 界面、服务 `trafficctl`、简体中文包和 Telegram 扩展。[上游仓库](https://github.com/YusDyr/luci-app-trafficctl)

</details>

<details>
<summary>全能推送 · <code>luci-app-pushbot</code></summary>

向 Bark、企业微信等渠道发送路由器告警、设备上下线通知和定时报告。同步上游发布的主包和简体中文 APK。主包保留插件内的在线更新功能，安装时会添加上游的 APK 签名公钥。[上游仓库](https://github.com/zzsj0928/luci-app-pushbot)

使用 Bark 加密推送时，另装 `pushbot-bark-crypto`。本源同步上游 APK，并使用官方 OpenWrt SNAPSHOT SDK 补充上游暂缺的 `aarch64_generic` 包。 [加密组件上游仓库](https://github.com/zzsj0928/pushbot-bark-crypto)

</details>

<details>
<summary>Wi-Fi Calling Gateway · <code>luci-app-wificalling-gateway</code></summary>

按设备配置 Wi-Fi Calling 转发，并查看 ePDG 和 IPsec 连接信息。[上游仓库](https://github.com/smthdagg/luci-app-wificalling-gateway)

</details>

<details>
<summary>Firewall Live View · <code>luci-app-fwlive</code></summary>

在 LuCI 中实时查看和筛选防火墙日志。同步主包和简体中文包。[上游仓库](https://github.com/lucas-albers-lz4/fwlive)

</details>

<details>
<summary>NetMonitor · <code>luci-app-netmonitor</code></summary>

持续探测目标地址的网络延迟、丢包和连通性，并在 LuCI 中查看统计。同步主包和简体中文包。[上游仓库](https://github.com/LianXia233/luci-app-netmonitor)

</details>

<details>
<summary>Hiveton H5000M 网络模式 · <code>luci-app-h5000m-netmode</code></summary>

在 Hiveton H5000M 上切换有线 WAN 与 5G 的出口优先级。主包和简体中文包位于 `aarch64_cortex-a53` 索引。[上游仓库](https://github.com/FAN789/luci-app-h5000m-netmode)

</details>

<details>
<summary>Easy Setup · <code>luci-app-easy-setup</code></summary>

在 LuCI 的同一页面配置 WAN、无线网络和访客网络。[上游仓库](https://github.com/OppsError404/luci-app-easy-setup)

</details>

<details>
<summary>ModemData · <code>luci-app-modemdata</code></summary>

在 LuCI 中查看 4G / 5G 模组的连接状态、小区和信号参数。同步 `modemdata`、LuCI 界面和简体中文包。[上游仓库](https://github.com/4IceG/luci-app-modemdata)

</details>

<details>
<summary>SWFence · <code>luci-app-swfence</code></summary>

为 Nintendo Switch 和 Switch 2 配置局域网访问、互联网隔离和访问例外。同步防火墙服务 `swfence` 和 LuCI 界面。[上游仓库](https://github.com/byizmysh/SWFence)

</details>

<details>
<summary>SmartDNS · <code>smartdns</code></summary>

本仓库为主线 SNAPSHOT 构建 SmartDNS 本体和 WebUI，覆盖 `aarch64_generic` 与 `x86_64`。两个架构共用 LuCI 和简体中文 APK。 [构建工作流](.github/workflows/schedule-feed.yml)

</details>

<details>
<summary>ImmortalWrt 工具源码构建</summary>

以下软件包跟踪 ImmortalWrt 的源码。GitHub Actions 每小时检查相关源码，使用官方 OpenWrt SNAPSHOT SDK 构建发生变化的包，并验证其依赖。 [工具源码](https://github.com/immortalwrt/immortalwrt/tree/master/package/emortal) · [LuCI 源码](https://github.com/immortalwrt/luci/tree/master/applications) · [构建工作流](.github/workflows/schedule-feed.yml)

| 功能 | 软件包 | 软件包架构 |
| --- | --- | --- |
| CPU 调频 | `cpufreq`、`luci-app-cpufreq`、`luci-i18n-cpufreq-zh-cn` | `aarch64_generic` |
| CPU 状态辅助 | `autocore` | `aarch64_generic`、`x86_64` |
| LuCI 内存清理 | `luci-app-ramfree`、`luci-i18n-ramfree-zh-cn` | `aarch64_generic`、`x86_64` |

</details>

## 常见问题

| 现象 | 检查方法 |
| --- | --- |
| 添加时提示 404，或索引中找不到软件包 | 查看 `/etc/openwrt_release` 中的 `DISTRIB_RELEASE` 和 `DISTRIB_ARCH`，在软件源首页核对固件和架构索引。 |
| `apk update` 提示索引签名不可信 | 检查 `/etc/apk/keys/aethersailor-feed.pem` 是否存在，再核对公钥摘要。 |
| 安装时提示依赖缺失 | 检查官方软件源是否可用。内核模块需与当前固件的内核 ABI 一致。 |
| `owut` 提示 `Repository not allowed` | 用 `owut blob` 查看请求中的源地址，确认 ASU 白名单允许该地址。 |
| `owut` 报告不预期的缺包或降级 | 查看 `owut blob` 中的额外源和目标版本。部分版本的 `owut` 会读取 `/etc/apk/repositories.d/` 中的备份文件。确认属于备份的文件后，可移出该目录再检查。 |

公钥校验可用 `sha256sum /etc/apk/keys/aethersailor-feed.pem`。预期 SHA-256 为 `7f3c86c80ac9b37a41874c8739df14bae73a004b6725b64c3b257719e31cd184`。

停用本源时，从 `/etc/apk/repositories.d/customfeeds.list` 删除本源的 URL，再运行 `apk update`。

## 同步与发布

普通包在每小时的第 41 分钟检查上游源码、构建配方和发布产物。实际构建时，base 跟随已验证 SDK 的目标提交，其他官方 feeds 按同批 `feeds.buildinfo` 固定提交，只拉取当前配方所需的 feeds。SmartDNS 的 LuCI 应用和中文包可以独立打包，两个架构共用一份。

ASU 主机每 5 分钟读取两个目标的官方 SNAPSHOT 内核 ABI。如果签名软件源缺少匹配模块，主机通过仅获本仓库 Actions 写权限的 GitHub App 触发 FullCone 工作流。同一批构建在途时复用该任务，失败后逐步延长重试间隔。GitHub 每 12 小时也独立检查 FullCone 源码、补丁和内核 ABI。已构建的 ABI 产物保存在仓库 Release 中。[定时器](deploy/openwrt-feed-abi.timer) · [构建清单](builds.json)

自建 ASU 收到使用本源并请求 FullCone 模块、LuCI 应用或翻译的 SNAPSHOT 请求后，会在启动 ImageBuilder 前核对目标 ABI。模块尚未就绪时，客户端可以用原请求编号继续查询，服务端每分钟重试一次，最多重试 45 次。等待期间构建进程可以处理其他请求。客户端明确指定的固件修订和软件包版本仍按原请求校验。[ASU 集成补丁](deploy/asu/fullcone-wait.patch)

软件包、目录配置或发布程序有变更时才重建软件源。单个来源暂时不可用时，其他来源照常更新。已有的软件包继续提供最近一次验证成功的版本，首次接入的来源等到首次验证成功再收录。下一轮检查会自动重试。 [最近的检查记录](https://github.com/Aethersailor/openwrt-package-feed/actions/workflows/publish-feed.yml)

发布器用仓库公钥验证线上 `release-state.json` 的分离签名 `release-state.sig`，再按清单中的 SHA-256 复用文件。上游归档变化或缓存文件校验失败时，会重新下载并校验上游归档。首次建立可信状态时需要所有配置来源可用。各架构共享内容相同的 APK；在 Pages 容量允许的范围内，软件源还保留上一代被替换的 APK，方便已取得旧索引的设备完成下载。

FullCone 与普通包独立构建。同轮更新时，FullCone 配套包就绪即可签名并提交 Pages 发布。两个目标可以并行使用各自的官方 SDK，只有模块需要更新时，直接使用 SDK 的内核配置和符号表构建外置模块，并由 OpenWrt 检查依赖、生成 APK。各批次共用一个串行的签名索引发布流程。[构建工作流](.github/workflows/build-snapshot.yml) · [索引发布工作流](.github/workflows/publish-feed.yml)

索引发布工作流也接受外部 Release 通知和手动刷新。蓝牙提供三个架构的 [r2 包组](https://github.com/Aethersailor/openwrt-package-feed/releases/tag/bluetooth-af349573a06e4c87)。源码、许可证和构建记录见[软件源首页](https://aethersailor.github.io/openwrt-package-feed/)及各上游项目。

软件包构建、回归测试和 Pages 发布使用 GitHub 托管运行器。发布程序或测试变更时，[回归工作流](.github/workflows/test-feed.yml) 使用临时软件源验证故障隔离和自动恢复。公开仓库连续 60 天无活动时，GitHub 会停用定时工作流，届时可在仓库的 Actions 页面重新启用。[GitHub 定时任务说明](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)
