# cc-remote Browser

一个独立的本地 MCP 插件。Agent 在你已登录的 Chrome 用户资料中使用自己的后台任务标签页，可以读、点、填、滚动和返回。扩展使用 MIT 许可。插件与浏览器在同一台 macOS 或 Linux 设备上运行，通过 Chrome Native Messaging 连接。MCP 客户端通过标准 stdio 启动它。

## 安装

在 macOS 或 Linux 上安装 Python 3.11+、Chrome 106+ 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。从这个仓库的根目录执行：

```sh
uv tool install ./plugins/cc_remote_browser
cc-remote-browser install
```

`install` 会输出 Chrome 扩展目录以及 MCP 启动器的绝对路径。Linux 默认注册到 Google Chrome 的用户数据目录。使用 Chromium 或独立的 Chrome 数据目录时，用 `install --chrome-data-dir /absolute/path` 指定浏览器实际使用的目录。

1. 在目标 Chrome 用户资料打开 `chrome://extensions`，开启「开发者模式」，点「加载已解压的扩展程序」，选择输出的扩展目录。
2. 打开 **cc-remote Browser**，在「网站访问」授权站点，再点「连接」。每个 Chrome 资料保存自己的授权和浏览器登录态。同一个本机桥可连接一个资料。切换时先在原资料断开，再连接目标资料。
3. 按下面的方式注册 MCP，使用安装器输出的启动器路径。

从 cc-remote 的 Wrapper 安装目录可直接执行 `.venv/bin/python -m cc_remote.chrome_browser install`。Gemini Code 在下次建立连接时会由 Wrapper 挂载插件。[cc-remote 使用说明](../../docs/chrome-browser.md)

## 接入 Agent

```sh
codex mcp add cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp" --codex
claude mcp add --scope user --transport stdio cc_remote_browser -- "$HOME/.cc-remote/chrome-browser/mcp"
agy mcp add --type stdio cc_remote_browser "$HOME/.cc-remote/chrome-browser/mcp"
```

支持 `mcpServers` JSON 的客户端可以配置：

```json
{
  "mcpServers": {
    "cc_remote_browser": {
      "command": "/absolute/path/to/the/installed/mcp",
      "args": []
    }
  }
}
```

这里的 `mcp` 是安装器生成的可执行启动器。客户端负责启动进程、协商 MCP 版本、调用 `tools/list` 和 `tools/call`。`--codex` 用客户端提供的线程身份隔离任务标签页。通用连接按 stdio 子进程隔离；多个会话需要独立任务页时，请让客户端为每个会话启动自己的 MCP 连接。[MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [Codex](https://developers.openai.com/codex/mcp) · [Claude Code](https://code.claude.com/docs/en/mcp)

## 查找长页面上的内容

在 GitHub 文件列表里找以 `runtime-` 开头的链接，可以调用 `browser_read`，参数为：

```json
{"scope":{"role":"main"},"role":"link","query":"runtime-","match":"prefix"}
```

`scope` 支持 main、article、region、table、list、navigation、form 和 dialog。可加 `name` 匹配区域名称，或用从 0 开始的 `index` 选择同名区域。工具每次最多返回 8 KiB 的 JSON。翻页时传入 `next_offset` 作为 `offset`，或把 `next_text_offset` 传给 `text_offset`，并沿用范围和筛选条件。用最新一批控件的引用点击或填写。

已渲染在视口下方的控件也能找。滚动后才加载的列表可用相同 `scope` 调用 `browser_scroll`，再从列表开头读取。扩展会滚动列表所在的容器。你可以切到任务页观察和滚动，手动跳到另一页面时，Agent 会暂停并等待你。

## 打包与商店分发

```sh
uv build plugins/cc_remote_browser
cc-remote-browser pack-extension /path/to/cc-remote-browser.zip
```

Python 包提供本机桥与 MCP，ZIP 用于提交 Chrome 网上应用店。商店分配 ID 后，可用 `cc-remote-browser install --store-id <商城的扩展ID>` 注册对应的 Native Messaging 来源。每次重新注册商店版时都传入该 ID。分发前准备商店截图和隐私披露，说明网页数据通过本机桥返回给发起任务的 Agent 会话，后续处理取决于用户选择的客户端与模型服务。[Chrome 网上应用店](https://developer.chrome.com/docs/webstore/publish) · [Native Messaging](https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging)
