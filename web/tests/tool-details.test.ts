import assert from "node:assert/strict";
import { codexSearchResult, compactSearchResult, displayCommand, readableToolInput, readableToolOutput, toolReferences } from "../src/tool-details.ts";

const webAction = { query: "Markdown", action: { type: "search", queries: ["Markdown", "CommonMark"] } };
const echo = "{query: Markdown, action: {type: search, queries: Markdown\nCommonMark}}";
assert.deepEqual(codexSearchResult("webSearch", "web_search", webAction, echo),
  { kind: "codex-web", action: "search", queries: ["Markdown", "CommonMark"], links: [], note: "" });
const lateEcho = "{query: truncated ..., action: {type: search, query: , queries: first\nsecond}}";
assert.deepEqual(codexSearchResult("webSearch", "web_search", {}, lateEcho),
  { kind: "codex-web", action: "search", queries: ["first", "second"], links: [], note: "" });
assert.equal(codexSearchResult("webSearch", "web_search", {}, lateEcho + " Timeout"), null);
const source = { title: "Manual", url: "https://docs.example.com/intro" };
const sources = JSON.stringify([source, source]);
assert.deepEqual(codexSearchResult("webSearch", "web_search", { query: "first ...",
  action: { type: "search", query: null, queries: ["first", "first", "second"] } }, sources),
  { kind: "codex-web", action: "search", queries: ["first", "second"],
    links: [{ ...source, host: "docs.example.com" }], note: "" });
assert.deepEqual(codexSearchResult("webSearch", "web_search", { action: { type: "search", query: "words" } }, ""),
  { kind: "codex-web", action: "search", queries: ["words"], links: [], note: "" });
for (const url of ["javascript:alert(1)", "file:///tmp/q", "https://user:pass@test.org", "http://bad:99999"]) {
  assert.equal(codexSearchResult("webSearch", "web_search", { action: { type: "openPage", url } }, ""), null);
  assert.equal(codexSearchResult("webSearch", "web_search", webAction, JSON.stringify([{ title: "bad", url }])), null);
}
assert.equal(codexSearchResult("webSearch", "web_search", webAction, sources + "\nwarning"), null);
assert.equal(codexSearchResult("webSearch", "web_search", webAction, echo + "\nTimeout"), null);
assert.equal(codexSearchResult("webSearch", "web_search", { query: "Markdown" }, echo), null);
const searchAction = { type: "search", query: "renderMarkdown" };
const sourceHit = "src/export.ts:18:renderMarkdown(title, body)";
assert.deepEqual(codexSearchResult("search", "command", { actions: [searchAction] }, sourceHit),
  { kind: "code", query: "renderMarkdown", files: [{ path: "src/export.ts", hits: [{ line: "18", text: "renderMarkdown(title, body)" }] }] });
assert.deepEqual(codexSearchResult("listFiles", "command", { actions: [{ type: "listFiles" }] }, "src/export.ts"),
  { kind: "files", paths: ["src/export.ts"] });
for (const actions of [undefined, [null], [{ type: "read" }], [searchAction, { type: "read" }]]) {
  assert.equal(codexSearchResult("shell", "command", { actions }, sourceHit), null);
}
assert.equal(codexSearchResult("search", "command", { actions: [searchAction] }, sourceHit + "\nwarning"), null);
assert.equal(codexSearchResult("search", "mcp", { query: "renderMarkdown" }, sourceHit), null);
assert.equal(codexSearchResult("tool_search", "tool", {}, sourceHit), null);

