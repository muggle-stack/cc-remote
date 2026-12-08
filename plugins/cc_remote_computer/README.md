# cc-remote Computer for macOS

插件通过本机 stdio MCP 操作 Mac 上的 App 窗口。在 macOS 14 及以上构建，使用系统的 ScreenCaptureKit、Accessibility 和 Core Graphics。App 发现、授权、截图和输入由运行 MCP 的这台 Mac 执行。

## 构建和授权

在 Mac 上安装 Xcode 命令行工具。从解包后的 macOS Wrapper 目录或源码仓库根目录构建 helper，并启动 App 进入授权流程。把 helper 放到用户的私有目录，可以在 Wrapper 更新后沿用同一个 App 路径。

```sh
helper_root="$HOME/.cc-remote/computer-use"
install -d -m 700 "$helper_root"
helper_app=$(sh plugins/cc_remote_computer/build.sh "$helper_root")
open -g -j -n -a "$helper_app" --args --request-access
```

在「系统设置 → 隐私与安全性」中给输出的 `cc-remote Computer.app` 开启辅助功能和屏幕录制。新版 macOS 将辅助功能授权放在「设备控制与数据访问」。系统权限有自己的 App 身份，MCP 另行配置允许操作的 App。开发构建使用 ad hoc 签名。重新构建后若开关仍然开启但 `computer_status` 显示权限不可用，可以仅移除这个 helper 的旧记录并重新添加当前构建。

同一签名的 Helper 重启后会沿用系统权限。长期安装可用 `CC_REMOTE_COMPUTER_SIGN_IDENTITY` 指定稳定的代码签名身份，并在升级时保持 Bundle ID 和安装位置一致。ad hoc 签名的开发包更新后，macOS 可能需要重新确认。

## 运行

在同一个 Wrapper 或源码目录使用安装了 `mcp` SDK 的 Python。按使用的 harness 执行一条注册命令。

```sh
computer_server="$PWD/plugins/cc_remote_computer/server.py"
computer_python="$PWD/.venv/bin/python"
helper_app="$HOME/.cc-remote/computer-use/cc-remote Computer.app"

codex mcp add cc_remote_computer -- "$computer_python" -B "$computer_server" --helper "$helper_app" --allow-app-requests
claude mcp add --scope user cc_remote_computer -- "$computer_python" -B "$computer_server" --helper "$helper_app" --allow-app-requests
agy mcp add cc_remote_computer -- "$computer_python" -B "$computer_server" --helper "$helper_app" --allow-app-requests
```

`--allow-app-requests` 让 harness 发现并请求使用 App。用 `--allow-app com.electron.lark --allow-app com.apple.calculator` 可以把请求范围限制为指定的 App。首次使用范围内的 App 时，Mac 会弹出确认。

「仅允许一次」在当前 MCP 连接内有效。直接启动 MCP 的 Antigravity、Codex 或 Claude Code 通过系统签名验证后，可以选「始终允许」。授权记录保存在 macOS 保护的 App 容器中。同一 harness 之后的连接和会话可沿用这份授权，前提是目标 App 仍符合授权时的安装位置与代码签名要求。未经验证的调用方可申请本次连接的授权。升级前保存的授权需要重新确认一次。

`computer_status` 会显示识别到的调用方、能否使用已保存的授权，以及命令行配置的 App 范围。更新插件时请一起重新构建 helper。如果注册命令指向旧版 Wrapper 的版本目录，用新目录重新注册 MCP。

撤销某个 App 在所有 harness 中保存的授权时，将 Bundle ID 传给 helper。当前 MCP 连接获准的「仅允许一次」授权会在连接结束时过期。

```sh
"$helper_app/Contents/MacOS/cc-remote-computer" --revoke-app com.electron.lark
```

### CC Remote 中的 Gemini

按上面的步骤将 helper 构建到当前用户的私有安装目录后，Wrapper 会为新建或重新打开的 Gemini Code 会话挂载它。Auto 模式下，目标 App 的首次访问和已保存授权由 helper 管理。只通过 CC Remote 使用时，可移除单独注册的同名 agy MCP，再重开会话。

## 操作窗口

新版操作入口随新版 helper 启用。旧版 helper 继续提供逐步操作入口。

