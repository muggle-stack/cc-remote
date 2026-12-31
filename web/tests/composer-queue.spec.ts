import { createHash } from "node:crypto";
import { expect, test } from "@playwright/test";

const url = "/tests/composer-queue.html";

function recording() {
  const waveform = Buffer.alloc(44 + 24_000 * 2 * 2);
  waveform.write("RIFF", 0); waveform.writeUInt32LE(waveform.length - 8, 4);
  waveform.write("WAVEfmt ", 8); waveform.writeUInt32LE(16, 16);
  waveform.writeUInt16LE(1, 20); waveform.writeUInt16LE(1, 22);
  waveform.writeUInt32LE(24_000, 24); waveform.writeUInt32LE(48_000, 28);
  waveform.writeUInt16LE(2, 32); waveform.writeUInt16LE(16, 34);
  waveform.write("data", 36); waveform.writeUInt32LE(waveform.length - 44, 40);
  for (let frame = 0; frame < 48_000; frame++) waveform.writeInt16LE(
    Math.round(5500 * Math.sin(2 * Math.PI * 880 * frame / 24_000)), 44 + 2 * frame);
  return waveform;
}

test("Codex rejected media steer restores inline files without replacing drafts or resending", async ({ page }) => {
  await page.goto(`${url}?engine=codex&media&failed-media`);
  const input = page.locator("textarea");
  const chip = page.locator(".qsummary");
  await input.fill("new draft");
  await chip.click();
  await expect(input).toHaveValue("new draft");
  await expect(chip).toBeVisible();
  await input.fill("");
  await chip.click();
  await expect(chip).toHaveCount(0);
  await expect(input).toHaveValue("review these");
  await expect(page.locator(".attach")).toContainText("notes.txt");
  await expect(page.locator(".attach")).not.toContainText("old.mp4");
  await expect(page.getByTestId("events")).toHaveText("[]");
  await input.press("Enter");
  await expect(page.getByTestId("events")).toContainText("notes.txt");
  await expect(page.getByTestId("events")).not.toContainText("upload_id");
});

test("Codex chat media tells users to update a legacy Wrapper for large files", async ({ page }) => {
  await page.route("**/api/chat-uploads/test-device**", route => route.fulfill({
    status: 501, json: { error: "media_uploads_unavailable" },
  }));
  await page.goto(`${url}?engine=codex&media=1`);
  const picker = page.locator('input[aria-label="添加文件"]');
  await picker.setInputFiles({ name: "large.mp4", mimeType: "video/mp4", buffer: Buffer.alloc(6 * 1024 * 1024 + 1) });
  await expect(page.getByText(/请先更新会话设备的 Wrapper/)).toBeVisible();
  await picker.setInputFiles({ name: "small.wav", mimeType: "audio/wav", buffer: recording() });
  await expect(page.locator(".attach-fn")).toHaveText("small.wav");
  await page.locator("textarea").fill("发送普通附件");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(page.getByTestId("events")).toContainText("data");
  await expect(page.getByTestId("events")).not.toContainText("upload_id");
});

test("Codex chat media chunks a dropped MOV above the inline limit and sends only the reference", async ({ page }) => {
  const chunk = 1024 * 1024, size = 6 * chunk + 1;
  const parts: [number, number][] = [];
  let id = "";
  await page.route("**/api/chat-uploads/test-device**", async route => {
    const request = route.request();
    if (request.method() === "POST") {
      const spec = request.postDataJSON();
      expect(spec).toMatchObject({ filename: "录屏.MOV", size, sid: "queue-fixture" });
      id = spec.upload_id;
      await route.fulfill({ json: { upload_id: id, offset: 0 } });
      return;
    }
    const endpoint = new URL(request.url());
    expect(request.method()).toBe("PUT");
    expect(endpoint.pathname).toBe("/api/chat-uploads/test-device/" + id);
    const start = Number(endpoint.searchParams.get("offset"));
    const length = request.postDataBuffer()!.length;
    parts.push([start, length]);
    const offset = start + length;
    await route.fulfill({ json: { upload_id: id, offset, media_type: offset === size ? "video/quicktime" : null } });
  });
  await page.goto(`${url}?engine=codex&media=1`);
  const composer = page.locator(".composer").first();
  const dataTransfer = await page.evaluateHandle(size => {
    const data = new DataTransfer();
    data.items.add(new File([new Uint8Array(size)], "录屏.MOV", { type: "video/quicktime" }));
    return data;
  }, size);
  await composer.dispatchEvent("dragover", { dataTransfer });
  await composer.dispatchEvent("drop", { dataTransfer });
  await dataTransfer.dispose();
  await expect(composer.locator(".attach-file:not(.chat-media-upload) .attach-fn")).toHaveText("录屏.MOV");
  expect(parts).toEqual(Array.from({ length: 7 }, (_, i) => [i * chunk, i === 6 ? 1 : chunk]));
  await page.locator("textarea").fill("查看录屏");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  const events = page.getByTestId("events");
  await expect(events).toContainText(id);
  const sent = JSON.parse((await events.textContent())!);
  expect(JSON.parse(sent.at(-1).prompt)).toEqual([{ filename: "录屏.MOV", upload_id: id, size, media_type: "video/quicktime" }]);
  await expect(page.locator(".ubub-files video")).toHaveAttribute("aria-label", "录屏.MOV");
});

