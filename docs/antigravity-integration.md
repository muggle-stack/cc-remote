# Gemini 接入

Gemini 是 CC Remote 的可选 Code 引擎。Wrapper 在会话所在设备运行
`agy acp`。这版用 Antigravity CLI 1.5.18 和 ACP v1 验证。

## 在设备上启用

1. 在运行 Wrapper 的设备上安装 Antigravity CLI。Wrapper 在 `PATH` 和
   `~/.local/bin/agy` 查找可执行文件。自定义路径可通过
   `CC_REMOTE_ANTIGRAVITY_BIN` 配置。
2. 用本机 `agy` 完成 Google 登录，再给 Wrapper 的运行环境设置
   `CC_REMOTE_ANTIGRAVITY=1`。也可以使用环境中的 `GEMINI_API_KEY`，
   或在本机配置自定义网关。按下方说明在同一设备上授权工作目录。
3. 更新并启动相同协议版本的 Wrapper、Relay 和 Web。在设备中心选择
   配好的设备，从右上角切换到 Gemini。

自定义网关可以在 Wrapper 主机设置 `AGY_LLM_GATEWAY_URL`、
`AGY_LLM_GATEWAY_API_KEY` 和可选的 `AGY_LLM_GATEWAY_WIRE_PROTOCOL`。
如果这些环境变量均未设置，Wrapper 会读
`~/.antigravity/settings.json` 中已启用的 `gateway.url`、
`gateway.apiKey`、`gateway.wireProtocol`，以及
`models.defaultModelId`。凭据只传给本机 agy 子进程。
在 Wrapper 上设置 `CC_REMOTE_ANTIGRAVITY=0` 会关闭该设备的 Gemini 新会话和新消息入口。
独立 Gemini 服务在 Wrapper 重新连接时接收该设置，已接收的回合和排队消息继续处理。

### 多个 Gemini 账号

从协议 v109 起，Gemini Code 可以使用默认账号和最多 7 个额外的网关账号。
默认账号沿用现有登录和配置，已有会话仍归属 `default`。未配置额外账号时，界面和启动方式保持不变。

1. 保持 Wrapper 已启用 Gemini，并在运行 Wrapper 的系统用户下为每个网关准备单独的
   CLI 主目录。例如，账号 `backup` 对应 `~/.antigravity-backup`，目录权限设为 `0700`。
   在该目录的 `.antigravity/settings.json` 中启用 `gateway.enabled`，填写
   `gateway.url`、`gateway.apiKey`，按需配置 `gateway.wireProtocol`（默认 `genai`）
   和 `models.defaultModelId`。配置文件权限设为 `0600`。不要链接到其他账号的目录。
2. 在 Wrapper 状态目录（通常为 `~/.cc-remote`）建立 `antigravity-profiles.json`，
   权限建议为 `0600`。这里只登记账号 ID 和可选的显示名。

   ```json
   {
     "profiles": [
       {"id": "backup", "label": "备用网关"}
     ]
   }
   ```

   ID 由小写字母开头，最多 31 位，可使用小写字母、数字、下划线和连字符。
   `default` 和 `all` 保留。ID 决定存储位置，改显示名时请保留原 ID。
3. 使用支持 v109 的 Web、Relay 和 Wrapper。在原有工作结束后让 Wrapper 重新加载配置。
   如果使用独立 Gemini 服务，先确认该服务也支持多账号，并在空闲时一起重新加载。
   双方的账号清单必须一致。如果清单格式或文件权限异常，新会话页会提示检查配置。
   默认账号可以继续使用，现有网关会话不会被改为默认账号。
4. 在 Gemini 的新会话页选择账号。侧栏可以按账号筛选，在筛选结果中新建会话会沿用该账号。
   每个账号使用独立的 `agy acp` 进程、模型选择和原生历史。已创建的会话始终绑定原账号。
   网关的额度请在服务商处查看。网页的 Google 登录只用于默认账号。

移除账号配置后，其原生历史仍保留在设备上。要再次访问，请恢复相同的账号 ID 和
对应的 CLI 主目录。账号不可用时，请求会报错，不会自动切换账号。不同账号仍共享设备的
工作目录授权和系统用户权限，项目中的文件对获准访问该项目的账号可见。

### 授权工作目录

在 Wrapper 的运行环境设置 `CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES`，值为
JSON 数组，例如 `["/Users/me/projects/app","/Users/me/worktrees/app-fix"]`。
每项填写该会话工作目录的物理绝对路径（可在目录中运行 `pwd -P` 查看）。
也可以在专用设备上一次授权所有工作目录，设置
`CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES='["*"]'`。
`["*"]` 需单独使用。默认 `[]` 表示目录均未授权。Wrapper 启动时读取该设置。
授权涵盖 agy 会发现的仓库级 Hook 和其他扩展，它们在 agy 的生命周期中运行。
切换或恢复会话时使用 CC Remote 的会话入口。

