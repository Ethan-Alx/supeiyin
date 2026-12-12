import { expect, test } from "@playwright/test";

for (const viewport of [
  { width: 1366, height: 768 }, { width: 1200, height: 800 }, { width: 1080, height: 720 },
]) {
  test(`subtitle stages retain measured facts at ${viewport.width}x${viewport.height}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    let phase = 0;
    const phases = [
      { stage: "checking_checkpoints", label: "检查已有对齐结果", inference: false, reused: true,
        execution: "复用时间数据，未运行对齐模型" },
      { stage: "model_loading", label: "加载对齐模型", inference: false, reused: false,
        execution: "未运行对齐模型" },
      { stage: "chunk_aligning", label: "对齐当前分段", inference: true, reused: false,
        execution: "已运行对齐模型" },
    ];
    const job = () => ({
      id: "stage-facts", display_name: "字幕阶段事实", revision: 20 + phase,
      mode: "rest", language: "en-US", account_id: "local-subtitle", region: "local",
      voice: { short_name: "local-subtitle-only", output_format: "audio-24khz-160kbitrate-mono-mp3", rate: 1, pitch_hz: 0, volume: 1, style: "default", style_degree: 1 },
      input_path: "source.txt", output_dir: "output", status: "completed", total_chunks: 1,
      completed_chunks: 1, failed_chunks: 0, input_characters: 12, subtitle_status: "pending",
      created_at: "2026-09-07T00:00:00Z", updated_at: `2026-09-07T00:00:${20 + phase}Z`,
      audio_artifact: { status: "completed", duration_ms: 120000 },
      subtitle_quality: { quality_level: "pending", alignment_progress: { stage: phases[phase].stage },
        alignment_runtime: { inference_executed: phases[phase].inference,
          timing_candidate_reused: phases[phase].reused } },
    });
    await page.addInitScript(() => {
      window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl: "http://stages.test", sessionToken: "test" };
    });
    await page.route("http://stages.test/**", async (route) => {
      const path = new URL(route.request().url()).pathname;
      let body: unknown = {};
      if (path === "/accounts") body = [];
      if (path === "/jobs-page") body = { items: [job()], total: 1, page: 1, page_size: 80, total_pages: 1 };
      if (path === "/jobs/stage-facts") body = { ...job(), chunk_summaries: [] };
      if (path.endsWith("/timing-candidates") || path.endsWith("/stage-events")) body = { items: [] };
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto("/");
    await page.getByRole("button", { name: "任务", exact: true }).click();
    await page.getByRole("cell", { name: "字幕阶段事实", exact: true }).click();
    await page.getByText("高级诊断", { exact: true }).click();
    const divider = page.getByRole("separator", { name: "调整任务列表和任务详情宽度" });
    await expect(divider).toHaveAttribute("aria-valuenow", "60");
    await divider.focus();
    await page.keyboard.press("Home");
    const list = page.locator(".tasks-panel");
    await expect(page.getByRole("heading", { name: "活动任务" })).toBeInViewport({ ratio: 1 });
    for (const control of [page.getByPlaceholder("搜索任务名、音色、状态"),
      page.getByRole("combobox", { name: "任务状态过滤" }),
      page.getByRole("button", { name: "打开：字幕阶段事实", exact: true })]) {
      await expect(control).toBeInViewport({ ratio: 1 });
      const bounds = await list.boundingBox();
      const box = await control.boundingBox();
      expect(box!.x).toBeGreaterThanOrEqual(bounds!.x);
      expect(box!.x + box!.width).toBeLessThanOrEqual(bounds!.x + bounds!.width);
    }
    await page.screenshot({ path: `output/playwright/stage-list-${viewport.width}x${viewport.height}.png`, fullPage: true });
    for (let index = 0; index < phases.length; index += 1) {
      phase = index;
      await page.getByRole("button", { name: "刷新", exact: true }).first().click();
      await expect(page.getByText(phases[phase].label, { exact: true })).toBeVisible();
      await expect(page.getByText(phases[phase].execution, { exact: true })).toBeVisible();
      await expect(page.getByText(/切词：未记录/)).toBeVisible();
      await expect(page.getByText(/重叠：未记录/)).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width + 1);
      if (phase === 2) {
        await page.getByText(phases[phase].execution, { exact: true }).scrollIntoViewIfNeeded();
        await expect(page.getByText(phases[phase].execution, { exact: true })).toBeInViewport({ ratio: 1 });
        await page.screenshot({ path: `output/playwright/stage-facts-${viewport.width}x${viewport.height}.png`, fullPage: true });
      }
    }
  });
}
