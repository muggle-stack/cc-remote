# 后台 Chrome MCP

`cc_remote_browser` 让 Mac 上的 Code 会话在当前 Chrome 用户资料里打开独立的后台标签页。任务页沿用 Chrome 已有的站点登录。读取、点击、填写和滚动都在任务页内完成，打开和导航时保留前台标签页及其输入焦点。

任务页左上角会出现蓝紫色浏览器图标。Agent 操作控件时会显示独立的空心光标。你可以切过去观察，鼠标按下、按键或滚轮操作会交还页面控制。从每个页面加载开始就可以接手，包括 Agent 首次读取之前和导航之后。扩展对获准站点的其他标签页只检查它是否为任务页。Agent 调用 `browser_release` 后，标签页仍然打开，图标和光标会清除。

## 启用

1. 在 Mac 上进入 Wrapper 安装目录，或完成 [源码安装](installation.md#source-install) 后进入源码目录。以下命令会注册 Chrome Native Messaging，并生成本机 MCP 启动器。

   ```sh
   .venv/bin/python -m cc_remote.chrome_browser install
   ```

2. 在要用的 Chrome 用户资料中打开 `chrome://extensions`，开启开发者模式，使用「载入已解压的扩展程序」选择安装器输出的 `integrations/chrome-browser` 目录。
3. 点击 Chrome 工具栏的 **cc-remote Browser**，授权要用的站点，然后点「连接」。连接后保留一个普通 Chrome 窗口。
4. 新开或重新连接 Gemini Code 会话。Wrapper 会通过 ACP 将工具绑定到该会话，使用 agy 的原生审批。使用 Codex 或 Claude Code 时，在所选账号注册 MCP。

   ```sh
   # Codex
   codex mcp add cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp" --codex

   # Claude Code
   claude mcp add --scope user cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp"
   ```

   Codex 的 `--codex` 要求工具调用带原生线程身份。Wrapper 与 Chrome 使用同一 macOS 用户，本机消息桥只监听私有 Unix 套接字。升级后如果更换了安装目录，从新目录重新注册消息桥，并更新 Chrome 中已加载的扩展目录。

## 使用

让 Agent 使用 `cc_remote_browser` 打开已授权的网址。它会先调用 `browser_open`，再用 `browser_read` 获取页面内容和控件引用。每次最多返回 120 个控件，需要继续查找时，把 `next_offset` 作为下一次读取的 `offset`。点击和填写使用最近一次读取返回的引用。页面变化后从头读取，完成时调用 `browser_release`。

首版面向普通网页和表单。Chrome 内置页面、跨域 iframe、密码框、文件选择器和需要真实手势的控件要在 Chrome 里接手。导航、读取和操作限定在已授权站点，站点重定向到新的域名时需要为该域名单独授权。页面可见文本会作为工具结果返回当前会话，请只授权你希望 Agent 操作的站点。

可注入监听的 iframe 会在你点击、按键或滚动时交还整张任务页。未授权的 iframe 可以通过点击或 Tab 把焦点移进去接手。想直接在未授权的 iframe 中滚动时，可以先让 Agent 调用 `browser_release`。

扩展弹窗可以撤销站点权限或断开本机消息桥。移除 Chrome 扩展和 `~/.cc-remote/chrome-browser/mcp` 可停用 Gemini 自动挂载。Codex 和 Claude Code 可以在各自账号移除 `cc_remote_browser` MCP 项。如需删除 Native Messaging 注册，只移除 Chrome 用户资料目录 `NativeMessagingHosts` 下的 `com.cc_remote.browser.json`。

## 验证

在 macOS 上用临时 Chrome 用户资料、本机站点和标准 MCP 客户端验证完整链路。

```sh
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -n 0 scripts/live/test_chrome_browser.py -q
```

[Chrome Native Messaging](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging)