登录、会话列表和新建页的模型目录使用 Wrapper 创建的私有控制目录。
打开、恢复或继续 Gemini 会话前，Wrapper 校验实际工作目录是否已授权。
移除目录授权后，Wrapper 会拒绝在该目录新建、恢复或发送消息。已发给 agy 的任务可通过「停止」中止。

## 会话中的行为

模型、权限模式、思考强度和命令由 ACP 返回。模型名称可能已包含
思考档位。只有模型上报独立强度选项时，界面才显示独立的选择器。
上下文表盘显示 ACP 上报的使用量和窗口容量。CC Remote 的 `ask_user`
直接显示问卷，通过「提交回答」确认。其他工具审批沿用 agy 的权限规则，
编辑审批显示目标路径和 agy 随请求发送的差异。
权限规则继续在本机 Antigravity 配置中管理。模型目录复用一个无提示会话，
它不会出现在侧栏，选择目录或模型时也无需新建会话库。

在支持派生、列出和加载会话的 agy 上，打开侧栏中空闲会话的「更多操作」，
选择「派生新会话」。新会话沿用原账号和工作目录，复制完整对话。两边的后续消息
各自保存，目录里的文件仍然共享。派生不会创建 Git 工作树。

在 `agy 1.6.7` 上，等会话空闲、队列清空后，也可以点击指定回复下方的「派生」。
新会话只保留到该回复为止的内容，包括该轮已完成的工具调用。只有能定位原生回复的
轮次才显示入口。重新打开的历史会在派生前核对原生回放，位置不匹配时会提示重试，
不会改为复制整段对话。其他版本暂时只提供整会话派生。

部分派生会话只保存在 agy 数据库中。打开时会通过 `session/load` 回放历史，
发送第一条消息时才挂载工具。如果派生结果未确认，请先刷新侧栏核对新会话。
重传同一请求不会再创建副本。

侧栏菜单还可重命名 CC Remote 中的会话。`/clear` 打开新的 Gemini 会话页。
`/model` 和 `/permissions` 打开相应选择器。带参数时可用 agy 返回的
模型 ID、当前模型的思考档位，或对应的权限模式。已有会话中，
`/context` 打开只读的上下文用量面板，`/plan` 交给 agy 执行原生规划命令。
`/extensions` 查看本机和当前项目配置的 Skills、Plugins、MCP 与 Hooks。macOS 和 Linux 上可选的
[后台 Chrome MCP](chrome-browser.md) 通过 ACP 挂载到 Gemini Code 会话。
在同一台 Mac 构建并授权 [Computer Use Helper](../plugins/cc_remote_computer/) 后，
新建或重新打开的 Gemini Code 会话也会挂载 Computer Use。两个工具沿用本机的站点和 App 授权。
从命令建议选中 `/goal`，或提交空的 `/goal`，打开新目标面板。
`/goal <目标描述>` 可直接发送给 agy，面板里的「开始目标」也使用同一条原生命令。
仍在执行的原生命令和定时任务会显示在后台任务列表。收到原生终态后，
结果记到发起它的轮次。agy 意外断开时，尚无终态的任务标记为结果未知。
后台命令结束后，agy 发来的主动回复、工具和待答请求会在同一会话中显示。
CC Remote 通过 agy 的 Stop Hook 完成自主续写、发送完成通知并继续排队。
同会话其他后台命令继续运行。Wrapper 从私有目录加载自己的 Hook。已授权工作目录
的 Hook 仍按 agy 的规则执行。如果原有 Hook 要求继续，Wrapper 等下一次
停止回调。机制已在 agy 1.5.18 验证。缺少回调时，输出静默只会显示等待提示，
需要中止未确认结束的续写时可以点「停止」。
子代理调用显示角色、参数和派发结果。当前 ACP 未提供子代理的独立生命周期。
应用设置里的「Gemini 登录」可发起 agy 提供的个人账号或企业账号验证，
验证页在运行 Wrapper 的设备打开。无图形界面的设备可运行 `agy acp --login`。
终端客户端可运行 `cc-remote-tui --engine antigravity`。

浏览器关闭后，Wrapper 中的会话仍可运行。重新连接会恢复当前状态、
队列和正在等待的交互。Wrapper 重启后可以从列表打开 agy 已保存的会话，
并恢复 CC Remote 已保存的模型、思考强度和权限模式。原模型或权限模式
无法恢复时，底部设置可重新选择，再继续发送消息。
支持 `session/resume` 的 agy 会先恢复会话和控制项，再按需读取历史。
agy 声明支持追加提示词时，CC Remote 会在新建和重开可交互会话时提供
问卷和文件链接说明。
原生进程断开时，已发出且结果不明的请求会保留待确认状态。
停止超时后，可在输入区再次点「强制停止 Gemini」。Wrapper 先尝试关闭
当前原生会话。如果共享 agy 进程也无响应，Wrapper 会在其他活跃会话都
已结束或都请求强制停止时重启它，再恢复会话。

