"""Version selection and updates through the native plugin manager."""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4
import json
import hashlib
import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DshError, MODERN_DSH_VERSIONS
from cc_remote.wrapper.dsh_watch import current_host


def source_id(row):
    return hashlib.sha256(row["url"].encode()).hexdigest()[:32]


async def sources(client):
    rows = await client.rpc("pluginMarket/listIndexes")
    capabilities = {"revision": sources_revision(rows), "gitSupported": await client.host_version() in MODERN_DSH_VERSIONS}
    return [DshItem(id=source_id(row), title=(label(row.get("title")) or f"插件源 {index + 1} · {urlsplit(row['url']).hostname or '本机'}")[:2048],
                   data={"url": public_url(row["url"]), **capabilities})
            for index, row in enumerate(rows[:128])] or [DshItem(id="sources-empty", state="empty", data=capabilities)]


def label(value):
    if isinstance(value, str):
        return value[:4096]
    if isinstance(value, dict):
        return next((value[key][:4096] for key in ("zh-CN", "zh", "en", "en-US") if isinstance(value.get(key), str)), "")
    return ""


def git_index(value, path=None, ref=None):
    """Match the native Git index key. Never forward arbitrary query parameters."""
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\\#\x00-\x1f\x7f]", value):
        raise ValueError
    if value.startswith("git@github.com:"):
        value = "ssh://git@github.com/" + value.split(":", 1)[1]
    parts = urlsplit(value.removeprefix("git+"))
    if parts.scheme not in {"https", "ssh"} or not parts.hostname or parts.password is not None:
        raise ValueError
    if parts.scheme == "ssh":
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", parts.username or ""):
            raise ValueError
    elif parts.username is not None:
        raise ValueError
    host = parts.hostname.encode("idna").decode("ascii")
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host) or host.startswith("-"):
        raise ValueError
    authority = f"[{host}]" if ":" in host else host
    if parts.port is not None and (parts.scheme != "https" or parts.port != 443):
        authority += f":{parts.port}"
    repo = parts.path
    if not repo.strip("/") or any(s in {".", ".."} for s in repo.split("/")):
        raise ValueError
    if authority == "github.com":
        if not re.fullmatch(r"/[\w.-]+/[\w.-]+/?", repo, re.ASCII):
            raise ValueError
        repo = repo.rstrip("/").removesuffix(".git") + ".git"
    options = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2, errors="strict")
    params = dict(options)
    if len(params) != len(options) or set(params) - {"path", "ref"}:
        raise ValueError
    path = path or params.get("path", "index.json")
    ref = ref or params.get("ref")
    if (not isinstance(path, str) or re.search(r"[\x00-\x1f\x7f\\]", path)
            or any(s in {"", ".", ".."} for s in path.split("/"))):
        raise ValueError
    query = {}
    if path != "index.json":
        query["path"] = path
    if ref is not None:
        if (not isinstance(ref, str) or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", ref) or ref in {"@", "HEAD"}
                or ref.startswith("-") or ".." in ref or "@{" in ref or ref.endswith(".")
                or any(not s or s.startswith(".") or s.endswith(".lock") for s in ref.split("/"))):
            raise ValueError
        query["ref"] = ref.lower() if re.fullmatch(r"[a-fA-F0-9]{40}", ref) else ref
    user = f"{parts.username}@" if parts.username else ""
    result = f"git+{parts.scheme}://{user}{authority}{quote(repo, safe='/%:@+,$&;=')}"
    if query:
        result += "?" + urlencode(query).replace("~", "%7E")
    if len(result) > 2048:
        raise ValueError
    return result


def public_url(value):
    try:
        if value.startswith("git+"):
            return git_index(value)
        parts = urlsplit(value)
        return value if parts.scheme in {"http", "https"} and parts.hostname and not (parts.username or parts.password or parts.query or parts.fragment) else None
    except ValueError:
        return None


def sources_revision(rows):
    return hashlib.sha256(json.dumps([row["url"] for row in rows]).encode()).hexdigest()


