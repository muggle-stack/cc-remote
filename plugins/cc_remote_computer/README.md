# cc-remote Computer for macOS

插件通过本机 stdio MCP 操作 Mac 上的 App 窗口。在 macOS 14 及以上构建，使用系统的 ScreenCaptureKit、Accessibility 和 Core Graphics。App 发现、授权、截图和输入由运行 MCP 的这台 Mac 执行。

## 构建和授权

在仓库根目录构建 helper，并通过 macOS 正常启动这个 App 进入授权流程。

```sh
helper_app=$(sh plugins/cc_remote_computer/build.sh)
open -g -j -n -a "$helper_app" --args --request-access
```

在「系统设置 → 隐私与安全性」中给输出的 `cc-remote Computer.app` 开启辅助功能和屏幕录制。新版 macOS 将辅助功能授权放在「设备控制与数据访问」。系统权限有自己的 App 身份，MCP 另行配置允许操作的 App。开发构建使用 ad hoc 签名。重新构建后若开关仍然开启但 `computer_status` 显示权限不可用，可以仅移除这个 helper 的旧记录并重新添加当前构建。

同一签名的 Helper 重启后会沿用系统权限。长期安装可用 `CC_REMOTE_COMPUTER_SIGN_IDENTITY` 指定稳定的代码签名身份，并在升级时保持 Bundle ID 和安装位置一致。ad hoc 签名的开发包更新后，macOS 可能需要重新确认。

## 运行

在仓库根目录使用安装了 `mcp` SDK 的 Python。按使用的 harness 执行一条注册命令。

```sh
computer_server="$PWD/plugins/cc_remote_computer/server.py"
computer_python="$PWD/.venv/bin/python"

codex mcp add cc_remote_computer -- "$computer_python" -B "$computer_server" --allow-app-requests
claude mcp add --scope user cc_remote_computer -- "$computer_python" -B "$computer_server" --allow-app-requests
agy mcp add cc_remote_computer -- "$computer_python" -B "$computer_server" --allow-app-requests
```

`--allow-app-requests` 让 harness 发现并请求使用 App。用 `--allow-app com.electron.lark --allow-app com.apple.calculator` 可以把请求范围限制为指定的 App。首次使用范围内的 App 时，Mac 会弹出确认。

「仅允许一次」在当前 MCP 连接内有效。直接启动 MCP 的 Antigravity、Codex 或 Claude Code 通过系统签名验证后，可以选「始终允许」。授权记录保存在 macOS 保护的 App 容器中。同一 harness 之后的连接和会话可沿用这份授权，前提是目标 App 仍符合授权时的安装位置与代码签名要求。未经验证的调用方可申请本次连接的授权。升级前保存的授权需要重新确认一次。

`computer_status` 会显示识别到的调用方、能否使用已保存的授权，以及命令行配置的 App 范围。更新插件时请一起重新构建 helper。

撤销某个 App 在所有 harness 中保存的授权时，将 Bundle ID 传给 helper。当前 MCP 连接获准的「仅允许一次」授权会在连接结束时过期。

```sh
"$helper_app/Contents/MacOS/cc-remote-computer" --revoke-app com.electron.lark
```

## 操作窗口

1. 用 `computer_list_apps` 查找可用 App，再用 `computer_open_app` 在后台启动它。
2. 用 `computer_windows` 找到窗口，再用 `computer_inspect` 获取截图、控件和 `snapshot_id`。
3. 优先操作辅助功能控件。可以按按钮、调用控件列出的动作、设置文本或选择文本。需要按视觉位置操作时，用 `computer_click_at`、`computer_scroll` 或 `computer_drag`，坐标以最新截图的左上角为起点。
4. 用 `computer_press_key`、`computer_type_text` 或 `computer_paste` 给观察到的窗口发送输入。键盘输入要求窗口在目标 App 内具有焦点。粘贴通过辅助功能替换所选文本，支持纯文本和 Markdown 源码，无需使用系统剪贴板。
5. 每次操作消耗一次快照。用新的观察确认效果。`dispatched` 表示输入已提交给系统，应用是否处理需要回读。

点击、滚动和拖拽会在窗口内短暂显示独立光标。光标位于目标窗口上方，跟随拖拽并自动隐藏。坐标来自完整窗口截图，窗口移动或缩放后要重新观察。

`computer_set_text` 仍会用 `expected_text` 校验当前值。`computer_press_return` 还会核对提交的文本和焦点。目标窗口或控件变化时需要重新观察。

`computer_status` 会区分系统权限和桌面状态。坐标操作依赖 macOS 的窗口事件 SPI。系统缺少该接口时，可以操作辅助功能控件。检测到锁屏或桌面不可用时，窗口操作会返回错误，解锁后再观察。Mac 的锁屏使用需要独立的系统授权能力。