test("Codex chat media keeps simultaneous uploads scoped to their drafts", async ({ page }) => {
  const sessions = new Map<string, string>();
  const cancelled: string[] = [];
  let releaseFirst: () => void = () => {};
  const inFlight = new Promise<void>(resolve => { releaseFirst = resolve; });
  await page.route("**/api/chat-uploads/test-device**", async route => {
    const request = route.request();
    if (request.method() === "POST") {
      const spec = request.postDataJSON();
      sessions.set(spec.upload_id, spec.sid);
      await route.fulfill({ json: { upload_id: spec.upload_id, offset: 0 } });
      return;
    }
    const id = new URL(request.url()).pathname.split("/").at(-1)!;
    if (request.method() === "DELETE") {
      cancelled.push(id);
      await route.fulfill({ json: {} });
      return;
    }
    if (sessions.get(id) === "queue-fixture") await inFlight;
    await route.fulfill({
      json: { upload_id: id, offset: 64, media_type: "video/mp4" },
    });
  });
  await page.goto(`${url}?engine=codex&media=1&switch-draft=1`);
  const picker = page.locator('input[aria-label="添加文件"]');
  const cancel = page.getByRole("button", { name: "取消上传" });
  try {
    await picker.setInputFiles({ name: "first.mp4", mimeType: "video/mp4", buffer: Buffer.alloc(64) });
    await expect.poll(() => [...sessions.values()]).toEqual(["queue-fixture"]);
    await expect(cancel).toBeVisible();
    await page.getByTestId("switch-draft").click();
    await expect(cancel).toHaveCount(0);
    await expect(page.getByText("first.mp4")).toHaveCount(0);

    await picker.setInputFiles({ name: "second.mp4", mimeType: "video/mp4", buffer: Buffer.alloc(64) });
    await expect.poll(() => [...sessions.values()]).toEqual(["queue-fixture", "second-session"]);
    await expect(page.locator(".attach-fn")).toHaveText("second.mp4");
    await page.locator("textarea").fill("发送 B 的文件");
    await page.getByRole("button", { name: "发送", exact: true }).click();
    await expect(page.getByTestId("events")).toContainText("second.mp4");
    await expect(page.getByTestId("events")).not.toContainText("first.mp4");

    await page.getByTestId("switch-draft").click();
    await expect(cancel).toBeVisible();
    await expect(page.locator(".attach-fn")).toHaveText("first.mp4");
    releaseFirst();
    await expect(cancel).toHaveCount(0);
    await expect(page.locator(".attach-fn")).toHaveText("first.mp4");
    expect(cancelled).toEqual([]);
  } finally { releaseFirst(); }
});