async def change_source(client, body):
    rows = await client.rpc("pluginMarket/listIndexes")
    if body.get("revision") != sources_revision(rows):
        raise DshError("source_conflict", "插件源清单已变化，请刷新后重新修改。")
    urls = [row["url"] for row in rows]
    if body["action"] == "market_source_add":
        url = body.get("url")
        if body.get("git") is True or (isinstance(url, str) and url.startswith("git+")):
            if await client.host_version() not in MODERN_DSH_VERSIONS:
                raise DshError("unsupported", "当前 DSH 不支持 Git 插件源。")
            try:
                url = git_index(url, body.get("path"), body.get("ref"))
            except ValueError:
                raise DshError("invalid_source", "请检查 Git 仓库地址、索引相对路径和分支。请勿填写密码或令牌。") from None
        elif not isinstance(url, str) or len(url) > 2048 or not public_url(url) or any(char.isspace() for char in url):
            raise DshError("invalid_source", "请输入不含账号、密钥、查询参数或片段的 HTTP(S) 插件索引地址。")
        if url in urls:
            raise DshError("source_duplicate", "这个插件源已添加。")
        if len(urls) >= 128:
            raise DshError("source_limit", "插件源数量已达上限。")
        urls.append(url)
    else:
        selected = next((row for row in rows if source_id(row) == body.get("source")), None)
        if not selected:
            raise DshError("source_missing", "这个插件源已被移除，请刷新。")
        urls.remove(selected["url"])
    await client.rpc("pluginMarket/setIndexes", {"urls": urls})
    actual = await client.rpc("pluginMarket/listIndexes")
    if [row["url"] for row in actual] != urls:
        raise DshError("source_unknown", "插件源保存结果未确认，请刷新核实。", outcome_unknown=True)
    return "插件源已保存。"


async def market_listing(client, query):
    name = query.get("name")
    if not isinstance(name, str) or not name or len(name) > 256:
        raise DshError("invalid_control", "插件名称无效。")
    rows = await client.rpc("pluginMarket/listIndexes")
    source = next((row for row in rows if source_id(row) == query.get("source")), None)
    if not source:
        raise DshError("source_missing", "插件源已变化，请重新搜索。")
    page = await client.rpc("pluginMarket/search", {"url": source["url"], "query": {
        "text": name, "sort": {"kind": "relevance"}, "offset": 0, "limit": 100}})
    entry = next((row for row in page.get("entries", []) if row.get("name") == name), None)
    if not entry:
        raise DshError("plugin_missing", "插件已不在当前来源中，请重新搜索。")
    return source, entry


async def market_entry(client, query):
    source, entry = await market_listing(client, query)
    version = next((row for row in entry.get("versions", []) if row.get("version") == query.get("version")), None)
    if not version:
        raise DshError("plugin_version", "这个版本已不可用，请重新搜索。")
    return source, entry, version


async def install_target(client, body):
    _, entry, version = await market_entry(client, body)
    if entry.get("installation", {}).get("status") != "not-installed":
        raise DshError("plugin_installed", "插件已安装，请刷新后在详情中管理。")
    if version.get("compatibility", {}).get("compatible") is not True:
        raise DshError("plugin_version", "这个插件版本与当前 DSH 不兼容。")
    return version["install"]


async def detail(client, query):
    if query.get("source"):
        source, _, _ = await market_entry(client, query)
        value = await client.rpc("pluginMarket/readEntryDetail", {"url": source["url"],
            "name": query["name"], "version": query["version"], "language": "zh-CN"})
    else:
        name = query.get("name")
        if not isinstance(name, str) or not name or len(name) > 256:
            raise DshError("invalid_control", "插件名称无效。")
        value = await client.rpc("pluginManager/readBundleDetail", {"name": name, "language": "zh-CN"})
    markdown = value.get("markdown", "") if value.get("status") == "found" else ""
    if not isinstance(markdown, str):
        raise DshError("plugin_detail", "插件详情格式不兼容。")
    return [DshItem(id=query["name"], detail=markdown[:65536], state="found" if markdown else "none",
                    data={"truncated": len(markdown) > 65536})]


def update_method(bundle):
    if bundle.get("readOnlyReason") or bundle.get("error"):
        return None
    if "update" in bundle:
        return bundle["update"] if bundle["update"] in ("registry", "git") else None
    return "registry" if bundle.get("updatable") is True else None


