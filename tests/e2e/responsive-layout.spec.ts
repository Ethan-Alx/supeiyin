import { expect, test, type Locator, type Page } from "@playwright/test";


const VIEWPORTS = [
  { width: 1366, height: 768 },
  { width: 1200, height: 800 },
  { width: 1080, height: 720 }
] as const;

async function expectUsefulGeometry(page: Page, locator: Locator): Promise<void> {
  await expect(locator).toBeVisible();
  const box = await locator.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.width).toBeGreaterThan(20);
  expect(box!.height).toBeGreaterThan(18);
  expect(box!.x).toBeGreaterThanOrEqual(0);
  expect(box!.x + box!.width).toBeLessThanOrEqual((page.viewportSize()?.width ?? 0) + 1);
}

async function expectDropZoneGeometry(page: Page, slot: string): Promise<void> {
  const zone = page.locator(`[data-file-drop-slot="${slot}"]`);
  await zone.scrollIntoViewIfNeeded();
  await expectUsefulGeometry(page, zone);
  await zone.evaluate((element) => {
    element.setAttribute("data-file-drop-active", "true");
  });
  await expect(zone).toHaveAttribute("data-file-drop-active", "true");
  await expect.poll(async () =>
    zone.evaluate((element) => {
      const style = getComputedStyle(element);
      return [style.borderColor, style.boxShadow, style.backgroundColor];
    }),
  ).not.toEqual(["rgba(0, 0, 0, 0)", "none", "rgba(0, 0, 0, 0)"]);
}

for (const viewport of VIEWPORTS) {
  test(`workbench keeps primary controls usable at ${viewport.width}x${viewport.height}`, async ({
    page
  }) => {
    await page.setViewportSize(viewport);
    await page.goto("/");
    await expect(page).toHaveTitle(/速配音/);
    await expect(page.getByRole("heading", { name: "新建任务" })).toBeVisible();

    const controls = [
      page.getByLabel("文稿正文"),
      page.getByRole("button", { name: "导入文稿" }),
      page.getByLabel("Azure 账号"),
      page.getByLabel("语言"),
      page.getByRole("combobox", { name: "音色", exact: true }),
      page.getByLabel("输出文件夹"),
      page.getByRole("button", { name: "开始合成" })
    ];
    for (const control of controls) {
      await expectUsefulGeometry(page, control);
    }

    const geometry = await page.evaluate(() => ({
      documentWidth: document.documentElement.scrollWidth,
      viewportWidth: window.innerWidth
    }));
    expect(geometry.documentWidth).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  });

  test(`desktop file drop zones remain reachable and highlight correctly at ${viewport.width}x${viewport.height}`, async ({
    page
  }) => {
    await page.setViewportSize(viewport);
    await page.goto("/");

    await expectDropZoneGeometry(page, "synthesis-manuscript");

    await page.getByRole("button", { name: "字幕", exact: true }).click();
    await expect(page.getByRole("heading", { name: "仅匹配字幕" })).toBeVisible();
    await expectDropZoneGeometry(page, "subtitle-audio");
    await expectDropZoneGeometry(page, "subtitle-manuscript");

    const geometry = await page.evaluate(() => ({
      documentWidth: document.documentElement.scrollWidth,
      viewportWidth: window.innerWidth,
    }));
    expect(geometry.documentWidth).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  });

  test(`task details keep copy action reachable at ${viewport.width}x${viewport.height}`, async ({
    page
  }) => {
    await page.setViewportSize(viewport);
    await page.goto("/");
    await page.getByRole("button", { name: "任务", exact: true }).click();
    await expect(page.getByRole("heading", { name: "活动任务" })).toBeVisible();

    const copyButton = page.getByRole("button", { name: "复制详情" });
    if (!(await copyButton.isVisible())) {
      await page.getByText("中文 Batch 测试", { exact: true }).first().click();
    }
    await expectUsefulGeometry(page, copyButton);

    const rowActions = page.locator(".row-actions").first();
    await expectUsefulGeometry(page, rowActions);
    const geometry = await page.evaluate(() => ({
      documentWidth: document.documentElement.scrollWidth,
      viewportWidth: window.innerWidth
    }));
    expect(geometry.documentWidth).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  });
}