for (const changeFile of [false, true]) {
  test(`Codex chat media ${changeFile ? "starts a different file from zero" : "resumes the same file after a reload"}`, async ({ page }) => {
    const chunk = 1024 * 1024;
    const offset = chunk + 7;
    const original = Buffer.alloc(chunk + 29, 0x76);
    const selected = Buffer.from(original);
    if (changeFile) selected[0] ^= 1;
    const digest = createHash("sha256")
      .update(createHash("sha256").update(original.subarray(0, chunk)).digest())
      .update(createHash("sha256").update(original.subarray(chunk, offset)).digest()).digest("hex");
    const ids: string[] = [];
    const continued: { id: string; offset: number }[] = [];
    let failed = 0, statusReads = 0, deletes = 0;
    let online = false;
    await page.addInitScript(() => {
      const delay = window.setTimeout.bind(window);
      window.setTimeout = (callback, ms, ...args) => delay(callback,
        ms && ms >= 500 && ms <= 5000 && ms % 500 === 0 ? 1 : ms, ...args);
    });
    await page.route("**/api/chat-uploads/test-device**", async route => {
      const request = route.request();
      const target = new URL(request.url());
      const id = target.pathname.split("/").at(-1)!;
      if (request.method() === "POST") {
        const spec = request.postDataJSON();
        ids.push(spec.upload_id);
        await route.fulfill({ json: { upload_id: spec.upload_id, offset: 0 } });
      } else if (request.method() === "GET") {
        statusReads++;
        expect(id).toBe(ids[0]);
        await route.fulfill({ json: { upload_id: id, offset, prefix_digest: digest } });
      } else if (request.method() === "DELETE") {
        deletes++;
        await route.fulfill({ json: {} });
      } else {
        const start = Number(target.searchParams.get("offset"));
        if (!online && start > 0) {
          failed++;
          await route.fulfill({ status: 503, json: { error: "device_offline" } });
          return;
        }
        const body = request.postDataBuffer()!;
        const end = start + body.length;
        expect(body.equals((online ? selected : original).subarray(start, end))).toBe(true);
        if (online) continued.push({ id, offset: start });
        await route.fulfill({ json: {
          upload_id: id, offset: end, media_type: end === selected.length ? "video/mp4" : null,
        } });
      }
    });
    await page.goto(`${url}?engine=codex&media=1`);
    const picker = page.locator('input[aria-label="添加文件"]');
    await picker.setInputFiles({ name: "resume.mp4", mimeType: "video/mp4", buffer: original });
    await expect(page.getByText(/重新选择同一文件可继续上传/)).toBeVisible();
    expect(failed).toBe(13);
    expect(deletes).toBe(0);
    online = true;
    await page.reload();
    await picker.setInputFiles({ name: "resume.mp4", mimeType: "video/mp4", buffer: selected });
    await expect(page.locator(".attach-fn")).toHaveText("resume.mp4");
    await expect(page.getByRole("button", { name: "取消上传" })).toHaveCount(0);
    expect(statusReads).toBe(1);
    expect(deletes).toBe(0);
    if (changeFile) {
      expect(ids).toHaveLength(2);
      expect(continued).toEqual([{ id: ids[1], offset: 0 }, { id: ids[1], offset: chunk }]);
    } else {
      expect(ids).toHaveLength(1);
      expect(continued).toEqual([{ id: ids[0], offset }]);
    }
  });
}

test("Codex chat media keeps the audio player usable after failed play and source changes", async ({ page }) => {
  await page.addInitScript(() => {
    const play = HTMLMediaElement.prototype.play;
    let attempts = 0;
    HTMLMediaElement.prototype.play = function () {
      if (++attempts === 1) return Promise.reject(new DOMException("play was interrupted", "AbortError"));
      if (attempts === 2) return Promise.reject(new DOMException("network lost", "NetworkError"));
      return play.call(this);
    };
  });
  const wav = recording();
  await page.route("**/api/media/test-device/**", async route => {
    const range = route.request().headers().range?.match(/^bytes=(\d+)-(\d*)$/);
    const first = range ? Number(range[1]) : 0;
    const end = range?.[2] ? Math.min(Number(range[2]), wav.length - 1) : wav.length - 1;
    const body = wav.subarray(first, end + 1);
    await route.fulfill({ status: range ? 206 : 200, contentType: "audio/wav", body, headers: {
      "accept-ranges": "bytes", "content-length": String(body.length),
      ...(range ? { "content-range": `bytes ${first}-${end}/${wav.length}` } : {}),
    } });
  });
  await page.goto(`${url}?engine=codex&player=1`);
  const play = page.getByRole("button", { name: "播放 sample.wav", exact: true });
  await play.click();
  await expect(play).toBeEnabled();
  await play.click();
  const retry = page.getByRole("button", { name: "重试播放 sample.wav" });
  await expect(retry).toBeEnabled();
  await retry.click();
  await expect(page.getByRole("button", { name: "暂停 sample.wav" })).toBeVisible();
  await page.locator("audio").evaluate(node => { node.currentTime = 1; });
  await expect.poll(() => page.locator("audio").evaluate(node => node.currentTime)).toBeGreaterThan(0.9);
  await page.getByTestId("swap-audio").click();
  await expect(page.locator("audio")).toHaveAttribute("src", "/api/media/test-device/second");
  await expect(play).toBeEnabled();
  await expect.poll(() => page.locator("audio").evaluate(node => node.currentTime)).toBe(0);
  await expect(page.getByRole("link", { name: "下载音频" })).toHaveCount(0);
});