assert.equal(displayCommand("/bin/zsh -lc 'rg -n needle src'"), "rg -n needle src");
assert.equal(displayCommand(["/bin/bash", "-lc", "printf '%s' hello"]), "printf '%s' hello");
assert.equal(displayCommand("zsh -lc 'echo' 'extra argument'"), "zsh -lc 'echo' 'extra argument'");
assert.equal(displayCommand("echo $(secret)"), "echo $(secret)");
assert.deepEqual(readableToolInput({ pattern: "needle", path: "src", glob: "*.ts" }), [
  { label: "文件", text: "src" }, { label: "搜索内容", text: "needle" },
  { label: "搜索范围", text: "*.ts" },
]);
const wrapped = JSON.stringify([{ i: 0, status: "fulfilled", value: {
  chunk_id: "chunk", output: "src/main.ts:12: matched", exit_code: 0,
} }, { i: 1, status: "fulfilled", value: {
  output: "test failed", exit_code: 1,
} }]);
assert.deepEqual(readableToolOutput(wrapped), {
  text: "src/main.ts:12: matched\n\ntest failed\n退出码：1", unwrapped: true,
});
assert.equal(readableToolOutput(JSON.stringify({ content: [
  { type: "text", text: JSON.stringify({ output: "2 passed", wall_time_seconds: 0.3 }) },
] })).text, "2 passed");
const business = { output: "business field", customer: "keep me" };
assert.deepEqual(JSON.parse(readableToolOutput(JSON.stringify(business)).text), business);
assert.equal(readableToolOutput(JSON.stringify(business)).unwrapped, false);
assert.deepEqual(readableToolOutput("plain\n<script>not HTML</script>"), {
  text: "plain\n<script>not HTML</script>", unwrapped: false,
});
const large = "x".repeat(600_000);
assert.equal(readableToolOutput(large).text, large);
const ref = "{type: tool_reference, tool_name: mcp__cc-remote-ask__ask_user}";
assert.deepEqual(toolReferences(ref + "\n" + ref + "\n{type: tool_reference, tool_name: Read}"),
  ["mcp__cc-remote-ask__ask_user", "Read"]);
assert.deepEqual(toolReferences('{"tool_name":"Grep","type":"tool_reference"}'), ["Grep"]);
assert.deepEqual(toolReferences("[]"), []);
for (const raw of [ref + "\npermission denied", "text " + ref, ref.slice(0, -2),
  '{"tool_name":"Read","type":"tool_reference","warning":"not allowed"}', large]) {
  assert.equal(toolReferences(raw), null);
}
assert.deepEqual(compactSearchResult("ToolSearch", {}, ref),
  { kind: "tools", names: ["mcp__cc-remote-ask__ask_user"] });
for (const tool of ["Grep", "Glob", "WebSearch", "mcp__docs__search", "Search"]) {
  assert.equal(compactSearchResult(tool, { query: "select:Read" }, ref), null);
}
assert.deepEqual(compactSearchResult("Grep", { pattern: "a+" }, "C:\\src\\a.ts:3:  text: here\r\nC:\\src\\a.ts:7:a+"),
  { kind: "code", query: "a+", files: [{ path: "C:\\src\\a.ts", hits: [
    { line: "3", text: "  text: here" }, { line: "7", text: "a+" },
  ] }] });
assert.equal(compactSearchResult("Grep", {}, "src/a.ts:1:ok\nstderr: truncated"), null);
assert.equal(compactSearchResult("Grep", { output_mode: "count" }, "src/a.ts:1:value"), null);
assert.equal(compactSearchResult("Glob", {}, "ok.md\npermission denied"), null);
assert.equal(compactSearchResult("Glob", {}, "a.md\n".repeat(129)), null);
assert.equal(compactSearchResult("Glob", {}, large), null);
assert.deepEqual(compactSearchResult("Glob", {}, "map/图层.geojson\r\nroute.geojson"),
  { kind: "files", paths: ["map/图层.geojson", "route.geojson"] });
const links = '[{"title":"Map","url":"https://example.org/docs"}]';
assert.deepEqual(compactSearchResult("WebSearch", { query: "map" },
  'Web search results for query: "map"\n\nLinks: ' + links + "\n\nText after sources."),
{ kind: "web", links: [{ title: "Map", url: "https://example.org/docs", host: "example.org" }],
  note: "Text after sources." });
for (const raw of ["Links: [", '[{"title":"Open","url":"javascript:alert(1)"}]',
  '[{"title":"hidden","url":"https://user:password@example.org"}]', links + "\nwarning",
  '[{"title":"Map","url":"https://example.org","extra":"do not lose"}]']) {
  assert.equal(compactSearchResult("WebSearch", {}, raw), null);
}
console.log("tool detail presentation passed");
