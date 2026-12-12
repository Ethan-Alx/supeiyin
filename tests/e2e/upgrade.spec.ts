import { expect, test } from "@playwright/test";

test("desktop without runtime never submits an in-memory job", async ({ page }) => {
  await page.addInitScript(() => {
    Object.assign(window, { __TAURI_INTERNALS__: { invoke: async () => null } });
  });
  await page.goto("/");
  await expect(page.getByText(/本地服务尚未连接/)).toBeVisible();
  await expect(page.getByText("生产账号", {exact: true})).toHaveCount(0);
  await expect(page.getByLabel("Azure 账号")).toHaveValue("");
});

test("compact subtitle operations fit desktop widths", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", {name:"字幕", exact:true}).click();
  await expect(page.getByText("中文 Batch 测试").first()).toBeVisible();
  for (const [width, height] of [[1366,768],[1280,720],[1200,800],[1080,720]]) {
    await page.setViewportSize({width,height});
    const table = page.locator(".table-wrap");
    await expect.poll(() => table.evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0);
    const box = await table.boundingBox();
    const item = await page.getByLabel("更多操作：中文 Batch 测试").boundingBox();
    expect(item!.x + item!.width).toBeLessThanOrEqual(box!.x + box!.width);
  }
});

test("refresh preserves 240 jobs and searches beyond the first page", async ({ page }) => {
  const rows = Array.from({length:240}, (_,i) => ({
    id: String(i+1), display_name: "稿件-" + (i+1), language: "zh-CN", mode:"rest",
    account_id:"account", status: i === 0 ? "running" : "completed", revision:1,
    subtitle_status:"completed", voice:{short_name:"voice"}, created_at:String(9000-i),
    total_chunks:1,completed_chunks:1,failed_chunks:0,updated_at:"2026-12-12"
  }));
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {apiBaseUrl:"http://pagination.test",sessionToken:"test"};
  });
  await page.route("http://pagination.test/**", async route => {
    const {pathname,searchParams:p} = new URL(route.request().url());
    if (pathname === "/jobs-page") {
      const size = Math.min(200,Number(p.get("page_size")));
      const index = Number(p.get("page"));
      const query = p.get("query");
      const all = rows.filter(item => !query || item.display_name.includes(query) ||
        (query === "合成中" && item.status === "running"));
      return route.fulfill({json:{page:index,page_size:size,total:all.length,
        items: all.slice((index-1)*size,index*size)}});
    }
    await route.fulfill({json: pathname === "/accounts" ? [] :
      rows.find(row => pathname === "/jobs/"+row.id) || {items:[]}});
  });
  await page.goto("/");
  await page.getByRole("button",{name:"任务",exact:true}).click();
  const search = page.getByPlaceholder("搜索任务名、音色、状态");
  await search.fill("稿件-231");
  await expect(page.getByRole("cell",{name:"稿件-231",exact:true})).toBeVisible();
  await search.fill("合成中");
  await expect(page.getByRole("cell",{name:"合成中",exact:true})).toBeVisible();
  await search.clear();
  await expect(page.getByText(/已载入 80/)).toBeVisible();
  for (const count of [160,240]) {
    const more = page.getByRole("button",{name:"加载更多任务",exact:true});
    while (await more.isVisible()) await more.click();
    await page.getByRole("button",{name:"加载更早任务"}).click();
    await expect(page.getByText(new RegExp("已载入 "+count))).toBeVisible();
  }
  await page.getByRole("button",{name:"刷新",exact:true}).click();
  await expect(page.getByText("任务列表已刷新")).toBeVisible();
  await expect(page.getByText(/已载入 240/)).toBeVisible();
});

test("late account polling cannot replace a newly selected account", async ({ page }) => {
  let release!: () => void;
  const slow = new Promise<void>(resolve => { release = resolve; });
  let hold = false;
  const accounts = ["A","B"].map(id => ({
    id, display_name: "演示账号"+id, region: "eastasia", enabled: true,
    created_at: "2026-12-01T12:00:00Z"
  }));
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl:"http://ledger.test", sessionToken:"test" };
  });
  await page.route("http://ledger.test/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/accounts/A" && hold) await slow;
    const json = path === "/accounts" ? accounts : path.endsWith("/voices") ? []
      : accounts.find(a => path === "/accounts/"+a.id) ??
        { items:[], total:0, page_size:80, page:1 };
    await route.fulfill({json});
  });
  await page.goto("/");
  await page.getByRole("button",{name:"账号",exact:true}).click();
  const details = page.locator(".account-main-panel dd");
  await expect(details.filter({hasText:"演示账号A"})).toBeVisible();
  hold = true;
  await page.getByRole("button",{name:"任务",exact:true}).click();
  const pending = page.waitForRequest(req => req.url().endsWith("/accounts/A"),{timeout:4000});
  await page.getByRole("button",{name:"刷新",exact:true}).click();
  await pending;
  try {
    await page.getByRole("button",{name:"账号",exact:true}).click();
    await page.getByRole("button",{name:"设为当前",exact:true}).click();
    await expect(details.filter({hasText:"演示账号B"})).toBeVisible();
    const delivered = page.waitForResponse(response => response.url().endsWith("/accounts/A"));
    release();
    await (await delivered).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(details.filter({hasText:"演示账号B"})).toBeVisible();
    await expect(details.filter({hasText:"演示账号A"})).toHaveCount(0);
  } finally { release(); }
});

test("a slow response body cannot block a later list refresh", async ({ page }) => {
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {
      apiBaseUrl:"http://deadline.test",sessionToken:"test",requestTimeoutMs:250
    };
    const nativeFetch = window.fetch.bind(window);
    let ready = false;
    window.fetch = async (url, init) => {
      if (String(url).startsWith("http://deadline.test/jobs-page") && !ready) {
        return new Response(new ReadableStream({
          start(controller) {
            init?.signal?.addEventListener("abort", () => {
              ready = true;
              controller.error(new DOMException("cancelled", "AbortError"));
            });
          }
        }));
      }
      return nativeFetch(url,init);
    };
  });
  await page.route("http://deadline.test/**", route => route.fulfill({
    json: route.request().url().endsWith("/accounts") ? [] :
      { items:[], page:1, page_size:80, total:0 }
  }));
  await page.goto("/");
  await expect(page.getByText(/本地服务请求超时/)).toBeVisible();
  await page.getByRole("button", {name:"任务",exact:true}).click();
  await page.getByRole("button", {name:"刷新",exact:true}).click();
  await expect(page.getByText("任务列表已刷新")).toBeVisible();
});
