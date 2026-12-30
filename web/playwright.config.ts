import { defineConfig, devices } from "@playwright/test";

const NEW_CHAT_CONTROL_TESTS =
  /session workspace|new-chat controls|default permission picker|256-character profile id|Work multi-account controls/;
const WEBKIT_VIEWER_TESTS = /remote Viewer/;
const WEBKIT_LIVE_INTERACTION_TESTS =
  /async question|side chat scope|right panel layout|live append follows|scrolling a live-dirty history window|returning to a (?:background-grown|loaded) live turn|iOS pointercancel releases process interactions|switching sessions clears retained desktop text selection|nested process disclosures|stationary press opens|dragging a process header|dragging nested process|multi-line IME growth|long paste|composer bounded attachment selection|oversized edited paste|multi-line composer growth|composer action growth|Codex controls stay on one row|queued messages expand|migration picker/;
const WEBKIT_RENDERING_TESTS =
  /generated image|image gallery|external preview|Codex visualize output|Codex file citations|local Markdown file link|mounted message image|two visible images|HTML preview|artifact-(?:presentation|audio|svg|markdown-svg|pdf|stl|gif|invalid-gif)|mobile Markdown source editor|dark desktop code block|Codex settings|Claude settings|history page cache|instant session cache|session cache rejects|canonical image reference|fallback image preview|streaming rerenders|expanded tool batches|Mermaid|chat formulas|Markdown disclosures|Markdown breaks|real wide Robot|pending composer image|profile dots|profile session card (?:only highlights|manual unread)/;
const WEBKIT_GOAL_PLAN_TESTS = /[Pp]lan|[Gg]oal/;
const TURN_REGRESSION_TESTS = /turn regressions|provider capacity/;
const WEBKIT_SELECTION_TESTS =
  /desktop (text selection|native selection|wheel scrolling)|extending a released native selection|late cached-newer page cannot evict an active text selection/;

const WEBKIT_HISTORY_WINDOW_TESTS = /cached-newer|a page is pending|virtualization bounds/;
const WEBKIT_GENERAL_EXCLUSIONS = [
  NEW_CHAT_CONTROL_TESTS,
  WEBKIT_VIEWER_TESTS,
  WEBKIT_LIVE_INTERACTION_TESTS,
  WEBKIT_RENDERING_TESTS,
  WEBKIT_GOAL_PLAN_TESTS,
  WEBKIT_SELECTION_TESTS,
  TURN_REGRESSION_TESTS,
];

export default defineConfig({
  testDir: "./tests",
  testMatch: ["antigravity-browser.spec.ts", "history-browser.spec.ts", "image-preview.spec.ts", "presentation-preview.spec.ts", "svg-animation.spec.ts", "background-tasks.spec.ts", "composer-queue.spec.ts", "themes.spec.ts", "mobile-sidebar.spec.ts", "header-feedback.spec.ts", "app-updates.spec.ts"],
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 2 : 0,
  reporter: "line",
  use: {
    baseURL: "http://127.0.0.1:4174",
    trace: "retain-on-failure",
  },
  webServer: {
    command: "npm run build:presentation && npx vite --host 127.0.0.1 --port 4174",
    url: "http://127.0.0.1:4174/tests/history-browser.html",
    reuseExistingServer: false,
  },
  projects: [
    {
      name: "firefox-image-preview",
      testMatch: ["image-preview.spec.ts", "svg-animation.spec.ts"],
      use: { ...devices["Desktop Firefox"], viewport: { width: 900, height: 720 } },
    },
    {
      name: "chromium",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 900, height: 720 },
      },
    },
    {
      name: "chromium-android-history",
      grep: /history prefetch|live append follows mixed tool|device return paints|navigation reading|notification click|Claude model fallback|async question|turn navigation|Markdown tables preserve/,
      use: { ...devices["Pixel 7"] },
    },
    {
      name: "webkit-desktop-selection",
      grep: /desktop (text selection|native selection|wheel scrolling)|harness menu|turn regressions/,
      use: {
        ...devices["Desktop Safari"],
        viewport: { width: 900, height: 720 },
      },
    },
    {
      name: "webkit",
      grepInvert: [...WEBKIT_GENERAL_EXCLUSIONS, WEBKIT_HISTORY_WINDOW_TESTS],
      use: {
        ...devices["iPhone 15"],
      },
    },
    {
      // Long-history cases have reached the 64-context WebKit churn boundary.
      // Keep their complete assertions in a fresh browser, alongside general UI.
      name: "webkit-history-window",
      grep: WEBKIT_HISTORY_WINDOW_TESTS,
      grepInvert: WEBKIT_GENERAL_EXCLUSIONS,
      use: { ...devices["iPhone 15"] },
    },
    {
      // Viewer coverage must not push the general WebKit worker past its
      // context-churn limit. Keep all selection assertions, in a fresh browser.
      name: "webkit-selection",
      grep: WEBKIT_SELECTION_TESTS,
      use: { ...devices["iPhone 15"] },
    },
    {
      // Keep every serial WebKit browser lifecycle below its macOS context-churn
      // cliff. A 64th+ context can stall before DOMContentLoaded even though the
      // same test passes alone, so independent rendering and control coverage
      // run in fresh browser processes without reducing the test matrix.
      name: "webkit-rendering",
      grep: WEBKIT_RENDERING_TESTS,
      use: {
        ...devices["iPhone 15"],
      },
    },
    {
      // Catalog cases add browser contexts, not live-chat coverage. Keep them
      // isolated so existing interaction tests retain a fresh WebKit process.
      name: "webkit-viewer",
      grep: WEBKIT_VIEWER_TESTS,
      use: { ...devices["iPhone 15"] },
    },
    {
      name: "webkit-live-interactions",
      grep: WEBKIT_LIVE_INTERACTION_TESTS,
      use: {
        ...devices["iPhone 15"],
      },
    },
    {
      name: "webkit-progress",
      grep: WEBKIT_GOAL_PLAN_TESTS,
      use: {
        ...devices["iPhone 15"],
      },
    },
    {
      name: "webkit-controls",
      grep: NEW_CHAT_CONTROL_TESTS,
      use: {
        ...devices["iPhone 15"],
      },
    },
    {
      name: "webkit-turn-regressions",
      grep: TURN_REGRESSION_TESTS,
      use: { ...devices["iPhone 15"] },
    },
  ],
});