for (const fresh of [false, true]) {
  test(`Codex chat media keeps audio playable from the ${fresh ? "new" : "existing"} draft into the message`, async ({ page }) => {
    const waveform = recording();
    let mediaId = "";
    let attempts = 0;
    await page.route("**/api/chat-uploads/test-device**", async (route) => {
      const request = route.request();
      if (request.method() === "POST") {
        const source = request.postDataJSON();
        expect(source.sid).toBe(fresh ? null : "queue-fixture");
        mediaId = source.upload_id;
        await route.fulfill({ json: { upload_id: mediaId, offset: 0 } });
        return;
      }
      expect(request.method()).toBe("PUT");
      expect(request.url()).toContain("offset=0");
      expect(request.postDataBuffer()).toEqual(waveform);
      if (++attempts === 1) {
        await route.fulfill({ status: 503, json: { error: "device_offline" } });
        return;
      }
      await route.fulfill({ json: { upload_id: mediaId, offset: waveform.length, media_type: "audio/wav" } });
    });
    await page.route("**/api/media/test-device/**", async (route) => {
      const range = route.request().headers().range?.match(/^bytes=(\d+)-(\d*)$/);
      const first = range ? Number(range[1]) : 0;
      const end = range?.[2] ? Math.min(Number(range[2]), waveform.length - 1) : waveform.length - 1;
      const body = waveform.subarray(first, end + 1);
      await route.fulfill({ status: range ? 206 : 200, contentType: "audio/wav", body, headers: {
        "accept-ranges": "bytes", "content-length": String(body.length),
        ...(range ? { "content-range": `bytes ${first}-${end}/${waveform.length}` } : {}),
      } });
    });
    await page.goto(`${url}?engine=codex&media=1${fresh ? "&new=1" : ""}`);
    await page.locator('input[aria-label="添加文件"]').setInputFiles({ name: "联调录音.wav", mimeType: "audio/wav", buffer: waveform });
    const draft = page.locator(".chat-audio.compact");
    await expect(draft).toBeVisible();
    await expect(draft.locator(".chat-audio-meta")).toContainText("0:02");
    await draft.getByRole("button", { name: "播放 联调录音.wav" }).click();
    await expect(draft.getByRole("button", { name: "暂停 联调录音.wav" })).toBeVisible();
    expect(attempts).toBe(2);
    await page.locator("textarea").fill("帮我听一下这段录音");
    await page.getByRole("button", { name: fresh ? "开始" : "发送", exact: true }).click();
    await expect(page.getByTestId("events")).toContainText("upload_id");
    await expect(page.getByTestId("events")).not.toContainText('"data"');
    const sent = page.locator(".ubub-files .chat-audio");
    await sent.getByRole("button", { name: "播放 联调录音.wav" }).click();
    await expect(sent.locator(".chat-audio-wave i")).toHaveCount(48);
    await sent.getByRole("slider").press("End");
    await expect(sent.locator(".chat-audio-meta")).toContainText("0:02 / 0:02");
  });
}

