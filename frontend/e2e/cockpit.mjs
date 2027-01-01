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
const output = "../artifacts/p4_baseline";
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
const rackHealth = (text) => id("rack-mode").filter({ hasText: text }).waitFor();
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
const waitImages = async () => {
  await page.waitForFunction(() =>
    [...document.images].every((img) => {
      const { top, bottom, left, right } = img.getBoundingClientRect();
      if (
        top >= innerHeight ||
        bottom <= 0 ||
        left >= innerWidth ||
        right <= 0
      )
        return true;
      return img.complete && img.naturalWidth > 0;
    }),
  );
};
const waitLive = async (testId) => {
  const el = id(testId);
  await el.waitFor();
  await page.waitForFunction(
    (tid) => {
      const node = document.querySelector(`[data-testid="${tid}"]`);
      return (
        node &&
        node.getAttribute("data-stream-state") === "live" &&
        Number(node.getAttribute("data-frame-w")) > 0 &&
        Number(node.getAttribute("data-frame-h")) > 0
      );
    },
    testId,
  );
  return el;
};
const shot = async (name) => {
  await page.mouse.move(0, 0);
  await waitImages();
  await page.screenshot({ path: output + "/" + name + ".png" });
};
const portrait = async (image, src) => {
  const target = src ? image.and(page.locator(`img[src="${src}"]`)) : image;
  await target.waitFor();
  const isMjpeg = (await target.getAttribute("src"))?.includes(".mjpg");
  if (isMjpeg) {
    await page.waitForFunction(
      (sel) => {
        const el = document.querySelector(sel);
        return el && el.naturalWidth > 0 && el.naturalHeight > el.naturalWidth;
      },
      `img.photo[src*="stream.mjpg"]`,
    );
    const frame = await target.evaluate((i) => ({
      w: i.naturalWidth,
      h: i.naturalHeight,
      src: i.getAttribute("src"),
    }));
    return frame;
  }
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
const assertNoScrollbars = async (tag) => {
  const result = await page.evaluate(() => {
    const check = (el) => ({
      w: el.scrollWidth - el.clientWidth,
      h: el.scrollHeight - el.clientHeight,
    });
    const targets = {
      doc: document.documentElement,
      header: document.querySelector("header"),
      radar: document.querySelector(".radar"),
      slots: document.querySelector(".slots"),
      main: document.querySelector("main"),
      metrics: document.querySelector(".metrics"),
      tools: document.querySelector(".tools"),
      footer: document.querySelector("footer"),
    };
    const report = {};
    for (const [k, el] of Object.entries(targets)) {
      if (el) report[k] = check(el);
    }
    return report;
  });
  for (const [k, v] of Object.entries(result)) {
    assert(v.w <= 1 && v.h <= 1, `${tag} scrollbar in ${k}: ${JSON.stringify(v)}`);
  }
};
const assertCleanUI = async () => {
  const text = await page.locator("body").innerText();
  assert.doesNotMatch(
    text,
    /\b(AI|Agent|HITL|Eval)\b|✨|置信度|让我|loom-arena|评测让路/i,
    `Forbidden text found: ${text}`,
  );
  assert.equal(await page.locator(".bot").count(), 0);
  assert.equal(await page.locator(".floating").count(), 0);
  assert.equal(await page.locator(".ant-message-success").count(), 0);
};

const events = [];
const dev = await page.context().newCDPSession(page);
await dev.send("Network.enable");
dev.on("Network.eventSourceMessageReceived", (e) => events.push(e.eventName));
page.setDefaultTimeout(30000);
page.setDefaultNavigationTimeout(60000);

try {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await id("link-health").filter({ hasText: "链路正常" }).waitFor();
  await page
    .locator("footer")
    .getByText(/魔法布服务.*1\s*在线.*[1-9]\d*\s*块/)
    .waitFor();
  assert.equal(await page.locator(".slot").count(), 8);
  assert.equal(await page.locator(".tools [role=tab]").count(), 0);
  assert.equal(await page.locator(".tools textarea").count(), 0);
  await rackHealth("正常");
  assert((await get("/health")).standby);
  assert.equal((await get("/health")).run_mode, "standby");
  assert.equal((await get(root + "/macros")).length, 0);
  assert.equal(await page.locator(".slot .state", { hasText: "待命" }).count(), 8);
  await waitLive("slot-live-video");
  await assertNoScrollbars("1600x980 standby");
  await assertCleanUI();
  await shot("01_standby_1600");

  // 快速切槽压测：验证 WebSocket 复用不会耗尽 HTTP/1.1 连接池
  for (const sid of ["phone_02", "phone_03", "phone_04", "phone_05", "phone_01"]) {
    await page.locator(".slot", { hasText: sid }).click();
  }
  await waitLive("slot-live-video");

  // 手眼流高清直连验证
  await exact("手眼流").click();
  await waitLive("hand-live-video");
  await shot("07_hand_stream");
  await exact("实时流").click();
  await waitLive("slot-live-video");

  // 检查 1440×900 也零滚动条
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(150);
  await assertNoScrollbars("1440x900 standby");
  await shot("02_standby_1440");
  await page.setViewportSize(viewport);
  await page.waitForTimeout(100);

  // 先核实冷启动画面，再显式下发五次手控，供后续分镜抽屉回放。
  const profile = await page.request.patch(url + slot + "/profile", {
    data: { control_mode: "macro" },
  });
  assert(profile.ok());
  for (let i = 0; i < 5; i++) {
    const task = await page.request.post(url + slot + "/tasks", { data: {} });
    assert.equal(task.status(), 202);
  }
  await id("review-drawer-btn").filter({ hasText: "回看 (5)" }).waitFor({
    timeout: 40000,
  });
  await rackHealth("正常");
  assert.equal((await get(slot)).completed, 5);
  assert((await get(root)).standby);

  // 顶栏三段模式切换到巡航
  const cruiseBtn = id("rack-mode-switch").getByText("巡航", { exact: true });
  const start = await action(cruiseBtn, root + "/mode");
  assert(start.auto_cruise_enabled && start.run_mode === "cruise");

  // 全景台面（全宽实时 WebSocket 视频流 + 顶栏图层开关）
  await id("sentry-entry").click();
  await waitLive("sentry-frame");
  await id("sentry-beam").waitFor();
  await id("sentry-slot-phone_01").waitFor();
  assert.equal(await page.locator("svg [data-sentry-slot]").count(), 8);
  assert.equal(await page.locator("aside.tools").count(), 0);
  const beam = page.getByRole("switch", { name: "龙门横梁" });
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
  await id("sentry-slot-phone_07").click();
  const detail = id("sentry-detail");
  await detail.getByText("视觉重标定").waitFor();
  await action(detail.getByText("暂停机位"), root + "/slots/phone_07/pause");
  await action(detail.getByText("恢复机位"), root + "/slots/phone_07/resume");
  await id("sentry-slot-phone_01").click();
  await detail.getByText("进入单机位").waitFor();
  await assertNoScrollbars("1600x980 panorama");
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(150);
  await assertNoScrollbars("1440x900 panorama");
  await page.setViewportSize(viewport);
  await page.waitForTimeout(100);
  await assertCleanUI();
  await shot("03_sentry_panorama");
  assert(events.includes("sentry.updated"));

  // 切回待命
  const standbyBtn = id("rack-mode-switch").getByText("待命", { exact: true });
  const stop = await action(standbyBtn, root + "/mode");
  assert(!stop.auto_cruise_enabled && stop.run_mode === "standby");
  await rackHealth("正常");
  await page.waitForFunction(async (u) => (await (await fetch(u)).json()).standby, url + root);
  await detail.getByText("进入单机位").click();

  // 分镜回看抽屉
  await id("review-drawer-btn").click();
  await page.locator(".reviewItem").nth(2).waitFor();
  await shot("05_review_drawer");
  await page.locator(".reviewItem").nth(2).click();
  await exact("历史回看").waitFor();
  await exact("原图").click();
  await portrait(page.locator(".photo"));
  await btn("回到实时").click();
  await waitLive("slot-live-video");

  // 单槽模式与审批策略切换（无成功 toast）
  for (const [labelText, mode] of [
    ["半托管", "hitl_assisted"],
    ["单步", "step_by_step"],
  ]) {
    const updated = await action(exact(labelText), slot + "/profile", "PATCH");
    assert.equal(updated.default_execution_mode, mode);
    assert.equal((await get(slot)).default_execution_mode, mode);
  }
  await assertCleanUI();

  // 挂载魔法布 -> 下发 play_whack -> 待审 -> 队列 Modal -> 放行 -> 前后对比
  const cloth = (await get("/api/v1/cloths/catalog")).find(
    (c) => c.cloth_id === "playground",
  );
  const skill = cloth.skills.find((s) => s.skill === "play_whack");
  assert(cloth.online && cloth.routes.includes("whack") && skill);
  // 挂载魔法布：来回切换布匹验证表单重置无卡死
  await id("mount-cloth").click();
  await id("cloth-qq").click();
  await id("cloth-demo_social").click();
  await id("cloth-playground").click();
  await id("route-whack").click();
  const theme = page.getByRole("combobox", { name: "theme" });
  await theme.press("ArrowDown");
  await exact("pool").first().waitFor({ state: "attached" });
  await theme.press("ArrowDown");
  await theme.press("Enter");
  await page.getByRole("dialog").getByTitle("pool").waitFor();
  await action(btn("确认挂载"), slot + "/mount-cloth");
  const mounted = await get(slot);
  assert.equal(mounted.target_kind, "magic_cloth");
  assert.equal(mounted.cloth_params.theme, "pool");
  const card = id("skill-" + skill.skill);
  await card.waitFor();
  await card.click();
  await page.getByLabel("rounds").fill("1");
  const run = await action(btn("加入队列"), slot + "/macros");
  const path = "/api/v1/macros/" + run.run_id;
  await btn("放行").waitFor();
  const preview = await portrait(page.getByAltText("拟执行目标"));
  const pending = await get(path);
  assert.equal(pending.status, "AWAITING_APPROVAL");
  assert.equal(pending.steps[0].overlay_url, preview.src);
  assert(events.includes("hitl.pending"));

  // 队列 Modal + P3 按需视觉复核（不自动放行）
  await id("vlm-review-btn").waitFor();
  await action(id("vlm-review-btn"), root + "/brain/macros/" + run.run_id + "/review");
  await id("vlm-review-note").filter({ hasText: "目标处于有效区域" }).waitFor();
  await shot("02_vlm_hitl_review");
  assert.equal((await get(path)).status, "AWAITING_APPROVAL");

  await id("queue-button").click();
  await page.locator(".queueModal").getByText("全机柜队列").waitFor();
  await page.locator(".queueModal .job").getByText(/待审/).first().waitFor();
  await shot("04_queue_modal");
  await page.keyboard.press("Escape");
  await page.locator(".queueModal").waitFor({ state: "hidden" });

  // 放行并等待新 trace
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
  const item = (await timeline.json()).find(
    (f) => f.trace_id === completed.steps[0].trace_id,
  );
  assert(item?.verification?.hit && item.before_url && item.after_url);
  await exact("前后对比").click();
  await portrait(page.getByAltText("操作前"), item.before_url);
  await portrait(page.getByAltText("操作后"), item.after_url);
  await action(id("unmount-cloth"), slot + "/mount-cloth", "DELETE");
  assert.equal((await get(slot)).target_kind, "web_mock");

  // P2：自然语言解析（直接按 Enter 触发） -> 就地一行 Mission 确认 -> 顶栏胶囊 -> 影子决策泳道 -> 停止 Mission
  await id("command-input").click();
  await id("command-input").fill("让 phone_01 和 phone_02 影子值守30分钟");
  const parseResp = page.waitForResponse(
    (r) => r.url() === url + root + "/brain/parse" && r.request().method() === "POST",
  );
  await id("command-input").press("Enter");
  const parsed = await parseResp;
  assert.equal(parsed.status(), 200);
  await id("mission-inline-confirm").waitFor();
  await assertCleanUI();
  await shot("01_mission_inline");
  const missionRes = await action(id("mission-confirm-btn"), root + "/missions");
  assert.equal(missionRes.status, "ACTIVE");
  await id("mission-pill").waitFor();
  await assertNoScrollbars("1600x980 mission active");
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(150);
  await assertNoScrollbars("1440x900 mission active");
  await page.setViewportSize(viewport);
  await page.waitForTimeout(100);
  await assertCleanUI();
  await shot("02_mission_active");

  // 触发一次影子评估，随后在多机时间泳道查看影子决策标记
  const tickRes = await page.request.post(url + root + "/brain/tick", {
    data: { force: true, trigger: "e2e" },
  });
  assert(tickRes.ok());
  await btn("多机时间泳道").click();
  await id("brain-swimlane-row").waitFor();
  await id("brain-decision-marker").last().waitFor();
  await id("brain-decision-marker").last().click();
  await id("decision-detail").waitFor();
  await assertCleanUI();
  await shot("03_swimlane_brain");
  await page.keyboard.press("Escape");

  // 停止 Mission，顶栏恢复 P1 形态
  const stopRes = await action(
    id("mission-stop-btn"),
    root + "/missions/" + missionRes.mission_id + "/stop",
  );
  assert.equal(stopRes.status, "STOPPED");
  await id("mission-pill").waitFor({ state: "hidden" });

  // 顶栏唯一命令栏：搜索技能 -> 就地一行确认 -> 截图 -> 确认入队 -> 取消
  await id("command-input").click();
  await id("command-input").fill("靶心");
  await page.getByRole("option", { name: /靶心连击/ }).click();
  await id("command-inline-confirm").waitFor();
  await shot("06_command_bar");
  const cmdRun = await action(id("command-confirm-btn"), slot + "/macros");
  assert.equal(cmdRun.goal.skill, "target_burst");
  await action(btn("中止"), "/api/v1/macros/" + cmdRun.run_id + "/reject");

  // P3：切换到托管模式 -> 触发 Tier 1 执行 + Tier 2 提案 -> 队列 Modal 审批 -> 大脑决策泳道 -> 急停回落待命
  const autopilotBtn = id("rack-mode-switch").getByText("托管", { exact: true });
  const apRes = await action(autopilotBtn, root + "/mode");
  assert.equal(apRes.run_mode, "autopilot");
  const apTick = await page.request.post(url + root + "/brain/tick", {
    data: { force: true, trigger: "e2e_autopilot" },
  });
  assert(apTick.ok());
  const apBody = await apTick.json();
  assert.equal(apBody.mode, "autopilot");
  assert(apBody.actions_taken >= 1);
  await id("queue-button").click();
  await page.locator(".queueModal").getByText("全机柜队列").waitFor();
  await id("proposal-item").first().waitFor();
  await assertNoScrollbars("1600x980 autopilot queue");
  await assertCleanUI();
  await shot("01_autopilot_queue_proposal");
  const propApproveUrl = /\/brain\/proposals\/[^/]+\/approve$/;
  const [propResp] = await Promise.all([
    page.waitForResponse(
      (r) => propApproveUrl.test(new URL(r.url()).pathname) && r.request().method() === "POST",
    ),
    id("proposal-approve-btn").first().click(),
  ]);
  assert(propResp.ok());
  await page.locator(".queueModal .ant-modal-close").click();
  await page.locator(".queueModal").waitFor({ state: "hidden" });

  await btn("多机时间泳道").click();
  await id("brain-swimlane-row").waitFor();
  await page.locator(".decisionDot.executed").last().waitFor();
  await page.locator(".decisionDot.executed").last().click();
  await id("decision-detail").filter({ hasText: "[已执行]" }).waitFor();
  await shot("03_swimlane_autopilot");
  await page.keyboard.press("Escape");

  // P4：闭环调优弹窗 -> 运行实验(KEPT) -> 查看已保留 -> 一键回滚(ROLLED_BACK)
  const tuneRun = await page.request.post(url + root + "/brain/tuning/run", {
    data: {
      patch: { burst_min: 5, burst_max: 8, motion_profile: "tuned_e2e" },
      baseline_run_id: "run_base",
      baseline_score: 40.0,
      candidate_run_id: "cand_e2e",
      rationale: "降低连击风险分",
    },
  });
  assert(tuneRun.ok());
  assert.equal((await tuneRun.json()).status, "KEPT");
  await id("tuning-modal-btn").click();
  await page.locator(".tuningModal").waitFor();
  await id("tuning-row").first().getByText("已保留").waitFor();
  await assertNoScrollbars("1600x980 tuning modal");
  await assertCleanUI();
  await shot("01_tuning_modal");
  const rbUrl = /\/brain\/tuning\/experiments\/[^/]+\/rollback$/;
  const [rbResp] = await Promise.all([
    page.waitForResponse(
      (r) => rbUrl.test(new URL(r.url()).pathname) && r.request().method() === "POST",
    ),
    id("tuning-rollback-btn").first().click(),
  ]);
  assert(rbResp.ok());
  await id("tuning-row").first().getByText("已回滚").waitFor();
  await page.locator(".tuningModal .ant-modal-close").click();
  await page.locator(".tuningModal").waitFor({ state: "hidden" });

  // 急停 / 复位 / 软暂停 / 恢复 / 泳道
  await btn("硬件急停 E-STOP").click();
  const ack = await action(btn("确认硬件急停"), root + "/estop");
  assert.equal(ack.breaker, "CIRCUIT_OPEN");
  assert.equal(ack.run_mode, "standby");
  await btn("复位熔断").waitFor();
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(150);
  await assertNoScrollbars("1440x900 breaker open");
  await page.setViewportSize(viewport);
  await page.waitForTimeout(100);
  await btn("复位熔断").click();
  await action(btn("确认复位并解除"), root + "/reset-breaker");
  await page.getByRole("dialog").waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "安全菜单" }).click();
  const pause = page.getByRole("menuitem", { name: /软暂停/ });
  assert.equal(await page.getByRole("menuitem", { name: /自毁/ }).count(), 0);
  await action(pause, root + "/pause");
  await rackHealth("已软暂停");
  await action(btn("恢复调度"), root + "/resume");
  await rackHealth("正常");
  await btn("多机时间泳道").click();
  await page.locator(".lane i").first().waitFor();
  await page.keyboard.press("Escape");
  assert(events.includes("alarm.triggered"));
  await assertCleanUI();

  // 页面刷新不卡死验证
  await page.reload({ waitUntil: "domcontentloaded" });
  await id("link-health").filter({ hasText: "链路正常" }).waitFor();
  await waitLive("slot-live-video");

  // SSE 断线重连验证
  const second = await browser.newPage({ viewport });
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
  await second.getByTestId("link-health").filter({ hasText: "链路正常" }).waitFor({ timeout: 30000 });
  assert.equal(subscriptions, 2);
  assert.equal(await second.locator(".slot").count(), 8);
  await second.close();

  assert.deepEqual(errors, []);
  console.log(
    JSON.stringify({
      events: [...new Set(events)],
      errors,
      run_id: run.run_id,
      cmd_run_id: cmdRun.run_id,
      slots: sweep.slots.length,
      frame_id: sweep.frame_id,
    }),
  );
} catch (e) {
  console.error(e, errors, events.slice(-15));
  await page.screenshot({ path: "../artifacts/p1_failure.png" });
  process.exitCode = 1;
} finally {
  await browser.close();
}
