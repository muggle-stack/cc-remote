"""Compatibility entry point for the standalone browser plugin."""

from plugins.cc_remote_browser.server import (
    EXTENSION,
    TOOL_NAMES,
    browser_call,
    extension_id,
    install,
    installed_state,
    main,
    mcp_server,
)

__all__ = ["EXTENSION", "TOOL_NAMES", "browser_call", "extension_id", "install", "installed_state", "mcp_server"]

if __name__ == "__main__":
    main()