for (const draft of ["new", "existing", "idle-append", "running-append", "running-empty"]) {
  test(`voice streams to the ${draft} chat draft before the desktop click or mobile release`, async ({ page }, testInfo) => {
    const mobile = testInfo.project.use.hasTouch === true;
    const fresh = draft === "new";
    const running = draft.startsWith("running");
    const prefix = draft.endsWith("-append") ? "保留已有草稿，" : "";
    const holdAction = running || !!prefix;
    let chunks = 0;
    await page.routeWebSocket("**/v1/realtime?intent=transcription", (ws) => {
      ws.onMessage((data) => {
        const event = JSON.parse(String(data));
        if (event.type === "session.update") ws.send(JSON.stringify({ type: "session.updated" }));
        if (event.type === "input_audio_buffer.append" && ++chunks === 1) {
          const audio = Buffer.from(event.audio, "base64");
          expect(audio.byteLength).toBe(4800);
          expect(audio.some(sample => sample !== 0)).toBe(true);
          ws.send(JSON.stringify({
            type: "conversation.item.input_audio_transcription.delta", transcript: "实时中间结果",
          }));
        }
        if (event.type === "input_audio_buffer.commit") ws.send(JSON.stringify({
          type: "conversation.item.input_audio_transcription.completed", transcript: "最终转写草稿",
        }));
      });
    });
    await page.goto(`${url}?voice=1${fresh ? "&new=1" : running ? "&engine=codex" : ""}`);
    if (running) await page.getByTestId("state").click();
    const input = page.locator("textarea");
    if (prefix) await input.fill(prefix);
    await page.evaluate(({ nativeHaptics, waitForMic }) => {
      const stats: { opened: number; track?: MediaStreamTrack; haptics: (number | string)[] } =
        { opened: 0, haptics: [] };
      Object.assign(window, { voiceTest: stats });
      Object.defineProperty(navigator, "vibrate", { value: (duration: number) => {
        stats.haptics.push(duration);
        return true;
      } });
      if (nativeHaptics) {
        window.ccRemoteHarmonyRecordingHaptic = () => { stats.haptics.push("harmony"); };
      }
      let syntheticMic: MediaStream | null = null;
      const NativeContext = AudioContext;
      // Model a browser that will not unlock audio from the hold timer.
      if (waitForMic) window.AudioContext = class extends NativeContext {
        constructor() {
          if (stats.track?.readyState !== "live") throw new Error("audio before active capture");
          super();
        }
      };
      document.addEventListener("pointerdown", () => {
        const context = new NativeContext();
        const microphone = context.createMediaStreamDestination();
        const tone = context.createOscillator();
        tone.connect(microphone);
        tone.start();
        void context.resume();
        syntheticMic = microphone.stream;
      }, { once: true, capture: true });
      Object.defineProperty(Object.getPrototypeOf(navigator.mediaDevices), "getUserMedia", { value: async () => {
        stats.opened++;
        if (!syntheticMic) throw new Error("missing synthetic microphone");
        stats.track = syntheticMic.getAudioTracks()[0];
        return syntheticMic;
      } });
    }, { nativeHaptics: mobile && fresh, waitForMic: holdAction });
    const mic = page.locator(".voice-input");
    const action = page.locator(".sendbtn");
    const stats = () => page.evaluate(() => {
      const stats = (window as Window & {
        voiceTest: { opened: number; track?: MediaStreamTrack; haptics: (number | string)[] };
      }).voiceTest;
      return {
        opened: stats.opened, stopped: Number(stats.track?.readyState === "ended"), haptics: stats.haptics,
      };
    });
    if (holdAction) {
      await expect(action).toHaveCount(1);
      await expect(action).toHaveAccessibleName(prefix ? "发送" : "停止");
      if (prefix) await expect(action.locator('path[d^="M3 11v2"]')).toHaveCount(1);
      else await expect(action).toHaveClass(/interrupt/);
      const box = (await action.boundingBox())!;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
    } else if (mobile) {
      await expect(mic).toHaveAccessibleName("按住说话");
      await mic.click();
      expect(await stats()).toEqual({ opened: 0, stopped: 0, haptics: [] });
      await expect(page.locator(".voice-input-status")).toHaveCount(0);
      const box = (await mic.boundingBox())!;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
    } else {
      await expect(mic).toHaveAccessibleName("开始语音转写");
      await mic.click();
    }
    await expect.poll(async () => (await stats()).opened).toBe(1);
    await expect(input).toHaveValue(prefix + "实时中间结果");
    await expect(mic).toHaveClass(/voice-input-held/);
    await expect(page.locator(".voice-input-status")).toHaveText("正在录音");
    await expect(page.locator(".voice-input-status")).toBeVisible();
    await expect(page.getByTestId("events")).toHaveText("[]");
    if (mobile || holdAction) {
      await page.mouse.up();
    } else {
      await expect(mic).toHaveAccessibleName("停止语音转写");
      await mic.click();
    }
    await expect(input).toHaveValue(prefix + "最终转写草稿");
    await expect(page.locator(".voice-input-status")).toHaveCount(0);
    await expect(mic).toHaveCount(0);
    await expect(page.getByRole("button", { name: fresh ? "开始" : "发送", exact: true })).toBeEnabled();
    await expect(page.getByTestId("events")).toHaveText("[]");
    expect(await stats()).toEqual({
      opened: 1, stopped: 1, haptics: mobile || holdAction ? [fresh ? "harmony" : 25] : [],
    });
    if (holdAction) {
      await expect(action).toHaveAccessibleName("发送");
      if (mobile) await action.tap();
      else await action.click();
      const events = [{ kind: running ? "steer" : "send", prompt: prefix + "最终转写草稿" }];
      await expect(page.getByTestId("events")).toHaveText(JSON.stringify(events));
      if (running) {
        await expect(action).toHaveClass(/interrupt/);
        if (mobile) await action.tap();
        else await action.click();
        await expect(page.getByTestId("events")).toHaveText(JSON.stringify([...events, { kind: "stop", prompt: "" }]));
      }
      expect((await stats()).opened).toBe(1);
    }
  });
}

