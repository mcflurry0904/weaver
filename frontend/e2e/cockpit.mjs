import { chromium } from "playwright-core";
import { mkdir } from "node:fs/promises";
import { strict as assert } from "node:assert";

const url = process.argv[2];
assert.equal(new URL(url).hostname, "127.0.0.1");
const root = "/api/v1/racks/rack_01";
const slot = root + "/slots/phone_01";
const browser = await chromium.launch({
  channel: "chrome",
  headless: true,
  args: ["--disable-background-networking"],
});
const viewport = { width: 1600, height: 980 };
const page = await browser.newPage({
  viewport,
  reducedMotion: "reduce",
  locale: "zh-CN",
});
const output = "../artifacts/ui_v2_1_preview";
await mkdir(output, { recursive: true });
const errors = [];
function watchErrors(target) {
  target.on("pageerror", (e) => errors.push(e.message));
  target.on("console", (m) => {
    if (m.type() === "error") errors.push(m.location().url + " " + m.text());
  });
  target.on("response", (r) => {
    if (r.status() >= 400) errors.push(r.status() + " " + r.url());
  });
}
watchErrors(page);
await page.route("**/*", (route) => {
  if (new URL(route.request().url()).origin === url) return route.continue();
  errors.push("外部请求 " + route.request().url());
  return route.abort();
});
const btn = (name) =>
  page.getByRole("button", { name: new RegExp("(^| )" + name + "$") });
