# 安装与升级

[English](installation_en.md) · [返回首页](../README.md) · [部署流程与验收](../deploy/README.md)

**日常使用和生产部署推荐最新稳定 Release**，首次安装后可用 `cc-remote update`
一键更新到最新稳定版，详见 [后续更新](#后续更新)。需要开发调试或验证尚未发布的功能时，
使用测试通过的源码快照。已发布包的功能和协议以对应 tag 为准，可能不包含当前源码分支的更新。
本文提供安装路径，[deploy/README.md](../deploy/README.md) 负责 staging、激活、回滚与
验收约定。既有自定义服务保留原来的运行用户、私有配置和安装布局。

[Release 安装](#release-install) · [源码部署](#source-install)

<a id="release-install"></a>

## 从 GitHub Release 安装

先看[发布页](https://github.com/muggle-stack/cc-remote/releases/latest)上的版本和校验信息，选择与你的情况对应的入口。
以下向导适用于包含“首次安装”命令的新版 Release。早期版本请看对应标签的指南。

| 你的情况 | 从哪里开始 |
|---|---|
| 只是想在电脑上试试 | 在电脑运行发布页的向导，选择「本机体验」，[无需 VPS 或域名](#local-preview) |
| 还没有服务器 | 在 Linux 服务器上运行发布页的整段命令，选择「部署服务器」。输入域名和网页登录口令 |
| 已经能登录网页 | 点「设备中心 → 添加设备 → 安装并配对 → 复制安装命令」，在目标电脑运行。终端提示时再点「生成配对码」 |
| 已经配对、升级或迁移 | 不要重复配对。先看[更新与迁移](#后续更新) |

发布页和设备中心给出的命令均会下载并校验固定版本的安装脚本。每台机器只需粘贴一整段。
安装器自动选择系统和架构。首次下载 Python 和依赖需要网络，网络受限时可用[本地安装包或镜像](#下载源配置)。

### 手动选择版本与安装方式

正式版把 Relay 和 Wrapper 拆成按系统/架构构建的独立包。Relay 包只含后端和已构建
Web，Wrapper 包只含本机控制端；两者都自带 `uv`，安装时创建托管的 Python 3.13
环境。用户不需要 clone 仓库、安装 Node 或在服务文件里粘贴 token。

支持矩阵：

| 角色 | 系统 | 架构 | 常驻方式 |
|---|---|---|---|
| Relay | Ubuntu 22.04+ / Debian 12+ | x86_64、arm64 | systemd + Caddy |
| Wrapper | macOS | Intel、Apple Silicon | 当前用户 LaunchAgent |
| Wrapper | glibc Linux + systemd 或已有 Supervisor（推荐 Ubuntu 22.04+ / Debian 12+） | x86_64、arm64 | 指定用户的 systemd / Supervisor 服务 |

### 1）下载并校验引导脚本

在 GitHub Release 页面确认版本与 release attestation，再在待安装机器的空目录下载同一版本的
`install.sh` 和 `SHA256SUMS`。先将 `CC_REMOTE_VERSION` 设为已发布的版本号（不含开头的 `v`）。
校验必须显示 `install.sh: OK`，否则停止并检查版本和文件。

```bash
: "${CC_REMOTE_VERSION:?请先设置已发布的版本号}"
release_base="https://github.com/muggle-stack/cc-remote/releases/download/v${CC_REMOTE_VERSION}"
curl -fLO "$release_base/install.sh"
curl -fLO "$release_base/SHA256SUMS"

# Linux
grep ' install.sh$' SHA256SUMS | sha256sum -c -
# macOS 改用：
# grep ' install.sh$' SHA256SUMS | shasum -a 256 -c -
chmod +x install.sh
```

引导脚本检测 OS/CPU，只下载对应角色包，并在解压和执行前校验该包的 SHA-256。

### 2）VPS 安装 Relay

先把域名 A/AAAA 记录指向 VPS，并放行 80/443，然后运行：

```bash
./install.sh relay --domain remote.example.com
```

Linux 上脚本会自行请求 `sudo`。首次安装会交互要求一个至少 16 字符的网页登录口令，
自动生成 Relay 密钥，安装 Caddy/systemd，并在 `/opt/cc-remote/releases/` 中完成
不可变 staging、原子 `current` 切换和失败回滚。已有
`/opt/cc-remote/.env` 会原样保留。

如果还要通过 LAN/Tailscale IPv4 地址直连同一台 Relay，首次安装时显式开启：

```bash
./install.sh relay --domain remote.example.com --allow-private-origins
```

这会让 Relay 监听 `0.0.0.0:8765`，公网域名仍由 Caddy 提供 HTTPS。端口 8765
会出现在所有 IPv4 网卡上，必须用主机防火墙只允许可信 LAN/Tailscale 对端。
已有安装仍保留 `.env`；要开启该模式，先手动把其中的
`RELAY_HOST=0.0.0.0` 和 `ALLOW_PRIVATE_ORIGINS=1` 一起设置，再用相同参数升级。

打开 `https://remote.example.com/` 登录，在顶部「设备中心」选择「添加设备」。
先不要生成配对码。

### 3）接入运行 Codex 或 Claude 的电脑

在电脑上登录要用的引擎。只用 Codex 就不需要安装 Claude Code。
使用 Claude 时，默认路径为 `~/.local/bin/claude`，自定义路径请在服务配置中设置绝对路径 `CLAUDE_BIN`。
安装时不执行用户的引擎命令来探测登录状态，具体可用性由设备端检查。

直接复制网页上的安装命令。如果已在这台电脑上单独下载并校验新版脚本，也可以手工执行：

```bash
bash install.sh wrapper --relay https://remote.example.com --name "我的电脑"
```

等终端提示输入时，回到网页按「生成配对码」，粘贴到终端。输入时不会显示字符。
默认有效期 10 分钟，配对码只能使用一次。输错或过期后，在同一次安装中最多可尝试 3 次。
自动化仍可显式传入 `--pair CODE`，避免把带码的命令存入日志或共享记录。
安装完成后，到设备中心确认设备在线，选择已登录的引擎。可在独立终端用 `cc-remote update --check` 核对安装登记。

macOS 必须以当前桌面用户运行，安装器创建用户 LaunchAgent；Linux 会请求 `sudo`，
但 Wrapper 和所有模型/工具子进程仍以发起安装的普通用户运行。设备长凭据只写入
`0600` 私有配置：macOS 为 `~/.cc-remote/device.json`，Linux 为
`/etc/cc-remote/device.env`；不会进入 plist、systemd unit 或 release 目录。

Codex 默认准备好本机共享连接：终端和 cc-remote 选择同一账号时，可以连接同一个
会话服务。安装或升级激活后会逐个账号检查 CLI、服务版本和实际连接，并显示结果。
已有服务直接复用，安装前已打开的独立终端会话不会强行迁移；等任务结束后重新打开。
如果缺少 CLI、版本不一致或连接失败，会明确提示，不会为了修复连接而重启正在工作的
Codex。已有的 `CC_REMOTE_CODEX_DAEMON=off` 设置也会保留。
默认共享模式连接失败时会报错，不会悄悄另起一个独立会话服务。

这个检查不发送模型消息。它使用服务环境中的 `codex`；你的 shell 别名、额外参数和
已打开终端的实际连接仍需按[共享验收](../deploy/README.md#codex-code-shared-control-plane-acceptance)
确认。多账号需选择相同的 `CODEX_HOME`；Claude 原生 CLI 与 Codex App 不会自动接入。

#### macOS 可选的 DSH 桌面共享与 Web 自动接管

首次交互配对时，检测到 DSH Desktop 或命令行工具会询问是否允许接入 DSH。
按回车接受推荐选项，输入 `n` 保留原设置并跳过接入。自动化安装仅在显式传入
`--dsh-handoff` 时启用。Desktop 和 Web Host 必须同为 `0.3.0-rc.4` 或同为 `0.4.0-rc.2`。
全新安装默认选用 0.4.0-rc.2。升级已有的 DSH 前，先按[迁移说明](dsh-integration.md#upgrading-to-04)停写备份并验证配置。
只装了 Desktop 也可以接入。新建 Web 服务时先复用兼容的 npm 版 DSH CLI 和 Node.js，
缺少时从 nodejs.org 和 registry.npmjs.org 下载并校验专用版本，放在 Wrapper 私有目录。
不会改变全局命令或复制登录凭据。尚未登录时请使用 DSH 原生登录。官方侧聊插件仍需按需启用。
已使用标准安装器配对的电脑可以直接运行以下命令，后续常规升级保留选择。

```bash
bash install.sh wrapper --dsh-handoff
```

安装器会复用可确认归属的本机 Web 服务，或新建一个仅监听本机的用户服务。
没有 Desktop 时可独立使用 Web。Desktop 已打开时，等任务结束后完全退出再打开一次。
接管保留会话历史，中断的请求不会自动重发。安装器无法确认服务空闲时会保留原配置，
并提示稍后重试。请单独核对终端输出中的 DSH 验证结果。
详见[接管条件和恢复](dsh-integration.md#installer-managed-handoff)。

<a id="local-preview"></a>

### 仅本机体验

在 Mac 或 glibc Linux 的普通用户终端中运行发布页向导，选择「本机体验」。
也可以用已校验的新版脚本执行 `bash install.sh local`。只监听 `127.0.0.1` 的随机端口，
网址和临时登录口令显示在当前终端。按 Ctrl+C 停止。无需配对，不安装系统服务，不供手机或外网直接访问。

体验会使用本机真实的 CLI、账号和文件，启动目录就是初始工作目录。请在可信目录启动。
状态保存在 `~/.cc-remote/local-preview`，退出不会删除原生会话和工作文件。
Mac 也会下载同版本的 Linux Relay 包，仅使用其中的网页和跨平台依赖清单，执行文件使用本机 Wrapper 包。

在网络良好时可提前准备离线体验目录。指定一个新目录，保留其完整内容和路径：

```bash
bash install.sh local --prepare "$HOME/cc-remote-preview"
bash "$HOME/cc-remote-preview/install.sh" local --offline
```

离线模式复用本机预备的安装包、Python 和依赖缓存。模型调用仍受各引擎网络要求限制。
此方式不包含 VPS 的系统软件源、域名或证书配置。

### 后续更新

<a id="managed-migration"></a>

标准 Release 安装（macOS LaunchAgent、Linux systemd）会自动登记安装并配置网页更新，
保留已有的禁用策略。网页提示系统认证时在设备上完成。若提示「当前设备需手动更新」，
源码或容器按原方式更新，[旧 Linux 服务可核对迁移条件](#linux-旧安装迁入更新器)。
已有服务请先确认原目录和启动方式，不要重复安装或替换凭据。仅更新服务器和网页不会改动设备端。

包含管理命令的新安装器会注册 `cc-remote`：macOS 位于 `~/.local/bin/cc-remote`，
Linux 位于 `/usr/local/bin/cc-remote`。macOS 需把 `~/.local/bin` 加到 `PATH`。
首次安装完成后，在独立终端或 SSH 中运行：

```bash
cc-remote update --check   # 只查版本，不下载安装包或重启服务
cc-remote update           # 更新本机，有现成服务器管理授权时同时处理 VPS
```

`--version` 可选择一个已发布的准确版本，不执行降级。若同机安装了两个角色，
加 `--role relay` 或 `--role wrapper`。Linux 自动请求 `sudo`，并保留安装时的
Wrapper 服务用户；macOS 以原桌面用户运行。高于当前版本的正式版可以发起升级，
协议变化自动处理。设备更新会检查已配对 VPS 的版本，有已授权的 SSH 入口时先处理
服务器更新。服务器暂时不可达或设备没有服务器更新授权时，本机可以独立安装。
服务器和其他设备通过各自的维护入口继续升级，版本兼容后恢复聊天。

首次需要从设备升级 VPS 时，指定一次已有管理权限的 SSH 主机，成功后保存供后续使用：

```bash
cc-remote update --relay-ssh operator@relay-host
```

也可以使用 `~/.ssh/config` 中的别名。该 SSH 账号需要能通过 `sudo -n` 运行服务器的
托管更新器和 systemd；Linux 设备使用安装登记的服务用户连接 SSH。不会把设备配对
凭据当作服务器管理权限，也不会复制 SSH 私钥。VPS 更新由独立 systemd 任务运行；
已提交的服务器事务会先核实结果，连接断开后再次执行命令只核查
`upstream-update.json` 记录的同一事务，不重复启动安装。失败时按记录中的 unit 查看
日志与回滚结果。

更新错误会标明失败阶段（发布文件下载、Relay 健康/版本检查或 SSH 提交），并区分
DNS、TLS、连接超时、SSH 认证和 sudo 权限等原因。按提示检查自己的网络、代理、
证书或管理权限；更新器不会修改代理规则、选择节点或关闭 TLS 校验。
预检查失败会明确显示旧服务和数据未改变；实际进入激活后，才报告回滚结果。

新版远端启动器在 `/opt/cc-remote/update-jobs/` 保存私有启动回执。同一个任务的首次
提交和重试共用锁与任务 ID：SSH 在送达前失败，可以再次执行更新完成提交；任务已收到
则只继续跟踪。启动回执存在但 systemd 任务消失时，仍须检查原任务日志和回滚状态。
旧版生成、没有服务端回执的未完成记录也不能仅凭任务不存在就自动清除；按错误中给出
的 `systemctl`、`journalctl` 和公网版本检查核实后再处理，保留原记录供追溯。

从 v4.0.1 首次升级时，旧命令尚不认识 `--relay-ssh`，但下载的新安装器同样会先
检查 VPS。交互终端缺少 SSH 配置时会提示输入已有管理主机；自动化可在 Mac 使用
`CC_REMOTE_RELAY_SSH=operator@relay-host cc-remote update`，Linux 使用
`sudo CC_REMOTE_RELAY_SSH=operator@relay-host cc-remote update`。连接信息验证后保存，
无需每次填写。直接运行新 Wrapper 安装器升级也会进行这个检查，并支持
`--relay-ssh` 和 `--allow-protocol-change`。

命令校验 SHA-256、安装包路径、平台和版本，随后复用原安装器的不可变切换、状态快照
与失败回滚；保留账号、配对和外部配置，不会重新配对。同版本不重启服务，重复更新会被
锁住，激活失败不会自动重试。日常升级保留独立 Claude 服务。更新使用预构建 Web 与
锁定依赖，不在用户机器上执行 CI、pytest 或 Node 构建；Electron 本体另行更新。
真正升级 Wrapper 后会显示上述 Codex 连接检查结果；`--check` 不触发配置或本地验收。
升级前先等待进程内 Claude、BTW 和排队消息处理结束。受管理的独立 Claude 服务更换 SDK 时，
更新器等实际工作收尾后配套切换两个服务，并验证握手。空闲驻留会话可按原 ID 恢复。
旧更新器需要先安装同 SDK 的兼容版，独立服务本地协议变化或自定义服务按
[Claude 服务指南](claude-session-service.md) 处理。

v4.0.10 起，安装器会在切换前记录旧版代码、服务配置和私有状态快照；新版本通过验收后，
保留当前版本及上一版完整回滚资料，通过 `deploy/cleanup.py` 清理有记录的更早版本。
独立 Claude 服务、Codex daemon、进程工作目录、打开文件或保留版本的符号链接仍引用的
旧文件会继续保留，不为清理重启任务。来源不明、权限不足、验收失败或事务未完成时保留
文件并告警；清理失败不会撤销已完成的升级。再次执行同版本 `cc-remote update` 会在
重新验活、读取原生 Codex 配置后重试安全清理，`--check` 始终不清理。
记录位于安装根目录的 `.release-generations.json`、`rollback-config/` 和 `rollback-data/`。
原有未知备份不会按文件名猜测后删除。**v4.0.10 开始提供自动清理**，即使升级由旧版更新命令发起也会使用新规则。
服务通过 shell 命令、Python 模块等间接启动而无法确定依赖时，会保留更多旧版本；
需按部署文档人工核对清理清单。v4.0.9 及更早版本仍不自动清理。

更新维护通道独立于聊天协议。服务器先升级后，旧设备仍可以检查和执行升级。
`--version` 固定目标版本，`--allow-protocol-change` 保留为旧调用者的兼容参数。
更新完成后重新加载 Web/PWA。已安装的旧更新器继续执行其原有规则，首次接入这套流程
可使用已校验的新 Release `install.sh` 直接运行新安装器，或在独立终端为旧命令加上
`--allow-protocol-change` 完成一次过渡。

管理命令和应用内更新共用安装根目录的 `download-cache/`。同一来源、版本、平台和
SHA-256 对应一份下载，重试可以复用已校验的包。中断的文件支持 Range 续传，下载完成后
重新校验整包。成功、取消时回收相应文件，失败保留的可复用缓存上限为 512 MiB、8 项，
保留 24 小时。已启用维护通道的安装每小时核对过期缓存，下一次更新也会回收。
解压目录记录原进程身份，进程退出后的残留在持有安装锁时清理。

v4.0.0 及更早版本尚未安装这个命令，需先按下面的方式升级到包含它的版本一次。
未登记的源码部署和镜像重建不会自动接管；已有 Supervisor 管理的 Linux Wrapper
可按下方流程接入相同更新器。已有 Mac 不可变 Release
布局可在确认当前目录与 LaunchAgent 对应后，用 `deploy/install_cli.py --root ...
--destination ~/.local/bin/cc-remote --role wrapper --user ... --service-label ...` 显式注册；
后续更新保留该目录、服务标签与原有环境。未注册的自定义部署保持原样。

#### Linux 旧安装迁入更新器

仅复制源码或手工切换 `current` 不会自动安装更新命令。v4.0.10 提供显式迁移入口；
需要下载 v4.0.10 或更新版本的 Release 安装器，由管理员在独立终端执行：

```bash
./install.sh wrapper --user youruser --adopt-root /absolute/legacy/installation
```

它校验原 `cc-remote-wrapper` systemd 服务的用户、命令、不可变目录与环境文件，
将 Wrapper 迁到 `/opt/cc-remote-wrapper/` 并注册 `/usr/local/bin/cc-remote`。
现有 `/etc/cc-remote/` 凭据、代理、账号和服务策略保留；不传新配对码，不重启独立
Claude 服务，不复制原生会话。自定义命令、额外 systemd drop-in 或不明布局会拒绝迁移，
需先按部署文档核对。原安装树保留用于回滚和运行依赖，迁移首轮不自动清理；后续标准
更新只清理新目录内有记录的旧资料。不要在迁移期间并发执行旧部署任务。

#### Linux Supervisor 安装与首次接管

v4.0.10 支持已有 Supervisor 管理的 Wrapper，包括没有 systemd 的 Linux 容器。
必须先使用 v4.0.10 或更新版本的安装包完成一次安装/接管，之后直接
执行 `cc-remote update`。无需安装 systemd，也不负责启动 Supervisor 守护进程或重建镜像。
兼容 Supervisor 4.2.1/4.2.4 的旧接口，仍会校验目标服务的实际配置；若磁盘配置有尚未
应用的变更，安装器会要求先核对，不会跳过检查或自动重启其他服务。

先确认 Supervisor 已以 root 运行并配置本地 Unix 管理 socket；显式指定实际配置文件，
不依赖 `supervisorctl` 的默认搜索路径。准备 root 所有、0600 的外部 Wrapper 环境文件，
参照 `deploy/env.wrapper.example`。已有自定义启动脚本需要先核对并保留其中的状态目录、
工作目录、账号选择、代理、`CLAUDE_BIN` 和 `CC_REMOTE_CLAUDE_SERVICE_SOCKET`；不要复制
Claude/Codex 登录凭据。文件值按字面读取，不运行 shell，不展开变量。

```bash
# 在独立终端中由管理员执行；占位路径按现有安装填写。
./install.sh wrapper --user root --home /root \
  --service-manager supervisor --install-root /srv/cc-remote \
  --supervisor-config /etc/supervisor/supervisord.conf \
  --service-file /etc/supervisor/conf.d/cc-remote.conf --service-name wrapper \
  --env-file /etc/cc-remote/wrapper.env --device-file /root/.cc-remote/device.json \
  --adopt-supervisor
```

`--adopt-supervisor` 仅用于首次显式替换旧 Wrapper 启动命令；必须已有该命名程序和
`current → releases/<旧版>` 的不可变目录。若程序写在 Supervisor 主配置里，
`--service-file` 可以与 `--supervisor-config` 相同；只改该程序段，其他服务段保持原样。
接管前人工确认外部环境文件与原脚本等效，尤其是 Work/私有状态路径；安装器不会执行
或猜测任意脚本的环境。需要清除旧脚本原本清除的继承变量时，可在环境文件使用
`CC_REMOTE_SUPERVISOR_UNSET_ENV=ALL_PROXY,all_proxy,CLAUDE_CONFIG_DIR,CODEX_HOME`，
仅限账号选择、Python 环境和代理变量。不要为了接管改变既有账号选择。

全新安装不传 `--adopt-supervisor`，改用未占用的专用程序文件，并加 `--relay ... --pair ...`；
该文件须被已有 Supervisor 的 `[include] files=` 覆盖。`--user` 可选择已存在的普通用户；
只有显式指定 root 才以 root 运行。程序的可信启动器先读取外部配置，然后切换到指定用户
和 HOME。JSON 配对文件保留在原位置；也支持 `--device-file /etc/cc-remote/device.env`。
安装根目录和启动配置须由 root 管理且不能被其他用户替换；不自动接管可写源码树。

安装器复用同一套下载校验、安装锁、版本切换、私有状态快照及失败回滚，只启停命名的
Wrapper，不执行 Supervisor `reload`/`restart all`，不重启独立 Claude 服务。验收后注册
`/usr/local/bin/cc-remote` 和 `installation.json`；后续更新自动沿用目录、用户、HOME、
配置文件及管理方式，无需重复这些参数。旧版及匹配配置/数据仍按上述保留规则处理；
容器缺少完整进程可见性时会推迟清理。镜像重建后的数据持久化、Supervisor 自启动由运行
环境管理；这与容器内安装和更新 cc-remote 是两回事。

默认安装根目录：Mac 为 `~/Library/Application Support/cc-remote/`，Linux 设备为
`/opt/cc-remote-wrapper/`，VPS 为 `/opt/cc-remote/`。每个根目录的 `releases/` 保存版本，
`current` 指向活动版本，私有配置和状态不放进 release。

旧版本升级同一台机器时，下载新版本 `install.sh` 后重新执行即可。Relay 仍传
`--domain`；Wrapper 已有设备凭据时只需：

```bash
./install.sh wrapper
```

协议发生变化时，应在同一维护窗口完成 Relay、Web 和所有 Wrapper；已经打开的页面要
硬刷新。安装器保留上一 release，服务验活失败会把 `current` 和服务定义恢复到旧版。

### 下载源配置

可用 `CC_REMOTE_ASSET_DIR=/绝对路径 bash install.sh` 读取本地同一次发布的包和 `SHA256SUMS`，
仍逐包校验。此选项只替代发布文件下载，正式安装仍可能需要下载系统软件、Python 或依赖。
`CC_REMOTE_RELEASE_BASE_URL` 可指向可信镜像或本地 `file://` 目录，其中需要包含
对应安装包和 `SHA256SUMS`。依赖和 Python 下载分别可配置 `UV_DEFAULT_INDEX`、
`UV_PYTHON_INSTALL_MIRROR`，仍需通过原有校验。安装尚未开始时下载失败可以重试；
激活期间连接中断，必须先核对原事务状态。

<a id="source-install"></a>

## 生产部署（公网 VPS 中继 + 你机器上的 wrapper）

以下源码 staging 路径推荐用于当前功能部署，也适合自定义部署和故障恢复。
把中继搬到公网后，wrapper 从你的机器**出站**
`wss://` 连它，手机浏览器连同一个域名。模型链路完全不动。

让 AI 协助部署时，使用仓库内的
[部署 Skill](../.agents/skills/cc-remote-deploy/SKILL.md)，并遵循
[部署验收](../deploy/README.md#codex-code-shared-control-plane-acceptance)：每个 Codex Code
账号的 CLI 与 Wrapper 必须接到同一个官方 daemon。部署后如果本机装有受支持的
Codex App，AI 会先询问是否接入；这是[可选步骤](../deploy/README.md#optional-codex-app-attachment)，
不同意或暂不回答都不会改动 App，也不影响 cc-remote 部署。已有明确接入授权时不重复
询问；按平台分别遵循 [macOS](codex-desktop-launcher.md) 或 [Linux](codex-desktop-linux.md)
流程，保留账号边界，并逐一验证 CLI、Wrapper 与 App 的真实连接。

```
你的机器 wrapper ──wss:443──▶ Caddy(VPS, 自动 HTTPS) ──▶ relay(127.0.0.1:8765) ◀──wss:443── 手机浏览器
                                                              └─ 同源托管 web/dist
```

### 前置

- **VPS**：Ubuntu 22.04+ / Debian 12+（其他受支持的 Debian 系发行版；源码／CI 验证使用 Python 3.13），放行 **80 + 443**（80 给 Let's Encrypt 验证，443 给 wss）。
- **域名**：A 记录指向 VPS 公网 IP（Caddy 自动签 + 续 Let's Encrypt 证书）。
- **你的机器**：macOS 或 glibc Linux，允许出站 443；升级时保留已有服务管理方式。

没有域名时也支持公网 IPv4 + 明文 HTTP/WS 的临时逃生路径：VPS 只需放行
80，wrapper 需能出站访问 80。该模式仍由 Caddy 反代到 loopback relay，保留
请求限制和服务加固，但**没有任何传输加密**；登录口令、cookie、wrapper token
和全部会话内容都可能被链路上的人读取或篡改。

### 1）生成 token / 口令

```bash
openssl rand -hex 32   # WRAPPER_TOKEN（relay 与 wrapper 两边要一致）
openssl rand -hex 32   # SESSION_SECRET（relay 用）
# 再想一个 LOGIN_PASSWORD（网页登录口令）
```

### 2）测试并冻结一份源码快照

使用 Node 24，执行 [AGENTS.md](../AGENTS.md#commit-and-pr-gate) 的完整门禁，再将
测试过的源码和构建好的网页一起冻结。快照不包含凭据、私有状态、`.git`、虚拟环境
或依赖目录。所有目标使用同一份字节，网页构建命令为：

以下构建已包含在完整门禁中，通过后无需重复执行。

```bash
npm --prefix web ci
npm --prefix web run build   # 产出 web/dist/
```

再按部署流程用 `deploy/validate_protocol_bundle.py` 校验源码与 Web 协议。
网页构建不需要任何登录密钥。

**所有目标先 staging，再改动线上服务。** 下文分别描述 Relay 和 Wrapper，
不能在 Wrapper staging 未验证时先激活 Relay。协议 v87 不允许混用旧客户端：
停止不兼容的旧 Wrapper，激活 Relay + Web，再激活 Wrapper 并硬刷新网页。
Wrapper 激活须通过 `deploy/work_registry_snapshot.py` 保存 Work SQLite 与私有账号
控制状态，不再按“是否来自某个旧协议”决定是否保护。回滚先恢复匹配状态，再启动
旧代码；不要在运行中只复制 SQLite 主文件而遗漏 WAL。

### 3）上传 staging，由原子 release 安装器发布

```bash
# dev 机器：普通账号只写自己的 staging，不直接写 root-owned /opt
rsync -av --delete --exclude='.git' --exclude='.venv' \
  --exclude='web/node_modules' --exclude='.env' \
  /absolute/path/to/tested-snapshot/ "<vps-user>@<vps>:~/cc-remote-upload/"

# VPS：不要把 staging 覆盖到正在运行的 /opt 正式目录
ssh "<vps-user>@<vps>"
sudo mkdir -p /opt/cc-remote
```

安装器会把 staging 复制到新的
`/opt/cc-remote/releases/release-*`，在其中构建独立 venv，全部校验通过后再原子切换
`/opt/cc-remote/current`。旧 release 的代码、`web/dist` 和 venv 会完整保留用于失败回滚；
不会再对脏的正式目录执行 `rsync --delete`。

### 4）VPS：配 `.env` + 一键 setup

```bash
# 在 VPS 上：.env 是 releases 之外唯一共享的运行配置
sudo test -f /opt/cc-remote/.env || sudo install -m 600 \
  ~/cc-remote-upload/deploy/env.relay.example /opt/cc-remote/.env
sudoedit /opt/cc-remote/.env
# 填 LOGIN_PASSWORD / SESSION_SECRET / WRAPPER_TOKEN；保持：
# WEB_STATIC_DIR=/opt/cc-remote/current/web/dist

# 全部 Wrapper staging 验证后才激活；先停止不兼容的旧 Wrapper。
sudo bash ~/cc-remote-upload/deploy/setup-vps.sh \
  your-domain.com ~/cc-remote-upload
```

若暂时只有公网 IPv4，则改成下面这一组严格匹配的配置和参数：

```ini
# /opt/cc-remote/.env
PUBLIC_ORIGIN=http://your-public-ip
ALLOW_INSECURE_HTTP=1
```

```bash
sudo bash ~/cc-remote-upload/deploy/setup-vps.sh \
  your-public-ip ~/cc-remote-upload
```

脚本只会在开关明确开启、参数是公网 IPv4 且 `PUBLIC_ORIGIN` 精确匹配时选择
明文 Caddy 配置；私网、loopback、保留地址和错误拼写都会拒绝启动。

脚本会：装 `python3-venv` + Caddy、建 `ccremote` 系统用户、创建不可变 release
和 release-local venv、合并 Caddy 配置、原子切换 `current`，再重启 relay。若新
relay 重启或健康检查失败，`current`、Caddyfile、systemd unit 会作为一个事务全部
恢复，并验证旧 release 的 `/healthz`。成功后再启动 v87 wrapper。

验证：

```bash
curl https://your-domain.com/healthz
# 检查 ok 和 protocol；Wrapper 激活后再核对对应设备连接。
```

明文模式改用 `curl http://your-public-ip/healthz`。

### 5）Wrapper 的 staging 与激活

新建托管安装时，从同一冻结快照生成 Wrapper 角色包。构建主机与核验过的 `uv`
需匹配目标系统／架构；版本分别读取 `deploy/uv-version.txt` 和
`deploy/python-version.txt`。完整平台矩阵见 [发布工作流](../.github/workflows/release.yml)。
以 macOS arm64 为例，替换所有路径与 Git SHA：

```bash
cd /absolute/path/to/tested-snapshot
python3.13 -m deploy.build_release \
  --output-dir /absolute/path/to/artifacts \
  --role wrapper --os darwin --arch arm64 --native-bridge \
  --uv-bin /absolute/path/to/verified/uv \
  --git-sha FULL_40_CHARACTER_COMMIT_SHA
```

官方 Wrapper 包在构建机上用 `cc` 编译 Gemini 的 MCP 转发器，目标设备无需编译器。
macOS 转发器的编译目标为 12.0。Linux 构建机还需要 `readelf`，用于检查转发器
所需的 glibc 符号版本不超过 2.35。自建包可省略 `--native-bridge` 使用 Python。
挂载前如果原生程序缺失或无法运行，同一组工具会自动使用 Python。
独立 Gemini 服务需要在空闲时单独升级才会使用新包。

在 Wrapper 主机校验并解开对应包后，用包内安装器完成私有配置、服务、不可变 release
和回滚事务。它需要上文说明的日常 Claude CLI：

```bash
bash /absolute/path/to/unpacked-wrapper/deploy/install-wrapper.sh \
  /absolute/path/to/unpacked-wrapper \
  --relay https://remote.example.com \
  --pair XXXXX-XXXXX-XXXXX-XXXXX --name "我的电脑"
```

上例以 macOS 当前桌面用户执行。Linux 直接调用包内脚本时需使用 `sudo bash`，
并传 `--user youruser` 指定运行 Wrapper 的普通用户；不要把 `youruser` 原样照抄。

已配对安装升级时省略 `--relay`／`--pair`／`--name`。既有自定义拓扑不能被首次安装
模板覆盖。手工维护的不可变 Wrapper 可先用 `deploy/prepare_wrapper_stage.py` 验证
并准备运行环境；它**不执行激活**。根据其 `--help` 和当前安装事务继续：保留服务用户
与外部配置，停服保存私有状态，原子切换 `current` 后验活，并保留旧 release 用于回滚。

Linux 凭据放在 root-only `/etc/cc-remote/wrapper.env` 或 `/etc/cc-remote/device.env`，
不放在源码 `.env`；macOS 使用桌面用户的安装器私有配置。自托管 Wrapper 的激活必须
由独立控制端或退出后仍能完成的一次性系统任务执行。SSH／控制连接中断只是结果未知，
先检查原事务，不能直接重复安装。

Linux Wrapper 可选安装 Office 转换环境：

```bash
sudo apt-get update
sudo apt-get install -y libreoffice bubblewrap
```

这用于 DOCX、旧版 PPT 等需要转换的格式。PPTX 在浏览器内渲染，支持翻页、缩略图、
缩放与原文件下载，手机端采用连续纵向阅读；XLSX 使用内置单元格预览。这两种格式均可用于 macOS 和 Linux，
预览引擎随 Web 一起发布。PPTX 文件上限为 8 MiB，解压后上限为 64 MiB。
Relay 不需要安装转换器。

#### 用设备中心配对 Mac / Linux（推荐）

安装器已负责配对和启动的机器可跳过本节。以下用于手工管理的源码安装；
不要在同一设备上重复启动另一个 Wrapper。

登录网页，选择「设备中心 → 添加设备 → 源码环境」。在已配置依赖的仓库中运行下方命令，
终端提示时再生成配对码。默认有效期为 10 分钟。

```bash
.venv/bin/python -m cc_remote.device pair https://your-domain.com --name "我的电脑"
.venv/bin/python -m cc_remote.wrapper
```

交互运行时，凭据会以 `0600` 保存到 `~/.cc-remote/device.json`。Linux systemd
部署建议直接写入 root-only EnvironmentFile，再重启服务：

```bash
sudo .venv/bin/python -m cc_remote.device pair \
  https://your-domain.com \
  --name "我的服务器" --env-file /etc/cc-remote/device.env
sudo systemctl restart cc-remote-wrapper
```

Relay 只保存设备凭据的哈希；配对成功后明文凭据不会再次显示。设备中心可查看
在线/离线状态、切换机器、重命名或单独撤销设备。旧的 `WRAPPER_TOKEN` /
`WRAPPER_TOKENS_JSON` 手工配置方式仍保持兼容。

### 6）上线验收

先完成 [部署验收](../deploy/README.md)：协议与构建身份、稳定的进程和重启次数、
公网健康、所有预期 Wrapper、近期错误日志，以及每个 Codex 账号的共享控制。
可选 App 接入单独记录结果。再在手机验证交互：

手机浏览器（任意网络）打开对应的 `https://your-domain.com/` 或
`http://your-public-ip/` → 用 `LOGIN_PASSWORD` 登录 → 发消息，应看到流式回复 +
可打断 + 多端同步。

### 公司/内网走 HTTP 代理出网？

Wrapper 的 Relay 连接优先使用显式 `HTTPS_PROXY`，其次是 `HTTP_PROXY`（也支持小写）。
同名大小写变量同时存在时，小写优先；小写空值会清除对应的大写配置。
连接遵循 `NO_PROXY` / `no_proxy`；本机回环地址始终直连。它不会自动采用系统代理
或 `ALL_PROXY`，避免系统 SOCKS 设置影响控制连接。在 `/etc/cc-remote/wrapper.env` 加：

```ini
HTTPS_PROXY=http://your-proxy:port
NO_PROXY=localhost,127.0.0.1,::1,relay.internal.example
```

（若代理做 TLS 中间人，需把它的根证书加进系统信任。）
