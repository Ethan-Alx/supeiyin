import { expect, test } from "@playwright/test";

for (const viewport of [
  { width: 1366, height: 768 },
  { width: 1200, height: 800 },
  { width: 1080, height: 720 },
]) {
  test(`bundle preview requires current inputs at ${viewport.width}x${viewport.height}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.goto("/");
    await page.getByRole("button", { name: "字幕", exact: true }).click();
    await page.getByLabel("输入方式").selectOption("bundle");
    const path = page.getByPlaceholder("包含 summary、音频和时间边界的结果包");
    const submit = page.getByRole("button", { name: "使用时间数据生成字幕" });
    await expect(submit).toBeDisabled();
    await path.fill("C:\\example\\results");
    const box = await path.boundingBox();
    expect(box!.width).toBeGreaterThan(140);
    // ZIP/path selection triggers preflight without a second manual action.
    await expect(page.getByLabel("选择配音结果")).toHaveValue("0");
    await expect(submit).toBeEnabled();
    await page.screenshot({ path: `output/playwright/bundle-${viewport.width}x${viewport.height}.png`, fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width + 1);
    await path.fill("C:\\example\\changed");
    await expect(page.getByLabel("选择配音结果")).toHaveCount(0);
    await expect(submit).toBeDisabled();
    await page.getByRole("button", { name: "预检结果包", exact: true }).click();
    await expect(submit).toBeEnabled();
    await submit.click();
    await expect(page.getByRole("heading", { name: "仅匹配字幕" })).toBeVisible();
    await expect(page.getByRole("cell", { name: "0001", exact: true }).first()).toBeVisible();
  });
}

test("native ZIP drop switches mode and preflights automatically", async ({page}) => {
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl: "http://native-drop.test", sessionToken: "test" };
    const callbacks = new Map<number, (event: unknown) => void>();
    const listeners = new Map<number, {event:string;handler:number}>();
    let sequence = 0;
    const target = window as unknown as Record<string, any>;
    target.__TAURI_EVENT_PLUGIN_INTERNALS__={unregisterListener:(_event:string,id:number)=>listeners.delete(id)};
    target.__TAURI_INTERNALS__ = {
      metadata:{currentWindow:{label:"main"},currentWebview:{label:"main"}},
      transformCallback:(callback:(event:unknown)=>void)=>{const id=++sequence;callbacks.set(id,callback);return id;},
      unregisterCallback:(id:number)=>callbacks.delete(id),
      invoke:async(command:string,args:Record<string,any>)=>{
        if(command==="plugin:event|listen") {const id=++sequence;listeners.set(id,{event:args.event,handler:args.handler});return id;}
        if(command==="plugin:event|unlisten") {listeners.delete(args.eventId);return;}
        if(command==="plugin:window|scale_factor") return 1;
        if(command==="plugin:app|version") return "3.1.1";
        if(command==="validate_dropped_paths") return args.paths.map((path:string)=>({path}));
        return null;
      }
    };
    target.deliverNativeZip = () => {
      for(const [id,listener] of listeners) if(listener.event==="tauri://drag-drop") {
        callbacks.get(listener.handler)?.({event:listener.event,id,payload:{paths:["C:\\example\\results.zip"],position:{x:400,y:280}}});
      }
    };
  });
  await page.route("http://native-drop.test/**", async route => {
    const url = new URL(route.request().url());
    const json = url.pathname === "/subtitle-imports/preview" ? {
      schema_version: 1, entries: [{ entry_id: "0", audio_name: "voice.mp3",
        source_origin: "summary_ssml", source_preview: "测试", source_characters: 2,
        word_count: 2, usable_word_count: 2, sentence_count: 1, duration_ms: 6000, timing_level: "word", can_relayout: true,
        issues: [], fingerprint: "0".repeat(64) }]
    } : url.pathname === "/jobs-page" ? { items: [], page: 1, page_size: 80, total: 0 } : [];
    await route.fulfill({ json });
  });
  await page.goto("/");
  await page.getByRole("button",{name:"字幕",exact:true}).click();
  await expect(page.getByLabel("输入方式")).toHaveValue("audio");
  await page.evaluate(()=> (window as unknown as {deliverNativeZip:()=>void}).deliverNativeZip());
  await expect(page.getByLabel("输入方式")).toHaveValue("bundle");
  await expect(page.getByPlaceholder("包含 summary、音频和时间边界的结果包")).toHaveValue("C:\\example\\results.zip");
  await expect(page.getByLabel("选择配音结果")).toHaveValue("0");
  await expect(page.getByRole("button",{name:"使用时间数据生成字幕"})).toBeEnabled();
});
