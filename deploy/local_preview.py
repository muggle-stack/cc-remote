"""Foreground, loopback-only trial using native Wrapper code and the Release Web build."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import sys


ROOT = Path(__file__).resolve().parents[1]


def validate_bundles(relay: Path) -> Path:
    from deploy.release_manifest import load_manifest, validate_release_directory
    from deploy.validate_protocol_bundle import validate_protocol_bundle

    wrapper = validate_release_directory(
        ROOT, expected_role="wrapper", expected_system=platform.system().lower(),
        expected_arch={"aarch64": "arm64", "amd64": "x86_64"}.get(platform.machine(), platform.machine()),
    )
    assets = load_manifest(relay / "release-manifest.json")
    if assets["role"] != "relay" or any(assets[key] != wrapper[key] for key in (
        "product_version", "git_sha", "protocol_version", "python",
    )):
        raise ValueError("两个安装包的版本或构建来源不一致，请下载同一次发布的文件。")
    web = relay / "web/dist"
    validate_protocol_bundle(ROOT / "cc_remote/protocol.py", web / "cc-remote-build.json")
    if not (web / "index.html").is_file():
        raise ValueError("安装包缺少网页文件。")
    return web


async def serve(web: Path, state: Path, listener: socket.socket) -> None:
    import uvicorn
    from cc_remote.config import RelayConfig, validate_relay_config
    from cc_remote.relay.server import create_app

    host, port = listener.getsockname()
    origin = f"http://{host}:{port}"
    # Do not load a deployment .env or expose the web login secret to the Wrapper.
    cfg = RelayConfig(
        host=host, port=port, public_origin=origin, static_dir=str(web), local_preview=True,
        allow_private_origins=False, login_password=secrets.token_urlsafe(18),
        session_secret=secrets.token_hex(32), wrapper_token=secrets.token_hex(32),
        wrapper_tokens_json="", login_users_json="",
        push_db_path=str(ROOT / "preview-push.sqlite3"), device_db_path=str(ROOT / "preview-devices.sqlite3"),
    )
    validate_relay_config(cfg)
    server = uvicorn.Server(uvicorn.Config(
        create_app(cfg), host=host, port=port, access_log=False, proxy_headers=False,
        ws_max_size=cfg.ws_max_size_bytes, ws_max_queue=2, log_level="warning",
    ))
    env = dict(os.environ, CC_REMOTE_STATE_DIR=str(state), CC_CWD=os.getcwd(),
               CC_REMOTE_DEVICE_CONFIG=str(ROOT / "unused-device.json"), CC_REMOTE_MACHINE_ID="default",
               CLAUDE_WORK_ROOT=str(state / "claude-work"), CODEX_WORK_ROOT=str(state / "codex-work"),
               WRAPPER_TOKEN=cfg.wrapper_token, RELAY_URL=f"ws://{host}:{port}/ws")
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", str(ROOT / "deploy/wrapper_main.py"),
        cwd=ROOT, env=env, stdin=asyncio.subprocess.DEVNULL,
    )
    web_task = asyncio.create_task(server.serve(sockets=[listener]))
    worker_task = asyncio.create_task(worker.wait())
    try:
        while not server.started and not web_task.done() and not worker_task.done():
            await asyncio.sleep(0.05)
        if server.started:
            print(f"\n本机体验  {origin}\n临时登录口令  {cfg.login_password}\n"
                  "仅本机可访问。使用本机引擎和真实文件，按 Ctrl+C 结束体验。\n", flush=True)
        await asyncio.wait((web_task, worker_task), return_when=asyncio.FIRST_COMPLETED)
        if worker_task.done() and not server.should_exit:
            raise SystemExit(f"设备端意外退出（{worker.returncode}），请检查上面的启动日志。")
        await web_task
    finally:
        server.should_exit = True
        if worker.returncode is None:
            try:
                worker.terminate()
                await asyncio.wait_for(worker.wait(), timeout=10)
            except ProcessLookupError:
                pass
            except asyncio.TimeoutError:
                worker.kill()
                await worker.wait()
        await asyncio.gather(web_task, worker_task, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("relay", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    web = validate_bundles(args.relay)
    if args.check:
        return
    if os.geteuid() == 0 or not sys.stdout.isatty():
        raise SystemExit("请使用普通用户在交互式终端运行。")
    os.umask(0o077)
    # Retain the user's CLI search path and native accounts, not service overrides.
    keep = {"HOME", "USER", "LOGNAME", "LANG", "PATH", "TMPDIR", "SHELL", "TERM", "CODEX_HOME",
            "CLAUDE_BIN", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE"}
    for name in list(os.environ):
        if name.upper() not in keep:
            del os.environ[name]
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["LOG_LEVEL"] = "WARNING"
    # Uvicorn restores and re-raises these on shutdown. Unwind through the
    # worker cleanup even if the controlling terminal closes.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.default_int_handler)
    state = Path.home() / ".cc-remote/local-preview"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "preview.lock").open("a") as lock, socket.socket() as listener:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("本机体验已运行，请先关闭之前的终端。") from None
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        try:
            asyncio.run(serve(web, state, listener))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