const id = (key) => page.getByTestId(key);
const rackMode = (text) => id("rack-mode").filter({ hasText: text }).waitFor();
const exact = (name) => page.getByText(name, { exact: true });
const get = async (path) => {
  const response = await page.request.get(url + path);
  assert(response.ok(), path);
  return response.json();
};
const action = async (locator, path, method = "POST") => {
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.url() === url + path && r.request().method() === method,
    ),
    locator.click(),
  ]);
  assert(
    response.ok(),
    path + " " + response.status() + " " + (await response.text()),
  );
  return response.json();
};
const shot = async (name) => {
  await page.mouse.move(0, 0);
  await page.waitForFunction(() =>
    [...document.images].every((img) => {
      const { top, bottom, left, right } = img.getBoundingClientRect();
      return (
        top >= innerHeight ||
        bottom <= 0 ||
        left >= innerWidth ||
        right <= 0 ||
        (img.complete && img.naturalWidth > 0)
      );
    }),
  );
  await page.screenshot({ path: output + "/" + name + ".png" });
};
const portrait = async (image, src) => {
  const target = src ? image.and(page.locator(`img[src="${src}"]`)) : image;
  await target.waitFor();
  const frame = await target.evaluate(async (i) => {
    await i.decode();
    return {
      w: i.naturalWidth,
      h: i.naturalHeight,
      src: i.getAttribute("src"),
    };
  });
  assert(frame.w > 0 && frame.h > frame.w, JSON.stringify(frame));
  assert.doesNotMatch(frame.src, /verification/);
  return frame;
};
const events = [];
const dev = await page.context().newCDPSession(page);
await dev.send("Network.enable");
dev.on("Network.eventSourceMessageReceived", (e) => events.push(e.eventName));
page.setDefaultTimeout(30000);
page.setDefaultNavigationTimeout(60000);
try {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await page.getByText("SSE 已连接").waitFor();
  await page
    .locator("footer")
    .getByText(/魔法布服务.*1\s*在线.*[1-9]\d*\s*块/)
    .waitFor();
  await page
    .locator("footer")
    .getByText(/哨兵.*\d.*FPS/i)
    .waitFor();
  assert.doesNotMatch(
    await page.locator("body").innerText(),
    /\bEval\b|loom-arena|评测让路/i,
  );
  assert.equal(await page.locator(".slot").count(), 8);
  assert.equal(await page.locator(".tools [role=tab]").count(), 0);
  await rackMode("待命 · 等待指令");
  assert((await get("/health")).standby);
  assert.equal((await get(root + "/macros")).length, 0);
  assert.equal(await page.locator(".slot .state", { hasText: "待命" }).count(), 8);
  await portrait(page.locator('img.photo[src*="sentry-crop.jpg"]'));
  await btn("启动自动巡航").waitFor();
  await page.screenshot({ path: "../artifacts/standby.png" });

  // 先核实冷启动画面，再显式下发五次手控，供后续分镜回放。
  const profile = await page.request.patch(url + slot + "/profile", {
    data: { control_mode: "macro" },
  });
  assert(profile.ok());
  for (let i = 0; i < 5; i++) {
    const task = await page.request.post(url + slot + "/tasks", { data: {} });
    assert.equal(task.status(), 202);
  }
  await page.locator(".node img").nth(4).waitFor({
    state: "attached",
    timeout: 40000,
  });
  await rackMode("待命 · 等待指令");
  assert.equal((await get(slot)).completed, 5);
  assert((await get(root)).standby);
  const start = await action(id("auto-cruise"), root + "/auto-cruise");
  assert(start.auto_cruise_enabled && !start.standby);
  await rackMode("自动巡航中");
  await btn("停止自动巡航").waitFor();
  assert.deepEqual(
    await page.evaluate(() => [
      document.documentElement.scrollWidth,
      document.documentElement.scrollHeight,
    ]),
    [viewport.width, viewport.height],
  );

  await id("sentry-entry").click();
  await id("sentry-frame").waitFor();
  await id("sentry-beam").waitFor();
  await id("sentry-slot-phone_01").waitFor();
  assert.equal(await page.locator("svg [data-sentry-slot]").count(), 8);
  const beam = page.getByRole("switch", { name: "龙门与横梁" });
  await beam.click();
  await id("sentry-beam").waitFor({ state: "hidden" });
  await beam.click();
  await id("sentry-beam").waitFor();
  const previous = await get(root + "/sentry/state");
  assert(
    previous.online && previous.fps > 0 && previous.beam.quad_px.length === 4,
  );
  const sweep = await action(id("sentry-sweep"), root + "/sentry/sweep");
  assert(sweep.frame_id > previous.frame_id);
  assert.deepEqual(sweep.gantry_mm, [0, 0]);
  assert.equal(sweep.slots.length, 8);
  for (const p of sweep.slots) {
    assert.equal(p.quad_px.length, 4);
    assert(
      !p.occluded && Number.isFinite(p.delta_mm) && Number.isFinite(p.yaw_deg),
      JSON.stringify(p),
    );
  }
  await id("sentry-slot-phone_07").click();
  const detail = id("sentry-detail");
  await detail.getByText("视觉重标定").waitFor();
  await action(detail.getByText("暂停机位"), root + "/slots/phone_07/pause");
  await action(detail.getByText("恢复机位"), root + "/slots/phone_07/resume");
  await id("sentry-slot-phone_01").click();
  await detail.getByText("进入单机位操控台").waitFor();
  await exact("全景巡检已完成").waitFor({ state: "hidden" });
  await page.waitForFunction(
    () =>
      document.querySelector("[data-testid=sentry-frame]")?.naturalWidth > 0,
  );
  await shot("01_sentry_panorama");
  assert(events.includes("sentry.updated"));
  const stop = await action(id("auto-cruise"), root + "/auto-cruise");
  assert(!stop.auto_cruise_enabled);
  await rackMode("待命 · 等待指令");
  assert((await get(root)).standby);
  await detail.getByText("进入单机位操控台").click();

  assert.equal(await page.locator(".tools [role=tab]").count(), 0);
  await exact("单步确认").waitFor();
  assert.equal(await exact("单步确认").count(), 1);
  const photo = page.locator(".photo");
  const overlay = await portrait(photo);
  await page
    .locator(".node")
    .filter({ has: page.locator("img") })
    .nth(2)
    .click();
  await exact("历史回看").waitFor();
  await exact("原图").click();
  await portrait(photo);
  await btn("回到实时").click();
  await exact("哨兵视角").click();
  await page.waitForFunction(() =>
    document.querySelector(".photo")?.src.includes("sentry-crop.jpg"),
  );
  await portrait(photo);
  await exact("叠图").click();
  await portrait(photo, overlay.src);
  for (const [label, mode] of [
    ["HITL 半托管", "hitl_assisted"],
    ["单步确认", "step_by_step"],
  ]) {
    const profile = await action(exact(label), slot + "/profile", "PATCH");
    assert.equal(profile.default_execution_mode, mode);
    assert.equal((await get(slot)).default_execution_mode, mode);
  }
  const cloth = (await get("/api/v1/cloths/catalog")).find(
    (c) => c.cloth_id === "playground",
  );
  const skill = cloth.skills.find((s) => s.skill === "play_whack");
  assert(cloth.online && cloth.routes.includes("whack") && skill);
  await id("mount-cloth").click();
  await id("cloth-playground").click();
  await id("route-whack").click();
  const theme = page.getByRole("combobox", { name: "theme" });
  await theme.press("ArrowDown");
  await exact("pool").first().waitFor({ state: "attached" });
  await theme.press("ArrowDown");
  await theme.press("Enter");
  await page.getByRole("dialog").getByTitle("pool").waitFor();
  await page
    .getByRole("dialog")
    .getByText(cloth.label, { exact: true })
    .first()
    .waitFor();
  await shot("03_cloth_mount_modal");
  await action(btn("确认挂载"), slot + "/mount-cloth");
  const mounted = await get(slot);
  assert.equal(mounted.target_kind, "magic_cloth");
  assert.equal(mounted.cloth_provider_id, cloth.provider_id);
  assert.equal(mounted.cartridge_id, cloth.cloth_id);
  assert.equal(mounted.cloth_route, "whack");
  assert.equal(mounted.cloth_seed, 42);
  assert.deepEqual(mounted.cloth_params, { theme: "pool" });
  assert.equal(mounted.control_mode, "macro");
  const card = id("skill-" + skill.skill);
  await card.waitFor();
  assert((await card.innerText()).includes(skill.label));
  await card.click();
  await page.getByLabel("rounds").fill("1");
  const run = await action(btn("加入队列"), slot + "/macros");
  assert.deepEqual(run.goal, { skill: skill.skill, params: { rounds: 1 } });
  assert.equal(run.execution_mode, "step_by_step");
  const path = "/api/v1/macros/" + run.run_id;
  await btn("放行").waitFor();
  const preview = await portrait(page.getByAltText("拟执行目标"));
  const pending = await get(path);
  assert.equal(pending.status, "AWAITING_APPROVAL");
  await rackMode("等待放行");
  assert(!(await get(root)).auto_cruise_enabled);
  assert.equal(pending.steps[0].intent.type, "tap");
  assert.equal(pending.steps[0].overlay_url, preview.src);
  assert(events.includes("hitl.pending"));
  await btn("任务队列").click();
  await exact("全机柜队列").waitFor();
  await page.locator(".queue").getByText(/待审/).first().waitFor();
  await exact("宏已加入队列").waitFor({ state: "hidden" });
  await shot("04_hitl_and_floating_queue");
  await btn("收起队列").click();
  // 等待 SSE 驱动的时间轴刷新，确认浏览器收到了这次放行产生的新 trace。
  const [timeline] = await Promise.all([
    page.waitForResponse(
      async (r) =>
        r.url() === url + slot + "/timeline" &&
        (await r.json()).some(
          (f) => f.macro_run_id === run.run_id && f.status === "completed",
        ),
    ),
    action(btn("放行"), path + "/approve"),
  ]);
  assert(events.includes("hitl.resolved"));
  const completed = await get(path);
  assert.equal(completed.status, "COMPLETED");
  assert.equal(completed.decisions[0].decision, "approve");
  const item = (await timeline.json()).find(
    (f) => f.trace_id === completed.steps[0].trace_id,
  );
  assert(
    item?.verification?.hit &&
      item.before_url &&
      item.after_url &&
      item.overlay_url,
  );
  assert.notEqual(item.before_url, item.after_url);
  await portrait(photo, item.overlay_url);
  if ((await card.getAttribute("aria-expanded")) === "true") await card.click();
  await exact("前后对比").click();
  const before = await portrait(page.getByAltText("操作前"), item.before_url);
  const after = await portrait(page.getByAltText("操作后"), item.after_url);
  assert.equal(before.w, after.w);
  assert.equal(before.h, after.h);
  const images = await page
    .locator(".pair img")
    .evaluateAll((images) =>
      images.map((i) => i.getBoundingClientRect().toJSON()),
    );
  assert.equal(images.length, 2);
  assert(
    images[0].right <= images[1].left &&
      images[0].width > 0 &&
      images[1].width > 0,
  );
  assert(
    !(await (await page.request.get(url + before.src)).body()).equals(
      await (await page.request.get(url + after.src)).body(),
    ),
  );
  await rackMode("待命 · 等待指令");
  assert((await get("/health")).standby);
  await shot("02_slot_cockpit_and_command");
  await action(id("unmount-cloth"), slot + "/mount-cloth", "DELETE");
  assert.equal((await get(slot)).target_kind, "web_mock");

  await page.locator(".tools textarea").fill("连击 1 次靶心");
  await btn("解析预览").click();
  await page.getByRole("dialog").waitFor();
  const parsed = await action(btn("确认加入队列"), slot + "/macros");
  assert.equal(parsed.goal.skill, "target_burst");
  await action(btn("中止"), "/api/v1/macros/" + parsed.run_id + "/reject");
  await btn("硬件急停 E-STOP").click();
  await btn("确认硬件急停").click({ trial: true });
  assert.equal((await get(root)).breaker, "CLOSED");
  const ack = await action(btn("确认硬件急停"), root + "/estop");
  assert.equal(ack.breaker, "CIRCUIT_OPEN");
  await btn("复位熔断").waitFor();
  assert.equal((await get(root)).ready, false);
  const health = await get("/health");
  assert(health.healthy && health.breaker === "OPEN");
  assert(await id("mount-cloth").isDisabled());
  await btn("复位熔断").click();
  await action(btn("确认复位并解除"), root + "/reset-breaker");
  assert.equal((await get(root)).ready, true);
  await page.getByRole("dialog").waitFor({ state: "hidden" });
  await rackMode("待命 · 等待指令");
  await page.getByRole("button", { name: "安全菜单" }).click();
  const pause = page.getByRole("menuitem", { name: /软暂停/ });
  await pause.click({ trial: true, timeout: 5000 });
  await action(pause, root + "/pause");
  assert.equal((await get(root)).paused, true);
  await rackMode("已软暂停");
  await action(btn("恢复调度"), root + "/resume");
  await rackMode("待命 · 等待指令");
  await btn("多机时间泳道").click();
  await page.locator(".lane i").first().waitFor();
  await page.keyboard.press("Escape");
  assert(events.includes("alarm.triggered"));

  // 首次订阅收到一次正常 EOF，验证原生重连后快照覆盖旧状态。
  const second = await browser.newPage();
  let subscriptions = 0;
  watchErrors(second);
  await second.route("**/*", async (route) => {
    const target = new URL(route.request().url());
    if (target.origin !== url) return route.abort();
    if (target.pathname.endsWith("/events/stream") && ++subscriptions === 1) {
      return route.fulfill({
        contentType: "text/event-stream",
        body: "retry: 80\n\n",
      });
    }
    await route.continue();
  });
  await second.goto(url, { waitUntil: "domcontentloaded" });
  await second.getByText("SSE 已连接").waitFor({ timeout: 30000 });
  assert.equal(subscriptions, 2);
  await second.locator(".slot").first().waitFor();
  assert.equal(await second.locator(".slot").count(), 8);
  await portrait(second.locator(".photo"));
  await second.close();
  assert.deepEqual(errors, []);
  console.log(
    JSON.stringify({
      events: [...new Set(events)],
      errors,
      run_id: run.run_id,
      skill: run.goal.skill,
      slots: sweep.slots.length,
      frame_id: sweep.frame_id,
      before,
      after,
    }),
  );
} catch (e) {
  console.error(e, errors, events.slice(-15));
  await page.screenshot({ path: "../artifacts/ui_failure.png" });
  process.exitCode = 1;
} finally {
  await browser.close();
}