async def git_candidates(client, query):
    # Git updates must be pinned by a configured market, not a browser spec.
    # Only the Host can compare the installed repository + subdirectory.
    source, entry = await market_listing(client, query)
    bundle = next((b for b in await client.rpc("pluginManager/listBundles") if b["name"] == entry["name"]), {})
    if update_method(bundle) != "git":
        raise DshError("plugin_version", "安装来源已变更，请刷新插件列表。")
    candidates = {}
    for row in entry["versions"][:128]:
        spec = row.get("install", {}).get("spec")
        if (row.get("update") is not True or row.get("compatibility", {}).get("compatible") is not True
                or not isinstance(spec, str) or not spec):
            continue
        version = row["version"]
        # Re-read and bind the exact pin and installed copy again at click time.
        revision = hashlib.sha256(json.dumps([source_id(source), bundle["name"], bundle.get("version"),
                                              bundle.get("source"), version, spec]).encode()).hexdigest()
        candidates[version] = (revision, spec)
    return candidates


async def versions(client, name):
    if not isinstance(name, str) or not name or len(name) > 256:
        raise DshError("invalid_control", "插件包名无效。")
    value = await client.rpc("pluginManager/listVersions", {"name": name})
    if value.get("status") != "listed":
        messages = {"not-updatable": "此插件随 DSH 更新，不支持单独更新。",
                    "not-found": "插件源没有这个包。", "network": "无法连接插件源，请稍后重试。"}
        raise DshError("plugin_versions", messages.get(value.get("problem"), "暂时无法读取插件版本。"))
    return value


async def read(client, cmd):
    try:
        query = json.loads(cmd.query)
        if not isinstance(query, dict) or query.get("versions") is not True:
            raise ValueError
    except (ValueError, TypeError):
        raise DshError("invalid_control", "插件版本请求无效。") from None
    if query.get("git") is True:
        candidates = await git_candidates(client, query)
        return [DshItem(id=version, title=version, state="compatible",
                        data={"revision": revision, "prerelease": "-" in version})
                for version, (revision, _) in candidates.items()]
    host_version = await client.host_version()
    value = await versions(client, query.get("name"))
    # Do not forward registry credentials or native diagnostic strings.
    return [DshItem(id=row["version"], title=row["version"],
        state="compatible" if row.get("bundle") and not row.get("incompatible") else "incompatible",
        data={key: row[key] for key in ("version", "tags", "prerelease", "publishedAt") if key in row} |
             {"deprecated": bool(row.get("deprecated")),
              **({"exemption": row["incompatible"]["runtimeVersion"]}
                 if row.get("bundle") and isinstance(row.get("incompatible"), dict)
                 and host_version in MODERN_DSH_VERSIONS
                 and row["incompatible"].get("runtimeVersion") == host_version
                 and row["incompatible"].get("name") == query.get("name")
                 and row["incompatible"].get("version") == row["version"] else {})}) for row in value.get("versions", [])[:128]]


async def update(client, body, request_id, *, install=None):
    name, version = body.get("name"), body.get("version")
    if not isinstance(version, str) or not version or len(version) > 128:
        raise DshError("invalid_control", "请选择插件版本。")
    # Revalidate against native metadata at click time; no arbitrary package spec
    # or registry may be smuggled in through the version selector.
    if body.get("git") is True:
        candidate = (await git_candidates(client, body)).get(version)
        if not candidate or candidate[0] != body.get("revision"):
            raise DshError("plugin_version", "Git 更新目标已变化，请重新检查更新。")
        options = {"spec": candidate[1]}
    else:
        value = await versions(client, name)
        if not any(row.get("version") == version and row.get("bundle") and not row.get("incompatible")
                   for row in value.get("versions", [])):
            raise DshError("plugin_version", "这个版本不可用或与当前 DSH 不兼容，请重新读取版本。")
        options = {"registry": value["registry"]}
    outcome = await client.rpc("pluginManager/updateBundle", {"name": name, "version": version,
        "options": {"requestId": request_id, **options}}, **(install.start() if install else {}))
    result = outcome.get("result", {})
    application = result.get("application")
    if application in {"failed", "cancelled"}:
        restore = outcome.get("restore")
        if restore:
            restored = restore.get("application")
            suffix = {"applied": "原版本已恢复。", "restart-required": "原版本已恢复，需重启 DSH 后生效。",
                      "overridden": "原版本已恢复，但被其他配置覆盖。"}.get(restored, "原版本未能确认恢复，请检查原生插件状态。")
        else:
            suffix = "请刷新查看当前插件状态。"
        raise DshError("plugin_update", ("更新已取消；" if application == "cancelled" else "更新失败；") + suffix)
    if outcome.get("step") != "install":
        raise DshError("plugin_update_incomplete", "更新尚未完成。" + result_text(application))
    return result_text(application, update=True)