这版适配 Code 会话、原生历史与工具流、图片和内嵌文件、补充、
排队、停止、权限及常用表单。会话列表和保存由 agy 管理。
已授权的工作目录移除后，历史仍可打开，恢复原目录并重新打开后可继续。
侧栏「隐藏会话」可在「已隐藏」分组恢复显示，agy 的原生记录仍保留。
「删除会话」需要 Antigravity CLI 1.5.19 或更新版本。确认后，Wrapper 会在会话空闲时
用原生会话 ID 清理记录，并在确认删除后更新侧栏。项目目录和代码文件会保留。
原生历史支持近端分页。Gemini 目前支持 Code，会话历史受 agy 的 ACP 接口约束。
输入区的账户额度按 agy 返回的模型组和周期显示。Wrapper 在本机读取
`agy --print /usage --output-format json`，每分钟最多刷新一次。支持原生
状态行套餐字段时，弹窗右上角显示订阅徽标。
Work 仍等待可单独验证的权限策略。当前 agy 的终端沙箱不约束项目
生命周期 Hook；隔离目录中的 Hook 可以在 ACP 审批之外写入工作目录以外的位置。

## 独立 Gemini 服务

需要在 Wrapper 重启和升级期间保留回合时，可以显式安装独立 Gemini 服务。
以下命令以运行 Wrapper 的系统用户执行。路径和设备 ID 取自现有安装。

```sh
"$WRAPPER_RELEASE/.venv/bin/python" "$WRAPPER_RELEASE/deploy/install_gemini_service.py" \
  --state-dir "$GEMINI_SERVICE_STATE" \
  --wrapper-state-dir "$WRAPPER_STATE" \
  --machine-id "$WRAPPER_MACHINE_ID" \
  --cwd "$WRAPPER_WORKING_DIRECTORY"
```

安装器在 macOS 注册 LaunchAgent，在 Linux 注册 systemd 用户服务，验证后
写入 Wrapper 私有状态目录的 `gemini-service.json`。待现有 Gemini 回合和队列
结束后，下一次正常启动 Wrapper 时会接入独立服务。显式设置
`CC_REMOTE_ANTIGRAVITY_SERVICE_SOCKET` 时，以环境变量为准。
使用自定义二进制时，安装器接受 `--agy`。服务在接入时从运行中的 Wrapper
取得 PATH、代理、证书路径、Gemini 网关环境配置和跨会话消息开关。
PATH 等配置应用于下一次启动的 agy 进程。服务安装文件仅保存启动所需的信息，
模型认证也可以继续使用该系统用户的 agy 配置。跨会话消息仍由 Wrapper 的
`CC_REMOTE_SESSION_MESSAGES` 控制。

本机服务协议独立版本化，双方允许已知消息新增可选字段。需要用新字段改变
既有行为时，应更新本机服务协议版本。常规 Wrapper 升级会重连兼容的服务，置顶、隐藏和名称
首次从 Wrapper 的原记录导入，模型、模式和回执继续使用同一份 Wrapper 状态。
agy 原生会话仍使用原来的保存位置。需要更新独立服务本身时，用新发布目录的
Python 再运行同一命令并加 `--upgrade`。忙碌时安装器保留旧服务，空闲时才切换，
新服务自检期间暂不接收命令，启动验证失败会恢复上一个服务定义。
工作目录授权由 Wrapper 随连接转交给独立服务。已安装过实验版的设备需要先用
`--upgrade` 更新到支持私有协议 v3 的独立服务，才能接入新版 Wrapper。
配置多个账号时连接使用 v5。单账号的显式目录列表仍使用 v3。单账号使用 `["*"]` 前，需用 `--upgrade` 更新到支持此次授权的
新版独立服务，连接时使用 v4。Wrapper 直接运行 agy 时设置环境变量即可。
首次接管时，独立服务从 Wrapper 导入 Gemini 完成回执，保留未读状态和版本。
Gemini 视频和原件下载的描述符在 Wrapper 登记，流式读取沿用独立服务的文件授权。

Wrapper 重连后会恢复原回合的状态、输出与待答卡片。独立服务需要持续运行；
重启它会结束它持有的原生回合。切换 Wrapper 时会给上一条连接留出释放时间，
待连接建立后再发送命令。

[Google Antigravity ACP 文档](https://antigravity.google/docs/ide/extensions/acp/)
