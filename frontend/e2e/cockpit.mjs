import { chromium } from "playwright-core";
import { mkdir } from "node:fs/promises";
import { strict as assert } from "node:assert";

const url = process.argv[2];
assert.equal(new URL(url).hostname, "127.0.0.1");
const root = "/api/v1/racks/rack_01";
const browser = await chromium.launch({
  channel: "chrome",
  headless: true,
  args: ["--disable-background-networking"],
});
const page = await browser.newPage({
  viewport: { width: 1440, height: 900 },
  reducedMotion: "reduce",
  locale: "zh-CN",
});
const output = "../artifacts/ui_v2_preview";
await mkdir(output, { recursive: true });
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => {
  if (m.type() === "error") errors.push(m.text());
});
page.on("response", (r) => {
  if (r.status() >= 400) errors.push(r.status() + " " + r.url());
});
await page.route("**/*", (route) =>
  new URL(route.request().url()).origin === url
    ? route.continue()
    : route.abort(),
);
const btn = (name) =>
  page.getByRole("button", { name: new RegExp("(^| )" + name + "$") });
const shot = async (name) => {
  await page.evaluate(() =>
    Promise.all(
      [...document.images]
        .filter((i) => i.getBoundingClientRect().left < innerWidth)
        .map((i) => i.decode()),
    ),
  );
  await page.screenshot({
    path: output + "/" + name + ".png",
  });
};
const get = async (path) => (await page.request.get(url + path)).json();
const events = [];
const dev = await page.context().newCDPSession(page);
await dev.send("Network.enable");
dev.on("Network.eventSourceMessageReceived", (e) => events.push(e.eventName));
page.setDefaultTimeout(30000);
page.setDefaultNavigationTimeout(60000);
try {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await page.getByText("SSE 已连接").waitFor();
  await page.locator(".photo").waitFor();
  await page.getByRole("link", { name: /loom-arena/ }).waitFor();
  await page.getByRole("link", { name: /loom-eval/ }).waitFor();
  assert.equal(await page.locator(".slot").count(), 8);
  await shot("01_cockpit_default");
  await page.locator(".node").nth(2).click();
  await page.getByText("历史回看", { exact: true }).waitFor();
  await page.getByText("前后对比", { exact: true }).click();
  await page.getByAltText("操作后").waitFor();
  await page.getByText("原图", { exact: true }).click();
  await btn("回到实时").click();
  await page.getByText("叠图", { exact: true }).click();
  const [issue] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().endsWith("/phone_01/macros") && r.request().method() === "POST",
    ),
    btn("加入队列").click(),
  ]);
  const { run_id } = await issue.json();
  const path = "/api/v1/macros/" + run_id;
  await btn("放行").waitFor();
  await page.getByAltText("拟执行目标").waitFor();
  assert.equal((await get(path)).status, "AWAITING_APPROVAL");
  assert(events.includes("hitl.pending"));
  await page
    .getByText("宏已加入队列", { exact: true })
    .waitFor({ state: "hidden" });
  await shot("02_hitl_step_approval");
  await btn("任务队列").click();
  await page.getByText("全机柜队列", { exact: true }).waitFor();
  await shot("03_floating_queue_expanded");
  await btn("收起队列").click();
  await btn("放行").click();
  await page.getByText("已完成 1 / 3 步").waitFor();
  await page.getByText("全托管", { exact: true }).first().click();
  await page.waitForFunction(
    async (path) =>
      (await (await fetch(path)).json()).execution_mode === "autonomous",
    path,
  );
  if ((await get(path)).status === "AWAITING_APPROVAL")
    await btn("放行").click();
  await page.waitForFunction(
    async (path) => (await (await fetch(path)).json()).status === "COMPLETED",
    path,
  );
  assert(events.includes("hitl.resolved"));
  await page.getByText("调度器巡航", { exact: true }).waitFor();
  await page.getByText(/执行模式已更新/).waitFor({ state: "hidden" });
  await btn("硬件急停 E-STOP").click();
  await btn("确认硬件急停").waitFor();
  await page.getByRole("dialog").waitFor();
  await btn("确认硬件急停").click({ trial: true });
  await page.waitForFunction(() => {
    const dialog = document.querySelector('[role="dialog"]');
    const box = dialog.getBoundingClientRect();
    return (
      box.width > 400 &&
      box.height > 120 &&
      dialog.contains(document.elementFromPoint(innerWidth / 2, innerHeight / 2)) &&
      dialog.checkVisibility({ opacityProperty: true, visibilityProperty: true }) &&
      !dialog.getAnimations({ subtree: true }).length
    );
  });
  await shot("04_estop_confirm_modal");
  assert.equal((await get(root)).breaker, "CLOSED");
  const [ack] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith("/estop")),
    btn("确认硬件急停").click(),
  ]);
  assert.equal(ack.status(), 200);
  await page.getByRole("dialog").waitFor({ state: "hidden" });
  await btn("复位熔断").waitFor();
  assert.equal((await get(root)).ready, false);
  assert(await btn("加入队列").isDisabled());
  await btn("复位熔断").click();
  await btn("确认复位并解除").click();
  await btn("软暂停").waitFor();
  assert.equal((await get(root)).ready, true);
  const handoff = page.getByRole("switch", { name: "Eval 让路模式" });
  await handoff.click();
  await page.getByText(/评测让路中/).waitFor();
  assert(await btn("加入队列").isDisabled());
  await page.waitForFunction(
    async (root) => (await (await fetch(root)).json()).running === null,
    root,
  );
  await handoff.click();
  await page.getByText(/评测让路中/).waitFor({ state: "hidden" });
  await btn("软暂停").click();
  await btn("恢复调度").waitFor();
  await btn("恢复调度").click();
  await page.locator(".slot").nth(6).click();
  await page.getByText(/模拟验收/).waitFor();
  await page.getByPlaceholder(/对A打字发送/).fill("对A打字发送-你好呀");
  await btn("解析预览").click();
  await page.getByText(/"send_message"/).waitFor();
  await btn("确认加入队列").click();
  await btn("放行").waitFor();
  await btn("中止").click();
  await btn("多机时间泳道").click();
  await page.locator(".lane i").first().waitFor();
  await page.keyboard.press("Escape");
  assert(events.includes("alarm.triggered") && events.includes("eval.handoff"));
  assert.equal(
    await page.evaluate(() => document.documentElement.scrollHeight),
    900,
  );
  // 首次订阅收到一次正常 EOF，验证原生重连后快照覆盖旧状态。
  const second = await browser.newPage();
  let subscriptions = 0;
  second.on("pageerror", (e) => errors.push(e.message));
  second.on("console", (m) => {
    if (m.type() === "error") errors.push(m.text());
  });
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
  assert.equal(await second.locator(".slot").count(), 8);
  await second.close();
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ events: [...new Set(events)], errors, run_id }));
} catch (e) {
  console.error(e, errors, events.slice(-15));
  await page.screenshot({ path: "../artifacts/ui_failure.png" });
  process.exitCode = 1;
} finally {
  await browser.close();
}
