import { expect, type FrameLocator, type Page } from "@playwright/test";

export type AppearanceSection = "配色与字体" | "会话与过程" | "阅读与输入";

export async function openAppearanceFromMenu(page: Page | FrameLocator, section: AppearanceSection = "配色与字体") {
  await page.getByRole("button", { name: "设置", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "设置", exact: true });
  await panel.getByRole("button", { name: "外观", exact: true }).click();
  const tab = panel.getByRole("button", { name: section, exact: true });
  if (section !== "配色与字体") await tab.click();
  await expect(tab).toHaveAttribute("aria-pressed", "true");
  return panel;
}
