export function sidebarDragIntent(dx: number, dy: number): "pending" | "horizontal" | "vertical" {
  const x = Math.abs(dx), y = Math.abs(dy);
  if (Math.max(x, y) < 10) return "pending";
  if (x > y * 1.25) return "horizontal";
  if (y > x * 1.25) return "vertical";
  // A diagonal first sample is not enough to abandon the entire gesture.
  return "pending";
}

const PANEL_MIN_WIDTH_PX = 360;
const CHAT_MIN_WIDTH_PX = 420;
const PANEL_MAX_VIEWPORT_RATIO = 0.72;
const PANEL_GUTTERS_PX = 28;
export const SIDEBAR_DEFAULT_WIDTH = 352;
export const SIDEBAR_MIN_WIDTH = 280;
export const SIDEBAR_MAX_WIDTH = 540;

export function clampPanelWidth(width: number, viewportWidth: number): number {
  const maxWidth = Math.max(
    PANEL_MIN_WIDTH_PX,
    Math.min(viewportWidth - CHAT_MIN_WIDTH_PX, viewportWidth * PANEL_MAX_VIEWPORT_RATIO),
  );
  return Math.round(Math.min(Math.max(width, PANEL_MIN_WIDTH_PX), maxWidth));
}

export type PanelSide = "sidebar" | "right";
export type PanelWidths = Partial<Record<PanelSide, number>>;

// Fit the two docked panels without changing either saved preference. Below
// 1088px even their minimum widths leave less than 420px for the conversation.
export function desktopPanelWidths(preferred: PanelWidths, viewport: number, bothOpen: boolean) {
  const available = bothOpen && viewport >= 981
    ? viewport - CHAT_MIN_WIDTH_PX - PANEL_GUTTERS_PX : Infinity;
  const sidebar = Math.round(Math.max(SIDEBAR_MIN_WIDTH, Math.min(
    preferred.sidebar ?? SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MAX_WIDTH, available - PANEL_MIN_WIDTH_PX,
  )));
  const right = preferred.right == null
    ? Math.min(480, viewport * .44) : clampPanelWidth(preferred.right, viewport);
  return { sidebar, right: Math.max(PANEL_MIN_WIDTH_PX, Math.min(right, available - sidebar)) };
}
