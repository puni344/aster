import { test, expect } from "@playwright/test";

test.afterEach(async ({ request }) => {
  await request.post("/fixture/reset");
});

test("role sign-in, REST slot booking, reschedule, cancel, history and governance audit", async ({
  page,
}) => {
  const consoleErrors: string[] = [];
  page.on("pageerror", (err) => consoleErrors.push(err.message));

  await page.goto("/");
  await expect(page.getByText("Dr Asha Menon")).toBeVisible();

  // Sign in as Receptionist via onboarding modal
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const authDialog = page.getByRole("dialog", { name: "Role onboarding sign in" });
  await expect(authDialog).toHaveAttribute("aria-modal", "true");
  await authDialog.getByLabel("Demo account / role").selectOption("receptionist-demo");
  await authDialog.getByRole("button", { name: "Activate role session" }).click();
  await expect(page.getByText("Meenakshi K (Main Receptionist)")).toBeVisible();

  // Book an open slot directly via doctor schedule button
  const firstOpen = page.locator(".slots button.open").first();
  await expect(firstOpen).toBeVisible();
  await firstOpen.click();

  const bookDialog = page.getByRole("dialog", { name: "Book appointment" });
  await expect(bookDialog).toHaveAttribute("aria-modal", "true");
  await bookDialog.getByLabel("Patient synthetic mobile (+91...)").fill("+919876543210");
  await bookDialog.getByRole("button", { name: "Confirm booking" }).click();

  // Verify confirmation banner & register row appear
  const banner = page.locator(".receiptBanner");
  await expect(banner).toBeVisible();
  await expect(banner).toContainText("Confirmed");

  // Switch to Appointments tab & verify Reschedule + Cancel + History filter
  await page.getByRole("button", { name: "Appointments", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Appointment register", level: 1 })).toBeVisible();
  const row = page.locator(".register tbody tr").first();
  await expect(row).toContainText("Confirmed");

  await row.getByRole("button", { name: "Reschedule" }).click();
  const moveDialog = page.getByRole("dialog", { name: "Reschedule appointment" });
  await moveDialog.getByRole("button", { name: "Confirm reschedule" }).click();
  await expect(banner).toContainText("Confirmed");

  await row.getByRole("button", { name: "Cancel" }).click();
  const cancelDialog = page.getByRole("dialog", { name: "Cancel appointment" });
  await cancelDialog.getByRole("button", { name: "Confirm cancellation" }).click();
  await expect(page.locator(".register tbody tr").first()).toContainText("Cancelled");

  await page.getByLabel("Filter appointments by status").selectOption("Confirmed");
  await expect(page.getByText("No appointments yet")).toBeVisible();
  await page.getByLabel("Filter appointments by status").selectOption("Cancelled");
  await expect(page.locator(".register tbody tr")).toHaveCount(1);

  // Doctor role enforces read-only bookings and denies Audit tab
  await page.getByRole("button", { name: "Switch role" }).click();
  await page.getByLabel("Demo account / role").selectOption("doctor-asha");
  await page.getByRole("button", { name: "Activate role session" }).click();
  await page.getByRole("button", { name: "Audit", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText(/Audit|Permission|lacks|denied/i);

  // Clinic Admin inspects real RBAC matrix & security audit log
  await page.getByRole("button", { name: "Switch role" }).click();
  await page.getByLabel("Demo account / role").selectOption("clinic-admin-demo");
  await page.getByRole("button", { name: "Activate role session" }).click();
  await expect(page.getByRole("heading", { name: "RBAC & audit governance", level: 1 })).toBeVisible();
  await expect(page.getByText("platform_admin")).toBeVisible();
  await expect(page.locator(".auditGrid table tbody tr").first()).toBeVisible();

  // Sign out cleanly
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeVisible();
  expect(consoleErrors).toEqual([]);
});

test("accessibility landmarks, keyboard controls, and mobile responsiveness", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(page.getByRole("navigation", { name: "Workspace" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Reception desk");

  // Open booking dialog from keyboard-focusable Open slot button
  const slotBtn = page.locator(".slots button.open").first();
  await slotBtn.focus();
  await expect(slotBtn).toBeFocused();
  await page.keyboard.press("Enter");
  const bookDialog = page.getByRole("dialog", { name: "Book appointment" });
  await expect(bookDialog).toBeVisible();
  await bookDialog.getByRole("button", { name: "Cancel" }).click();
  await expect(bookDialog).toHaveCount(0);

  // Switch to Audit tab and verify 0 horizontal overflow on mobile
  await page.getByRole("button", { name: "Audit", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("RBAC & audit governance");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
