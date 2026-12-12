import { test, expect } from "@playwright/test";

test("studio keeps a separate in-memory text draft while using a manuscript file", async ({page}) => {
  await page.goto("/");
  await page.getByLabel("任务名称").fill("春天");
  const copy = page.getByLabel("文稿正文");
  await copy.fill("这一段不会被覆盖。");
  await page.getByRole("button",{name:"路径", exact:true}).click();
  await page.getByPlaceholder("选择 .txt / .docx / .ssml / .md").fill("D:\\测试\\秋天.txt");
  await page.getByText("使用此文件").click();
  await expect(page.getByLabel("任务名称")).toHaveValue("秋天");
  await expect(copy).toHaveCount(0);
  await page.getByText("全部任务").click();
  await page.getByRole("button",{name:"工作台"}).click();
  await page.getByText("恢复文字稿").click();
  await expect(page.getByLabel("任务名称")).toHaveValue("春天");
  await expect(copy).toHaveValue("这一段不会被覆盖。");
  await page.reload();
  await expect(copy).toHaveValue("");
});

test("editing actions insert punctuation, preserve undo and audition only the selected passage", async ({page}) => {
  await page.goto("/");
  const copy = page.getByLabel("文稿正文");
  await copy.fill("春天来了");
  await copy.press("Home");
  await copy.press("ArrowRight");
  await copy.press("ArrowRight");
  await page.getByText("插入停顿").click();
  await page.getByText("短停顿").click();
  await expect(copy).toHaveValue("春天，来了");
  await page.getByRole("button", {name:"撤销"}).click();
  await expect(copy).toHaveValue("春天来了");
  await page.getByRole("button", {name:"重做"}).click();
  await expect(copy).toHaveValue("春天，来了");
  await copy.press("Home");
  await copy.press("Shift+ArrowRight");
  await copy.press("Shift+ArrowRight");
  await page.getByText("读音", {exact:true}).click();
  await expect(page.getByRole("dialog").getByRole("textbox")).toHaveValue("春天");
  await page.keyboard.press("Escape");
  await expect(copy).toHaveValue("春天，来了");
});

test("focus, advanced parameters and queue preserve the active manuscript", async ({page}) => {
  await page.goto("/");
  const copy = page.getByLabel("文稿正文");
  await copy.fill("秋天。");
  await page.getByRole("button",{name:"专注编辑"}).click();
  await expect(page.getByText("开始合成")).toBeHidden();
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:"参数",exact:true}).click();
  await page.getByLabel("音调数值").fill("12");
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:"参数",exact:true}).click();
  await expect(page.getByLabel("音调数值")).toHaveValue("12");
  await page.getByText("恢复默认声音").click();
  await expect(page.getByLabel("音调数值")).toHaveValue("0");
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:/提交预检/}).click();
  await expect(page.getByRole("dialog").getByText("今日额度")).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button",{name:/任务队列/}).click();
  await expect(page.locator(".queue-body")).toHaveCount(0);
  await page.getByRole("button",{name:/任务队列/}).click();
  await page.getByText("中文 Batch 测试", {exact:true}).click();
  await expect(page.getByRole("heading",{name:"任务详情"})).toBeVisible();
  await page.getByRole("button",{name:"工作台"}).click();
  await expect(copy).toHaveValue("秋天。");
});

for (const [width,height] of [[1080,680],[1080,720],[1200,800],[1280,720],[1366,768],[1920,1080]]) {
  test("studio fits essentials at " + width + "x" + height, async ({page}) => {
    await page.setViewportSize({width,height});
    await page.goto("/");
    await expect(page.getByText("音色目录已刷新")).toBeVisible();
    for (const element of [page.getByLabel("文稿正文"), page.getByLabel("输出文件夹"),
      page.getByText("开始合成"), page.getByText("全部任务"), page.getByText("插入停顿"),
      page.getByLabel("语速数值"), page.getByLabel("Azure 账号")]) {
      await expect(element).toBeInViewport({ratio: 0.99});
    }
    expect(await page.locator(".studio").evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
    expect(await page.locator(".studio-copy").evaluate(el => el.clientHeight)).toBeGreaterThan(200);
    await page.getByLabel("任务名称").fill("雨季来信");
    await page.getByLabel("文稿正文").fill("那年秋天，南方的雨比往常来得更早。\n\n我在巷口等了一会儿，隔着蒙蒙的雨幕，看见那间小小的书店还亮着灯。门前的旧招牌换了颜色，檐下那串风铃，却依然唱着我熟悉的调子。\n\n推开门时，柜台后的人抬起头来。\n\n「好久不见。」他说。");
    await page.getByLabel("文稿正文").blur();
    await expect(page.getByText(/预计 110 字符/)).toBeVisible();
    await page.screenshot({path:test.info().outputPath("studio-" + width + "-" + height + ".png")});
  });
}