def result_text(application, *, update=False):
    messages = {"applied": "插件更新已生效。" if update else "插件设置已生效。",
                "restart-required": "已保存，需重启 DSH 后生效；当前会话继续运行。",
                "overridden": "已保存，但当前被其他配置覆盖。"}
    if application not in messages:
        raise DshError("plugin_result", "插件操作未确认成功，请刷新原生插件状态。",
                       outcome_unknown=application not in {"failed", "cancelled"})
    return messages[application]


@dataclass
class Installation:
    request_id: str
    generation: str | None
    started: bool = False
    cancelled: bool = False

    def start(self):
        if self.cancelled:
            raise DshError("cancelled", "已取消安装。")
        self.started = True
        return {"generation": self.generation} if self.generation else {}


@asynccontextmanager
async def installation(runtime, cmd, token):
    if not token:
        yield Installation(cmd.cmd_id, None)
        return
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", token):
        raise DshError("invalid", "安装请求无效。")
    key = cmd.client_id, cmd.sid, token
    active = runtime.features.installations
    if key in active:
        raise DshError("duplicate", "此安装已在运行。")
    # The native install registry is global. Never share a caller-provided
    # command id across different owners or reuse it after a reconnect.
    install = Installation(uuid4().hex, getattr(runtime.client, "generation", None))
    active[key] = install
    try:
        yield install
    finally:
        active.pop(key, None)


async def cancel(runtime, cmd, body):
    operation = body.get("operation")
    if not isinstance(operation, str):
        raise DshError("invalid", "安装请求无效。")
    key = cmd.client_id, cmd.sid, operation
    entry = runtime.features.installations.get(key)
    if not entry:
        raise DshError("not_running", "当前没有可取消的安装。")
    if not entry.started:
        entry.cancelled = True
        return "已取消安装，未开始写入。"
    result = await runtime.client.rpc("pluginManager/cancelInstall", {"requestId": entry.request_id},
                                      generation=entry.generation)
    if result.get("status") != "cancelled":
        raise DshError("too_late", "未能取消，请等待原安装结果。")
    return "已请求取消，正在核对安装结果。"


async def exemptions(client):
    generation = await current_host(client)
    result = await client.rpc("pluginManager/listVersionExemptions", generation=generation)
    return [DshItem(id=hashlib.sha256(f"{pkg}@{version}".encode()).hexdigest(), title=pkg,
                    detail=version, state="exemption") for pkg, versions in result["exemptions"].items()
            for version in versions][:256]


async def change_exemption(client, body):
    generation = await current_host(client)
    package = body.get("package")
    version = body.get("runtime")
    enabled = body.get("enabled")
    if type(enabled) is not bool or not isinstance(package, str) or not isinstance(version, str):
        raise DshError("invalid", "请指定确切的插件和 DSH 版本。")
    args = {"packageVersion": package, "runtimeVersion": version, "enabled": enabled}
    if enabled:
        name, _, target = package.rpartition("@")
        if version != await client.host_version() or body.get("acceptRisk") is not True or not name or not target:
            raise DshError("invalid", "未确认此插件版本的兼容性风险。")
        listing = await versions(client, name)
        def matches(row):
            problem = row.get("incompatible")
            return (row.get("bundle") and row["version"] == target and isinstance(problem, dict)
                    and problem.get("name") == name and problem.get("version") == target
                    and problem.get("runtimeVersion") == version)
        if not any(matches(row) for row in listing["versions"]):
            raise DshError("invalid", "插件版本已变化，请重新检查。")
        args["acceptRisk"] = True
    elif not any(r.title == package and r.detail == version for r in await exemptions(client)):
        raise DshError("invalid", "兼容性例外已变化，请刷新。")
    result = await client.rpc("pluginManager/setVersionExemption", args, generation=generation)
    return result_text(result.get("application"))
