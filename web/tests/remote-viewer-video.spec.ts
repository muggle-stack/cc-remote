import { test, expect } from "@playwright/test";

const ORIGIN = process.env.VIEWER_TEST_ORIGIN ?? "http://127.0.0.1:4174";

test("video preview buffers only repeated stalls and respects playback controls", async ({ page }) => {
  await page.route("**/api/test-video", route => route.fulfill({ json: {
    path: "sample.mp4", media_id: "a".repeat(32), media_type: "video/mp4", size: 8192,
  } }));
  await page.route("**/api/media/**", route => route.fulfill({ status: 204 }));
  await page.goto(`${ORIGIN}/tests/video-preview.html`);
  await page.getByRole("button", { name: "sample.mp4", exact: true }).click();
  const video = page.locator("video");
  await expect(video).toHaveAttribute("preload", "metadata");
  await page.clock.install();
  // Deterministic stall timing, independent of hardware decoding or the local link.
  await video.evaluate((v: HTMLVideoElement) => {
    let paused = false;
    Object.defineProperties(v, {
      currentTime: { value: 4 }, duration: { value: 30 }, error: { value: null },
      readyState: { value: 2 }, paused: { get: () => paused },
      buffered: { get: () => ({
        length: 2, start: (i: number) => i ? 20 : 0,
        end: (i: number) => i ? 25 : Number(v.dataset.end ?? 4),
      }) },
      pause: { value: () => { paused = true; v.dispatchEvent(new Event("pause")); } },
      play: { value: async () => {
        paused = false;
        v.dataset.starts = String(Number(v.dataset.starts ?? 0) + 1);
        v.dispatchEvent(new Event("play"));
      } },
    });
  });
  const stall = async () => {
    await video.dispatchEvent("playing");
    await video.dispatchEvent("waiting");
    await page.clock.fastForward(200);
  };
  const cancel = page.getByRole("button", { name: "保持暂停" });
  await video.dispatchEvent("play");
  await video.evaluate(v => {
    // Startup and a waiting/playing pair within one frame do not count.
    for (const name of ["waiting", "playing", "waiting", "playing"]) v.dispatchEvent(new Event(name));
  });
  await page.clock.fastForward(200);
  await stall();
  await expect(video).toHaveJSProperty("paused", false);
  await video.dispatchEvent("seeking");
  await stall();
  await expect(video).toHaveJSProperty("paused", false);
  await stall();
  await expect(cancel).toBeVisible({ timeout: 1500 });
  await video.dispatchEvent("progress"); // A later, disjoint range cannot resume playback.
  await expect(video).toHaveJSProperty("paused", true);
  await video.evaluate(v => { v.dataset.end = "7.2"; });
  await video.dispatchEvent("progress");
  await expect(video).toHaveAttribute("data-starts", "1");
  await video.evaluate(v => { v.dataset.end = "4"; });
  await stall();
  await stall();
  await cancel.click();
  await video.evaluate(v => { v.dataset.end = "8"; });
  await video.dispatchEvent("progress");
  await expect(video).toHaveJSProperty("paused", true);
  await expect(video).toHaveAttribute("data-starts", "1");

  // A different seek position must not inherit a pending automatic resume.
  await video.evaluate(async (v: HTMLVideoElement) => {
    v.dataset.end = "4";
    await v.play();
  });
  await stall();
  await stall();
  await expect(cancel).toBeVisible();
  await video.dispatchEvent("seeking");
  await expect(cancel).toHaveCount(0);
  await video.evaluate(v => { v.dataset.end = "8"; });
  await video.dispatchEvent("progress");
  await expect(video).toHaveJSProperty("paused", true);
  await expect(video).toHaveAttribute("data-starts", "2");

  // Widely spaced stalls never trigger a hold. Even if progress events stop
  // entirely, defer to the native player after at most four seconds.
  await video.evaluate(async (v: HTMLVideoElement) => {
    v.dataset.end = "4";
    await v.play();
  });
  await stall();
  await page.clock.fastForward(11_000);
  await stall();
  await expect(video).toHaveJSProperty("paused", false);
  await stall();
  await expect(cancel).toBeVisible();
  await page.clock.fastForward(4_100);
  await expect(video).toHaveAttribute("data-starts", "4");
  await expect(cancel).toHaveCount(0);
});

test("video artifact plays, seeks, expands and releases its source on close", async ({ page }, testInfo) => {
  await page.request.post(`${ORIGIN}/api/login`, { data: { password: "local-viewer-fixture-password" } });
  const ranges: number[] = [];
  page.on("response", response => {
    if (response.url().includes("/api/media/")) ranges.push(response.status());
  });
  await page.goto(`${ORIGIN}/tests/video-preview.html`);
  await page.getByRole("button", { name: "sample.mp4", exact: true }).click();
  const video = page.locator("video");
  await expect(video).toBeVisible();
  await expect.poll(() => video.evaluate((el: HTMLVideoElement) => el.readyState), { timeout: 20_000 }).toBeGreaterThanOrEqual(1);
  await expect.poll(() => video.evaluate((el: HTMLVideoElement) => el.duration)).toBeGreaterThan(10);
  await video.evaluate(async (el: HTMLVideoElement) => { el.muted = true; await el.play(); });
  await expect.poll(() => video.evaluate((el: HTMLVideoElement) => el.currentTime)).toBeGreaterThan(0.2);
  await video.evaluate((el: HTMLVideoElement) => { el.pause(); el.currentTime = el.duration * 0.8; });
  await expect.poll(() => video.evaluate((el: HTMLVideoElement) => ({
    seeking: el.seeking, ready: el.readyState, error: el.error?.message ?? null,
    buffered: Array.from({ length: el.buffered.length }, (_, i) => [el.buffered.start(i), el.buffered.end(i)]),
  })), { timeout: 15_000 }).toMatchObject({ seeking: false, error: null });
  await expect.poll(() => video.evaluate((el: HTMLVideoElement) => el.currentTime / el.duration)).toBeCloseTo(0.8, 1);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(ranges).toContain(206);
  await page.getByRole("button", { name: "居中展开文件预览", exact: true }).click();
  await expect(video).toBeVisible();
  await expect(page.getByRole("dialog", { name: "文件预览", exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("video-preview.png") });
  await video.evaluate((el: HTMLVideoElement) => {
    (window as unknown as { closedVideo: HTMLVideoElement }).closedVideo = el;
  });
  await page.getByRole("button", { name: "收起", exact: true }).click();
  await expect(video).toHaveCount(0);
  expect(await page.evaluate(() => {
    const el = (window as unknown as { closedVideo: HTMLVideoElement }).closedVideo;
    return { paused: el.paused, src: el.getAttribute("src") };
  })).toEqual({ paused: true, src: null });
});
