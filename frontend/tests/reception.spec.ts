import path from "node:path";
import { test, expect } from "@playwright/test";
const captureDir = process.env.ASTER_CAPTURE_DIR || "../docs/evidence";

test("schedule filters, date controls, keyboard navigation and mobile width", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(page.getByText("Dr Asha Menon")).toBeVisible();
  await page.getByLabel("Filter by specialty").selectOption("Cardiology");
  await expect(page.getByText("Dr Arjun Rao")).toBeVisible();
  await expect(page.getByText("Dr Asha Menon")).toHaveCount(0);
  const before = await page.locator(".daybar strong").innerText();
  await page.route("**/api/dashboard?day=*", (route) =>
    route.fulfill({ status: 503, body: "Unavailable" }),
  );
  await page.getByRole("button", { name: "Next date" }).click();
  await expect(page.getByRole("alert")).toContainText("could not be loaded");
  await expect(page.getByText("Dr Arjun Rao")).toHaveCount(0);
  await page.unroute("**/api/dashboard?day=*");
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.locator(".daybar strong")).not.toHaveText(before);
  await page.getByRole("button", { name: "Appointments", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Appointment register" }),
  ).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    390,
  );
});

test("browser WebRTC, mute, structured receipts and committed SSE snapshots", async ({
  page,
  request,
  context,
  browser,
}) => {
  await context.grantPermissions(["microphone"]);
  const secondContext = await browser.newContext();
  const second = await secondContext.newPage();
  await Promise.all([page.goto("/"), second.goto("http://127.0.0.1:8011/")]);
  await page.getByRole("button", { name: "Try call", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("status")).toContainText("Listening", {
    timeout: 35000,
  });
  await expect
    .poll(
      async () => (await (await request.get("/fixture/audio")).json()).frames,
    )
    .toBeGreaterThan(0);
  await dialog.getByRole("button", { name: "Mute", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Unmute" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await dialog.getByRole("button", { name: "Unmute" }).click();
  await request.post("/fixture/partial");
  await expect(
    dialog.getByText("Fixture partial", { exact: false }),
  ).toBeVisible();
  await request.post("/fixture/final");
  await request.post("/fixture/final");
  await expect(dialog.getByText("Fixture final", { exact: false })).toHaveCount(
    1,
  );
  await expect(
    dialog.getByText("Fixture partial", { exact: false }),
  ).toHaveCount(0);
  await second
    .getByRole("button", { name: "Appointments", exact: true })
    .click();
  const booked = await (await request.post("/fixture/book")).json();
  expect(booked.receipt.status).toBe("Confirmed");
  expect(await (await request.get("/fixture/ledger")).json()).toEqual([{
    reference: booked.receipt.reference, slot_id: booked.receipt.slot_id, status: "Confirmed", suffix: "3210",
  }]);
  await expect(dialog.getByText(booked.receipt.reference)).toBeVisible();
  await expect(dialog.getByText("Fixture transcript")).toBeVisible();
  await expect(
    second.getByRole("row").filter({ hasText: booked.receipt.reference }),
  ).toContainText("Confirmed");
  console.log("Fixture commit observed to second-tab assertion (ms)", Date.now() - booked.commit_observed_ms);
  const day = booked.receipt.start.slice(0, 10);
  await expect(page.locator(".schedule [aria-label='09:00 Booked']")).toHaveCount(1);
  const snapshot = await (
    await request.get("/api/dashboard?day=" + day)
  ).json();
  expect(
    snapshot.doctors[0].slots.some(
      (s: { status: string }) => s.status === "Booked",
    ),
  ).toBeTruthy();
  if (process.env.ASTER_CAPTURE_FIXTURE === "1")
    await page.screenshot({
      path: path.resolve(captureDir, "fixture-booked.png"),
    });
  const moved = await (await request.post("/fixture/move")).json();
  expect(moved.receipt.reference).toBe(booked.receipt.reference);
  expect(moved.receipt.previous_start).toBe(booked.receipt.start);
  expect(await (await request.get("/fixture/ledger")).json()).toEqual([{
    reference: booked.receipt.reference, slot_id: moved.receipt.slot_id, status: "Confirmed", suffix: "3210",
  }]);
  await expect(page.locator(".schedule [aria-label='10:00 Booked']")).toHaveCount(1);
  await expect(page.locator(".schedule [aria-label='09:00 Booked']")).toHaveCount(0);
  await expect(dialog.locator(".receipt")).toHaveCount(1);
  await expect(dialog.locator(".receipt")).toContainText("Rescheduled");
  await expect(
    second.getByRole("row").filter({ hasText: booked.receipt.reference }),
  ).toContainText(moved.receipt.start.slice(11, 16));
  if (process.env.ASTER_CAPTURE_FIXTURE === "1")
    await page.screenshot({
      path: path.resolve(captureDir, "review-rescheduled.png"),
    });
  await secondContext.setOffline(true);
  await request.post("/fixture/cancel");
  expect(await (await request.get("/fixture/ledger")).json()).toEqual([{
    reference: booked.receipt.reference, slot_id: moved.receipt.slot_id, status: "Cancelled", suffix: "3210",
  }]);
  await secondContext.setOffline(false);
  await second.bringToFront();
  await expect(
    second.getByRole("row").filter({ hasText: booked.receipt.reference }),
  ).toContainText("Cancelled");
  await expect(
    dialog.locator(".receipt").filter({ hasText: "Cancelled" }),
  ).toBeVisible();
  await request.post("/fixture/delayed-book-result");
  await expect(dialog.getByText("End of delayed result fixture")).toBeVisible();
  await expect(dialog.locator(".receipt")).toContainText("Cancelled");
  if (process.env.ASTER_CAPTURE_FIXTURE === "1")
    await page.screenshot({ path: path.resolve(captureDir, "fixture-cancelled.png") });
  await secondContext.close();
  const endStart = Date.now();
  await dialog.getByRole("button", { name: "End call" }).click();
  await expect(dialog.getByRole("status")).toHaveText("Ended");
  console.log("Fixture hangup to Ended assertion (ms)", Date.now() - endStart);
  await dialog.getByRole("button", { name: "Call again" }).click();
  await expect(dialog.getByRole("status")).toContainText("Listening", {
    timeout: 35000,
  });
  await expect(dialog.locator(".receipt,.callerLine,.agentLine")).toHaveCount(
    0,
  );
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("missing provider and denied microphone are actionable", async ({
  page,
}) => {
  await page.route("**/api/dashboard*", async (route) => {
    const res = await route.fetch();
    const data = await res.json();
    data.missing = ["ELEVENLABS_API_KEY"];
    await route.fulfill({ json: data });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Try call", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("ELEVENLABS_API_KEY");
  await page.unroute("**/api/dashboard*");
  await page.context().grantPermissions([]);
  await page.getByRole("button", { name: "Start a new call" }).click();
  await expect(page.getByRole("alert")).toContainText(/microphone|permission/i);
});

test("late interim after a final does not reappear", async ({page, context, request}) => {
  await context.grantPermissions(["microphone"]);
  await page.goto("/");
  await page.getByRole("button", {name: "Try call", exact:true}).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("status")).toContainText("Listening", {timeout:35000});
  await request.post("/fixture/final");
  await expect(dialog.getByText("Fixture final")).toBeVisible();
  await request.post("/fixture/partial");
  await request.post("/fixture/final");
  await expect(dialog.getByText("Fixture final")).toHaveCount(1);
  await expect(dialog.locator(".callerLine.draft")).toHaveCount(0);
  await dialog.getByRole("button", {name:"End call"}).click();
});

test("an unanswered microphone prompt times out and allows a fresh call", async ({page}) => {
  await page.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = () => new Promise(() => {});
  });
  await page.goto("/");
  await page.clock.install();
  await page.getByRole("button", {name:"Try call",exact:true}).click();
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("Requesting microphone");
  await page.clock.fastForward(36000);
  await expect(page.getByText("Call setup timed out.", {exact:false})).toBeVisible();
  await expect(page.getByRole("button",{name:"Start a new call"})).toBeVisible();
});


test("empty roster and initial HTTP failure remain explicit", async ({page}) => {
  await page.route("**/api/dashboard?day=*", route => route.fulfill({status:503,body:"Offline"}));
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("could not be loaded");
  await expect(page.locator(".sync")).toContainText("Refresh needed");
  await page.unroute("**/api/dashboard?day=*");
  await page.route("**/api/dashboard?day=*", async route => {
    const day = new URL(route.request().url()).searchParams.get("day");
    await route.fulfill({json:{date:day,today:day,doctors:[],appointments:[],revision:0,missing:[]}});
  });
  await page.getByRole("button",{name:"Retry",exact:true}).click();
  await expect(page.getByText("No doctors match this schedule.")).toBeVisible();
  await expect(page.getByText("No appointments yet")).toBeVisible();
});

test("closing during setup ignores the late permission result", async ({page}) => {
  await page.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = () => new Promise(() => {});
  });
  await page.goto("/");
  const start = page.getByRole("button",{name:"Try call",exact:true});
  await start.click();
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("Requesting microphone");
  await page.getByRole("button",{name:"Close call companion"}).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(start).toBeEnabled();
  await start.click();
  await expect(page.getByRole("dialog")).toHaveCount(1);
  await expect(page.locator(".receipt,.callerLine,.agentLine")).toHaveCount(0);
  await page.getByRole("button",{name:"End call",exact:true}).click();
  await expect(page.getByRole("dialog").getByRole("status")).toHaveText("Ended");
});

test("hangup cleans up session so ended pc_id returns 410 while retry opens a fresh call", async ({
  page,
  context,
  request,
}) => {
  await context.grantPermissions(["microphone"]);
  await page.goto("/");
  const offerPromise = page.waitForResponse(
    (res) => res.url().endsWith("/api/offer") && res.request().method() === "POST",
  );
  await page.getByRole("button", { name: "Try call", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("status")).toContainText("Listening", { timeout: 35000 });
  const offerJson = await (await offerPromise).json();
  expect(typeof offerJson.pc_id).toBe("string");

  await request.post("/fixture/final");
  await expect(dialog.getByText("Fixture final")).toBeVisible();

  await dialog.getByRole("button", { name: "End call" }).click();
  await expect(dialog.getByRole("status")).toHaveText("Ended", { timeout: 10000 });

  // Wait briefly for server cleanup and confirm stale ended pc_id cannot be resurrected
  await expect
    .poll(async () => {
      const r = await request.post("/api/offer", {
        data: { type: "offer", sdp: "v=0", pc_id: offerJson.pc_id, restart_pc: true },
      });
      return r.status();
    })
    .toBe(410);

  // Starting a fresh call yields clean transcripts and reaches Listening
  await dialog.getByRole("button", { name: "Call again" }).click();
  await expect(dialog.getByRole("status")).toContainText("Listening", { timeout: 35000 });
  await expect(dialog.getByText("Fixture final")).toHaveCount(0);
  await dialog.getByRole("button", { name: "End call" }).click();
});
