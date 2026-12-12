import { expect, test } from "@playwright/test";


test("local accounts render before unrelated startup requests finish", async ({ page }) => {
  let supportDiagnosticRequests = 0;
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {
      apiBaseUrl: "http://startup.test",
      sessionToken: "startup-token"
    };
  });
  await page.route("http://startup.test/**", async (route) => {
    const url = new URL(route.request().url());
    const json = async (body: unknown) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body)
      });
    };
    if (url.pathname === "/accounts") {
      await json([
        {
          id: "account-local",
          display_name: "本地缓存账号",
          region: "southeastasia",
          enabled: true,
          created_at: "2026-07-15T00:00:00Z"
        }
      ]);
      return;
    }
    if (url.pathname.startsWith("/jobs") || url.pathname === "/diagnostics/support") {
      if (url.pathname === "/diagnostics/support") {
        supportDiagnosticRequests += 1;
      }
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      await json(
        url.pathname.startsWith("/jobs")
          ? { items: [], total: 0, page: 1, page_size: 80, total_pages: 0 }
          : {}
      );
      return;
    }
    if (url.pathname.endsWith("/voices")) {
      if (url.searchParams.get("refresh") === "false") {
        await json([
          {
            short_name: "en-US-CachedNeural",
            locale: "en-US",
            gender: "Female",
            local_name: "Cached",
            voice_type: "Neural",
            sample_rate_hertz: 24000,
            styles: []
          }
        ]);
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      await json([
        {
          short_name: "en-US-LiveNeural",
          locale: "en-US",
          gender: "Female",
          local_name: "Live",
          voice_type: "Neural",
          sample_rate_hertz: 24000,
          styles: []
        }
      ]);
      return;
    }
    if (url.pathname === "/accounts/account-local") {
      await json({
        id: "account-local",
        display_name: "本地缓存账号",
        region: "southeastasia",
        enabled: true,
        created_at: "2026-07-15T00:00:00Z",
        usage: {},
        health: { status: "unknown" },
        recent_usage: []
      });
      return;
    }
    if (url.pathname.endsWith("/usage-ledger")) {
      await json({ items: [], total: 0, page: 1, page_size: 50, total_pages: 0 });
      return;
    }
    await json({});
  });

  await page.goto("/");

  await expect(page.getByLabel("Azure 账号")).toHaveValue("account-local", {
    timeout: 500
  });
  await expect(page.getByRole("combobox", { name: "音色", exact: true })).toHaveValue("en-US-CachedNeural", {
    timeout: 500
  });
  await expect(page.getByText("正在刷新音色目录")).toBeVisible({
    timeout: 500
  });
  await expect(page.getByText("音色目录已刷新")).toBeVisible({
    timeout: 2_500
  });
  expect(supportDiagnosticRequests).toBe(0);

  await page.getByRole("button", { name: "诊断" }).click();
  await expect.poll(() => supportDiagnosticRequests, { timeout: 2_500 }).toBe(1);
});

test("a slow region cannot overwrite the newly selected account voices", async ({ page }) => {
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {
      apiBaseUrl: "http://startup-switch.test",
      sessionToken: "startup-token"
    };
  });
  await page.route("http://startup-switch.test/**", async (route) => {
    const url = new URL(route.request().url());
    const fulfill = (body: unknown) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body)
      });
    if (url.pathname === "/accounts") {
      await fulfill([
        { id: "account-slow", display_name: "慢区域", region: "slow", enabled: true },
        { id: "account-fast", display_name: "快区域", region: "fast", enabled: true }
      ]);
      return;
    }
    if (url.pathname.startsWith("/jobs")) {
      await fulfill({ items: [], total: 0, page: 1, page_size: 80, total_pages: 0 });
      return;
    }
    if (url.pathname === "/diagnostics/support") {
      await fulfill({});
      return;
    }
    if (url.pathname.endsWith("/voices")) {
      const account = url.pathname.includes("account-fast") ? "Fast" : "Slow";
      if (url.searchParams.get("refresh") === "true") {
        await new Promise((resolve) =>
          setTimeout(resolve, account === "Slow" ? 1_500 : 50)
        );
      }
      await fulfill([
        {
          short_name: `en-US-${account}${url.searchParams.get("refresh") === "true" ? "Live" : "Cached"}Neural`,
          locale: "en-US",
          gender: "Female",
          local_name: account,
          voice_type: "Neural",
          sample_rate_hertz: 24000,
          styles: []
        }
      ]);
      return;
    }
    if (/\/accounts\/account-(slow|fast)$/.test(url.pathname)) {
      const id = url.pathname.split("/").pop();
      await fulfill({ id, display_name: id, region: id, enabled: true, usage: {}, health: { status: "unknown" }, recent_usage: [] });
      return;
    }
    if (url.pathname.endsWith("/usage-ledger")) {
      await fulfill({ items: [], total: 0, page: 1, page_size: 50, total_pages: 0 });
      return;
    }
    await fulfill({});
  });

  await page.goto("/");
  await expect(page.getByLabel("Azure 账号")).toHaveValue("account-slow");
  await page.getByLabel("Azure 账号").selectOption("account-fast");
  await expect(page.getByRole("combobox", { name: "音色", exact: true })).toHaveValue("en-US-FastLiveNeural", {
    timeout: 500
  });
  await page.waitForTimeout(1_600);
  await expect(page.getByRole("combobox", { name: "音色", exact: true })).toHaveValue("en-US-FastLiveNeural");
  await expect(page.getByText("音色目录已刷新")).toBeVisible();
});