for (const lostPress of [false, true]) {
  const scenario = lostPress ? "losing hold capture" : "desktop stop";
  test(`voice ${scenario} cancels a pending microphone request`, async ({ page }, testInfo) => {
    test.skip(!lostPress && testInfo.project.use.hasTouch === true, "Desktop click behavior");
    let connections = 0;
    await page.routeWebSocket("**/v1/realtime?intent=transcription", () => { connections++; });
    await page.goto(`${url}?voice=1`);
    await page.evaluate(() => {
      const pending = { grant: () => {}, track: null as MediaStreamTrack | null };
      Object.assign(window, { pendingVoiceTest: pending });
      Object.defineProperty(Object.getPrototypeOf(navigator.mediaDevices), "getUserMedia", {
        value: () => new Promise<MediaStream>((resolve) => {
          const context = new AudioContext();
          const stream = context.createMediaStreamDestination().stream;
          pending.track = stream.getAudioTracks()[0];
          pending.grant = () => {
            resolve(stream);
            void context.close();
          };
        }),
      });
    });
    if (lostPress) {
      const input = page.locator("textarea");
      await input.fill("先别发");
      const action = page.locator(".sendbtn");
      await action.evaluate(el => el.addEventListener("pointerdown", event => {
        el.setAttribute("data-pointer", String((event as PointerEvent).pointerId));
      }, { once: true }));
      await action.hover();
      await page.mouse.down();
      await expect(page.locator(".voice-input-status")).toHaveText("正在打开麦克风");
      await action.evaluate(el => el.releasePointerCapture(Number(el.getAttribute("data-pointer"))));
      await page.mouse.move(1, 1);
      await page.mouse.up();
      await expect(page.getByText(/录音已取消/)).toBeVisible();
      await expect(input).toHaveValue("先别发");
      await expect(page.getByTestId("events")).toHaveText("[]");
    } else {
      const mic = page.locator(".voice-input");
      await mic.press("Enter");
      await expect(mic).toHaveAccessibleName("停止语音转写");
      await expect(page.locator(".voice-input-status")).toHaveText("正在打开麦克风");
      await mic.press("Enter");
      await expect(mic).toHaveAccessibleName("开始语音转写");
    }
    const state = await page.evaluate(async () => {
      const pending = (window as Window & {
        pendingVoiceTest: { grant: () => void; track: MediaStreamTrack };
      }).pendingVoiceTest;
      pending.grant();
      await Promise.resolve();
      return pending.track.readyState;
    });
    expect(state).toBe("ended");
    expect(connections).toBe(0);
  });
}

test("voice narration only requests the selected completed reply", async ({ page }) => {
  const requests: string[] = [];
  await page.route("**/v1/audio/speech", async (route) => {
    requests.push(route.request().postDataJSON().input);
    await route.fulfill({ status: 200, contentType: "audio/pcm", body: Buffer.alloc(24000) });
  });
  await page.goto(`${url}?reply=1`);
  const read = page.getByRole("button", { name: "朗读回复" });
  await expect(read).toBeVisible();
  expect(requests).toEqual([]);
  await read.click();
  const stop = page.getByRole("button", { name: "停止朗读" });
  await expect(stop).toBeVisible();
  await expect.poll(() => requests).toEqual(["你好，测试朗读。"]);
  await stop.click();
  await expect(read).toBeVisible();
  await read.click();
  await expect.poll(() => requests.length).toBe(2);
  await expect(read).toBeVisible();
});
test("new-chat controls retain private draft and attachments across login remount", async ({ page }) => {
  await page.goto(`${url}?engine=claude&new=1&attachment=1`);
  const input = page.locator("textarea");
  await input.fill("更新期间保留的草稿");
  await page.getByTestId("auth-remount").click();
  await expect(input).toHaveCount(0);
  await page.getByTestId("auth-remount").click();
  await expect(input).toHaveValue("更新期间保留的草稿");
  await expect(page.locator(".attach-file")).toContainText("notes.txt");
  await input.fill("/clear");
  await input.press("Enter");
  await page.getByTestId("auth-remount").click();
  await page.getByTestId("auth-remount").click();
  await expect(input).toHaveValue("");
  await expect(page.locator(".attach-file")).toHaveCount(0);
  await expect(page.getByTestId("events")).toHaveText("[]");
});
for (const engine of ["claude", "codex"]) {
  test(`${engine} side chat edits a previous message in its composer`, async ({ page }) => {
    await page.goto(`${url}?side=1&edit-turn=1&engine=${engine}`);
    const input = page.locator("[data-btw-composer]");
    const events = page.getByTestId("events");
    await input.fill("当前草稿");
    await page.getByRole("button", { name: "编辑", exact: true }).click();
    await expect(input).toHaveValue("之前发过的侧聊消息");
    await expect(input).toBeFocused();
    await expect(events).toHaveText("[]");

    await input.fill("修改后的侧聊消息");
    await input.press("Enter");
    await expect(events).toHaveText(JSON.stringify([{ kind: "send", prompt: "修改后的侧聊消息" }]));
    await expect(page.getByText("之前发过的侧聊消息", { exact: true })).toBeVisible();
  });
}

