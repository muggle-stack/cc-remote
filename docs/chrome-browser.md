# 后台 Chrome MCP

`cc_remote_browser` 让 macOS 或 Linux 上的 Code 会话在当前 Chrome 用户资料里打开独立的后台标签页。任务页沿用 Chrome 已有的站点登录。读取、点击、填写和滚动都在任务页内完成，打开和导航时保留前台标签页及其输入焦点。

独立安装、其他 Agent 的 MCP 配置和商店打包见 [cc-remote Browser 插件](../plugins/cc_remote_browser/README.md)。

Agent 在任务页点击、填写或滚动时，蓝紫色的空心光标会移动到操作位置。你可以切到任务页、滚动或展开页面控件。只要任务页仍在同一个地址，Agent 可以把目标滚回视口继续操作。你点击并让任务页实际跳到另一个地址时，控制会交还给你，工具会提示 Agent 停下询问。关闭已接手的任务页后，可以发起新的浏览器操作。Agent 调用 `browser_release` 时会清除光标，标签页仍然打开。

## 启用

1. 在运行 Chrome 的设备进入 Wrapper 安装目录，或完成 [源码安装](installation.md#source-install) 后进入源码目录。以下命令会注册 Chrome Native Messaging，并生成本机 MCP 启动器。

   ```sh
   .venv/bin/python -m cc_remote.chrome_browser install
   ```

   Linux 默认使用 `~/.config/google-chrome`。安装器也会读取 `CHROME_USER_DATA_DIR`、`CHROME_CONFIG_HOME` 和 `XDG_CONFIG_HOME`。如果 Chrome 通过 `--user-data-dir` 启动，或使用了 Chromium，请通过 `install --chrome-data-dir /absolute/path` 指定那个浏览器的数据目录。

2. 在要用的 Chrome 用户资料中打开 `chrome://extensions`，开启开发者模式，使用「载入已解压的扩展程序」选择安装器输出的 `plugins/cc_remote_browser/extension` 目录。
3. 点击 Chrome 工具栏的 **cc-remote Browser**，进入「网站访问」。选择「允许所有网站」并在 Chrome 确认一次，或填写要单独授权的站点网址。回首页点「连接」，并保留一个普通 Chrome 窗口。
4. 新开或重新连接 Gemini Code 会话。Auto 模式的内置浏览器工具沿用 Chrome 的授权范围。使用 Codex 或 Claude Code 时，在所选账号注册 MCP。

   ```sh
   # Codex
   codex mcp add cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp" --codex

   # Claude Code
   claude mcp add --scope user cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp"
   ```

   Codex 的 `--codex` 要求工具调用带原生线程身份。Agent 或 Wrapper 与 Chrome 使用同一系统账号，本机消息桥只监听私有 Unix 套接字。升级后如果更换了安装目录，从新目录重新注册消息桥，并更新 Chrome 中已加载的扩展目录。

## 使用

让 Agent 使用 `cc_remote_browser` 打开已授权的网址。`browser_open` 会复用当前会话的任务页，`browser_navigate`、`browser_back` 和链接点击也在这张页里进行。`browser_read` 默认返回第一批正文与控件引用，每次结果控制在 8 KiB 以内。继续读正文时，把 `next_text_offset` 传给 `text_offset`。继续找控件时，把 `next_offset` 传给 `offset`。也可以一次传入两个参数。点击和填写使用最近一批控件的引用。页面变化后从头读取，想交回控制时调用 `browser_release`。

查大页面时，用 `scope` 指定正文、表格或列表，再用 `role` 和 `query` 定位目标。需要触发懒加载时，可以把同一个 `scope` 传给 `browser_scroll`，滚动该区域所在的容器。

Gemini 一轮内已经打开任务页时，后续打开请求只会复用这张页。若任务页中途关闭或丢失，Gemini 会收到错误并等待新的指令。

允许所有网站后，任务页可在普通 HTTP 或 HTTPS 网站间打开和跳转。选择「改为按站点」可撤销全站访问，导航和操作随即按已授权的站点检查。按站点授权时，跳转到新站点需要单独授权。

Chrome 内置页面、跨域 iframe、密码框、文件选择器和需要真实手势的控件要在 Chrome 里接手。任务页的可见文本会作为工具结果返回当前会话。

在嵌入的 iframe 中滚动或操作时，外层任务页仍可用。需要独占操作时，可以让 Agent 调用 `browser_release`。

扩展弹窗可以撤销站点权限或断开本机消息桥。移除 Chrome 扩展和 `~/.cc-remote/chrome-browser/mcp` 可停用 Gemini 自动挂载。Codex 和 Claude Code 可以在各自账号移除 `cc_remote_browser` MCP 项。如需删除 Native Messaging 注册，只移除 Chrome 用户资料目录 `NativeMessagingHosts` 下的 `com.cc_remote.browser.json`。

## 验证

用临时 Chromium 用户资料、本机站点和标准 MCP 客户端验证完整链路。

```sh
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -n 0 scripts/live/test_chrome_browser.py -q
```

[Chrome Native Messaging](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging)