1. `computer_get_app_state` 接收 `app` 名称或 Bundle ID。默认观察已获准 App 的焦点窗口。多个窗口无法区分时，返回可选的 `window_id`。`open: true` 可在后台启动 App，或在首次需要时请求 Mac 本机授权。
2. `query` 可查找按钮文字、列表项等目标。命中标签时，工具会返回该标签对应的可点击父控件。用 `computer_click` 和 `control_id` 点击，响应中的 `state` 带回新窗口、焦点和 `snapshot_id`。
3. `computer_type_text` 可用最新 `state` 中的 `control_id` 向未变化的输入框插入中文或多行文本。`computer_paste` 也可使用已有焦点。新版 helper 需要能读取编辑器的文本和选区，并在恢复剪贴板前核对插入结果。目标文本已经相同时直接返回回读状态。2 秒内没有确认会恢复原内容并报告未确认。期间有新的复制时，会保留新内容。遇到未确认先观察再决定下一步。macOS 可能提示授权读取剪贴板。
4. `computer_press_key` 使用回读出的 `snapshot_id` 发送 `Return`。helper 在本机核对输入框的焦点和原始文本。提交后检查响应里的 `state`，例如输入框是否清空、新文本是否出现。`dispatched` 表示按键已交给系统。

每次操作消耗一次快照。如果焦点或目标变化，响应会停止操作并尽可能带回最新状态。用最新的 `state` 继续操作，遇到缺失状态时重新调用 `computer_get_app_state`。

在点击后会异步更新的界面上，可以用 `computer_click` 的 `wait_for` 把点击和确认放在同一次调用中。先用 `computer_get_app_state` 获取快照，然后按目标选择一种条件。

- `{"window_changed": true}` 等待同一 App 的另一个焦点窗口。
- `{"control": {"scope": "focused", "role": "AXTextArea", "text": "当前任务"}}` 等待焦点控件的可访问文本包含指定内容。`scope` 可以选 `selected` 来检查已选中控件，或选 `window` 在当前窗口内查找。`role` 可省略。

`timeout_ms` 设置查找条件的等待预算，默认 1200 ms，范围 50–2000 ms。匹配时返回 `wait_for.status: "matched"` 和可继续使用的 `state.snapshot_id`。超时或回读时目标又有变化，返回 `timed_out` 或 `unconfirmed`，并省去可操作的快照 ID。此时重新观察界面后再决定下一步。每次调用只派发一次点击。

需要看图时传 `screenshot: true`。没有可用辅助功能控件时会自动附图。`computer_click` 的 `point` 使用截图内的相对比例，左上角为 `(0, 0)`，两个值均小于 `1`。`computer_click_at`、`computer_scroll` 和 `computer_drag` 默认使用截图像素，设置 `coordinate_space: "normalized"` 后可传相对比例。

用 `query: "AXTextField"` 和 `table: {"row_text":["2026-12-02","机器人"],"column":"工时时长"}` 可以在一次观察中定位输入框。每个行文字条件都须命中。传入 `table` 时，返回的控件包含行文字、表格和行列序号，以及可识别的列名。`column_inferred` 表示列名来自匹配的首行文字。操作前会检查观察到的行和列是否仍然对应目标。

`computer_replace_text` 接受最新快照、`control_id`、`expected_text` 和新 `text`。它用普通键盘输入替换文字，并确认输入框回读值。`blur: true` 在确认值后按 Tab，让页面处理失焦。`wait_for` 可等待一个唯一的页面反馈。`value_observed` 和 `wait_for.status` 分别表示输入框回读、页面反馈，`steps` 列出已发送的操作。焦点发生变化时，`failure` 会说明原焦点、当前焦点和被拦截的操作，并带回可用的新状态。

独立光标位于普通 App 窗口上方，并随操作位置和目标窗口移动。目标窗口关闭后，保留最近位置直到回合结束或超时。CC Remote 的 Gemini 按回合收起光标。直接注册的 stdio MCP 在 60 秒没有位置更新后收起光标。锁屏或连接断开也会清除光标。

已有的 `computer_list_apps`、`computer_open_app`、`computer_windows` 和 `computer_inspect` 可用于逐步诊断。`computer_actions` 可把同一焦点下最多六个键盘或粘贴动作放进一次请求，并用 `query`、`table` 或 `wait_for` 控制回读。`computer_set_text` 和 `computer_press_return` 也支持传入 `expected_text` 做显式核对。

`computer_status` 会区分系统权限和桌面状态。坐标操作依赖 macOS 的窗口事件 SPI。系统缺少该接口时，可以操作辅助功能控件。检测到锁屏或桌面不可用时，窗口操作会返回错误，解锁后再观察。Mac 的锁屏使用需要独立的系统授权能力。