test("read-only side chat hides the message edit action", async ({ page }) => {
  await page.goto(`${url}?side=1&edit-turn=1&read-only=1`);
  await expect(page.getByText("之前发过的侧聊消息", { exact: true })).toBeVisible();
  await expect(page.locator("[data-btw-composer]")).toBeDisabled();
  await expect(page.getByRole("button", { name: "编辑", exact: true })).toHaveCount(0);
});

for (const side of [false, true]) {
  for (const engine of ["claude", "codex", "dsh"]) {
    test(`${engine} ${side ? "side" : "main"} composer queues only this Tab submission`, async ({ page }) => {
      await page.goto(`${url}?engine=${engine}${side ? "&side=1" : ""}`);
      const input = page.locator("textarea");
      const events = page.getByTestId("events");
      await expect(page.locator(".seg, .btw-runbar, .runbar")).toHaveCount(0);
      await input.fill("next task");
      await input.press("Tab");
      await expect(input).toHaveValue("");
      await expect(input).toBeFocused();
      await expect(events).toHaveText(JSON.stringify([{ kind: "queue", prompt: "next task" }]));
      await expect(page.locator(".qchip")).toContainText("next task");
      await input.fill("clarification");
      await input.press("Enter");
      await expect(events).toHaveText(JSON.stringify([
        { kind: "queue", prompt: "next task" }, { kind: "steer", prompt: "clarification" },
      ]));
      await input.fill("button clarification");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await expect(events).toContainText('"kind":"steer","prompt":"button clarification"');
      await input.press("Enter");
      await expect(events).not.toContainText('"kind":"stop"');
      await page.getByRole("button", { name: "停止", exact: true }).click();
      await expect(events).toContainText('"kind":"stop"');
    });
  }

  for (const voice of [true, false]) test(`${voice ? "voice" : "plain"} ${side ? "side" : "main"} tap commits IME before releasing Send`, async ({ page }) => {
    await page.goto(`${url}?engine=claude${voice ? "&voice=1" : ""}${side ? "&side=1" : ""}`);
    if (!voice) await page.getByTestId("state").click(); // The non-voice fixture starts running.
    const input = page.locator("textarea");
    await input.fill("草稿拼音");
    await input.focus();
    await input.dispatchEvent("compositionstart");
    await input.evaluate(el => el.addEventListener("blur", () => {
      (el as HTMLTextAreaElement).value = "草稿已上屏";
      el.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }));
    }, { once: true }));
    const button = page.getByRole("button", { name: "发送", exact: true });
    if (voice) await expect(button).toHaveAttribute("aria-description", /长按追加语音/);
    else await expect(button).not.toHaveAttribute("aria-description", /长按追加语音/);
    // Do not rely on a browser default focus change to commit the IME.
    await button.evaluate(el => el.addEventListener("pointerdown", e => e.preventDefault(), { once: true }));
    await button.hover();
    await page.mouse.down();
    expect(await input.inputValue()).toBe("草稿已上屏");
    await page.mouse.up();
    await expect(page.getByTestId("events")).toHaveText(JSON.stringify([{ kind: "send", prompt: "草稿已上屏" }]));
  });

  test(`${side ? "side" : "main"} composer preserves focus keys, IME and unsent drafts`, async ({ page }) => {
    await page.goto(`${url}?engine=claude${side ? "&side=1" : ""}`);
    const input = page.locator("textarea");
    const events = page.getByTestId("events");
    await input.fill("草稿");
    for (const key of ["Shift+Tab", "Control+Tab", "Alt+Tab", "Meta+Tab"]) {
      await input.press(key);
      await expect(events).toHaveText("[]");
    }
    await input.focus();
    await input.dispatchEvent("compositionstart");
    await input.press("Tab");
    await expect(events).toHaveText("[]");
    await input.dispatchEvent("compositionend");
    await input.dispatchEvent("keydown", { key: "Tab", keyCode: 229 });
    await input.dispatchEvent("keydown", { key: "Tab", isComposing: true });
    await input.dispatchEvent("keydown", { key: "Tab", repeat: true });
    await expect(events).toHaveText("[]");
    await expect(input).toHaveValue("草稿");
    await page.getByTestId("state").evaluate(button => (button as HTMLButtonElement).click());
    await input.press("Tab");
    await expect(events).toHaveText("[]");
    await expect(input).not.toBeFocused();
    await input.press("Enter");
    await expect(events).toContainText('"kind":"send"');
  });

  test(`${side ? "side" : "main"} composer keeps a rejected queue draft and queues attachments`, async ({ page }) => {
    const surface = side ? "&side=1" : "";
    await page.goto(`${url}?reject=1${surface}`);
    const input = page.locator("textarea");
    await input.fill("retain me");
    await input.press("Tab");
    await expect(input).toHaveValue("retain me");
    await expect(page.getByTestId("events")).toHaveText("[]");
    await page.goto(`${url}?full=1${surface}`);
    await input.fill("queue is full");
    await input.press("Tab");
    await expect(input).toHaveValue("queue is full");
    await expect(page.getByText(/排队已满/)).toBeVisible();
    await expect(page.getByTestId("events")).toHaveText("[]");
    await page.goto(`${url}?attachment=1${surface}`);
    await input.press("Tab");
    await expect(page.getByTestId("events")).toContainText('"kind":"queue"');
    await expect(page.locator(".qchip")).toHaveCount(1);
  });
}

