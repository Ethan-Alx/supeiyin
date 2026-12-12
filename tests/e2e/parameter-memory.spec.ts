import { expect, test } from "@playwright/test";


test("safe synthesis parameters survive an app restart", async ({ page }) => {
  await page.goto("/");

  await page.getByLabel("输出文件夹").fill("D:\\团队输出");
  await page.getByRole("button", { name: "实时 REST", exact: true }).click();
  await page
    .locator("label.slider-field")
    .filter({ hasText: "语速" })
    .locator('input[type="number"]')
    .fill("1.25");

  await page.reload();

  await expect(page.getByLabel("输出文件夹")).toHaveValue("D:\\团队输出");
  await expect(page.getByRole("button", { name: "实时 REST", exact: true })).toHaveClass(
    /selected/,
  );
  await expect(
    page
      .locator("label.slider-field")
      .filter({ hasText: "语速" })
      .locator('input[type="number"]'),
  ).toHaveValue("1.25");
  await page.getByRole("button", { name: "路径", exact: true }).click();
  await expect(
    page.getByPlaceholder("选择 .txt / .docx / .ssml / .md"),
  ).toHaveValue("");
});