test("main composer gives command and skill completion priority over Tab queueing", async ({ page }) => {
  await page.goto(`${url}?engine=codex`);
  const input = page.locator("textarea");
  await input.fill("/mod");
  await input.press("Tab");
  await expect(input).toHaveValue("/model ");
  await expect(page.getByTestId("events")).toHaveText("[]");
  await input.press("Tab");
  await expect(page.getByTestId("events")).toHaveText("[]");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await input.fill("$rev");
  await input.press("Tab");
  await expect(input).toHaveValue("$review ");
  await input.press("Tab");
  await expect(page.getByTestId("events")).toHaveText(JSON.stringify([{ kind: "queue", prompt: "$review" }]));
});

for (const engine of ["claude", "codex"] as const) {
  test(`${engine} Work permission selection uses native state and keeps the draft`, async ({ page }) => {
    await page.goto(`${url}?engine=${engine}&work=1`);
    await page.locator("textarea").fill("keep this draft");
    await page.getByText("工作设置", { exact: true }).click();
    await page.getByRole("button", { name: engine === "codex" ? /权限与执行环境/ : /权限模式/ }).click();
    const choice = engine === "codex" ? "Full Access" : "Bypass Permissions";
    await page.getByRole("dialog").getByRole("button", { name: new RegExp(`^${choice}`) }).click();
    if (engine === "codex") await page.keyboard.press("Escape");
    await expect(page.locator(".work-settings-pop")).toContainText(choice);
    await expect(page.locator("textarea")).toHaveValue("keep this draft");
    await page.getByText("工作设置", { exact: true }).click();
    await page.getByRole("button", { name: engine === "codex" ? /权限与执行环境/ : /权限模式/ }).click();
    const reset = engine === "codex" ? "Work 私有工作区" : "Accept Edits";
    await page.getByRole("dialog").getByRole("button", { name: new RegExp(`^${reset}`) }).click();
    if (engine === "codex") await page.keyboard.press("Escape");
    await expect(page.locator(".work-settings-pop")).toContainText(reset);
  });

  test(`${engine} Work permission choice is included in the first submission`, async ({ page }) => {
    await page.goto(`${url}?engine=${engine}&work=1&new=1`);
    await page.locator(".newchat-access").click();
    const choice = engine === "codex" ? "Full Access" : "Bypass Permissions";
    await page.getByRole("dialog").getByRole("button", { name: new RegExp(`^${choice}`) }).click();
    if (engine === "codex") await page.keyboard.press("Escape");
    await page.locator("textarea").fill("first task");
    await page.getByRole("button", { name: "开始", exact: true }).click();
    await expect(page.getByTestId("events")).toContainText(engine === "codex" ? ":danger-full-access" : "bypassPermissions");
    await expect(page.getByTestId("events")).toContainText("first task");
  });
}

test("Work permission selection waits for native confirmation", async ({ page }) => {
  await page.goto(`${url}?engine=claude&work=1&reject-control=1`);
  await page.getByText("工作设置", { exact: true }).click();
  await page.getByRole("button", { name: /权限模式/ }).click();
  await page.getByRole("dialog").getByRole("button", { name: /^Bypass Permissions/ }).click();
  await expect(page.getByTestId("events")).toContainText("bypassPermissions");
  await expect(page.locator(".work-settings-pop")).toContainText("Accept Edits");
});
