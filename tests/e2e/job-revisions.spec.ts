import { expect, test } from "@playwright/test";

for (const failedEvidence of ["none", "stage-events", "timing-candidates"] as const) {
test(`switching tasks isolates evidence with ${failedEvidence} unavailable`, async ({ page }) => {
  let releaseNext!: () => void;
  const nextGate = new Promise<void>((resolve) => { releaseNext = resolve; });
  let nextRequested = false;
  const base = {
    revision: 20, mode: "rest", language: "en-US", account_id: "local-subtitle", region: "local",
    voice: { short_name: "local-subtitle-only", output_format: "audio-24khz-160kbitrate-mono-mp3", rate: 1, pitch_hz: 0, volume: 1, style: "default", style_degree: 1 },
    input_path: "source.txt", output_dir: "output", status: "completed", total_chunks: 1,
    completed_chunks: 1, failed_chunks: 0, input_characters: 12, subtitle_status: "needs_repair",
    created_at: "2026-09-07T00:00:00Z", updated_at: "2026-09-07T00:00:20Z",
  };
  const jobs = [{ ...base, id: "first", display_name: "第一份稿件" },
    { ...base, id: "second", display_name: "第二份稿件" }];
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl: "http://evidence.test", sessionToken: "test" };
  });
  await page.route("http://evidence.test/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/accounts") body = [];
    if (path === "/jobs-page") body = { items: jobs, total: 2, page: 1, page_size: 80, total_pages: 1 };
    const id = path.split("/")[2];
    if (path === `/jobs/${id}`) body = { ...jobs.find((job) => job.id === id), chunk_summaries: [] };
    if (path.endsWith("/timing-candidates") || path.endsWith("/stage-events")) {
      if (id === "second") {
        nextRequested = true;
        await nextGate;
        if (path.endsWith(`/${failedEvidence}`)) {
          await route.fulfill({ status: 500, contentType: "application/json",
            body: JSON.stringify({ detail: "isolated evidence read failure" }) });
          return;
        }
      }
      body = path.endsWith("/timing-candidates") ? { items: [{
        id: `${id}-candidate`, job_id: id, provider: `${id}-candidate-provider`, scope: "job",
        anchor_count: 20, max_anchor_chars: 5, max_anchor_seconds: 1, quality: {},
      }] } : { items: [{
        id: `${id}-attempt`, job_id: id, stage: "align", attempt: 1, status: "failed",
        provider: `${id}-stage-provider`, safe_details: {}, error_message: `${id}-stage-failure`,
      }] };
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "任务", exact: true }).click();
  await page.getByRole("cell", { name: "第一份稿件", exact: true }).click();
  await page.getByText("高级诊断", { exact: true }).click();
  await expect(page.getByText("first-stage-failure", { exact: true })).toBeVisible();
  await expect(page.getByText(/first-candidate-provider/)).toBeVisible();
  try {
    await page.getByRole("cell", { name: "第二份稿件", exact: true }).click();
    await expect.poll(() => nextRequested).toBe(true);
    await expect(page.getByText("first-stage-failure", { exact: true })).toHaveCount(0);
    await expect(page.getByText(/first-candidate-provider/)).toHaveCount(0);
  } finally {
    releaseNext();
  }
  if (failedEvidence !== "stage-events") {
    await expect(page.getByText("second-stage-failure", { exact: true })).toBeVisible();
  } else {
    await expect(page.getByText("阶段记录读取失败，请刷新重试", { exact: true })).toBeVisible();
  }
  if (failedEvidence !== "timing-candidates") {
    await expect(page.getByText(/second-candidate-provider/)).toBeVisible();
  } else {
    await expect(page.getByText("时间候选读取失败，请刷新重试", { exact: true })).toBeVisible();
  }
});
}

test("same-revision summaries preserve full quality but explicit null clears it", async ({ page }) => {
  let holdDetails = false;
  let clearQuality = false;
  let listCalls = 0;
  let releaseDetail!: () => void;
  const detailGate = new Promise<void>((resolve) => { releaseDetail = resolve; });
  const candidates = Array.from({ length: 5 }, (_, index) => ({
    provider: `candidate-${index + 1}`, level: "trusted", anchor_count: 20, reasons: [],
  }));
  const warnings = ["warning-one", "warning-two", "warning-three", "warning-four", "warning-five", "full-detail-warning-six"];
  const job = {
    id: "complete-detail", display_name: "完整详情任务", revision: 20, mode: "rest", language: "en-US",
    account_id: "local-subtitle", region: "local",
    voice: { short_name: "local-subtitle-only", output_format: "audio-24khz-160kbitrate-mono-mp3", rate: 1, pitch_hz: 0, volume: 1, style: "default", style_degree: 1 },
    input_path: "source.txt", output_dir: "output", status: "completed", total_chunks: 1,
    completed_chunks: 1, failed_chunks: 0, input_characters: 12, subtitle_status: "completed",
    created_at: "2026-09-07T00:00:00Z", updated_at: "2026-09-07T00:00:20Z",
  };
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl: "http://quality.test", sessionToken: "test" };
  });
  await page.route("http://quality.test/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/accounts") body = [];
    if (path === "/jobs-page") {
      listCalls += 1;
      body = { items: [{ ...job, subtitle_quality: clearQuality ? null : {
        source_coverage: 1, timing_candidates: candidates.slice(0, 3), warnings: warnings.slice(0, 5),
      } }], total: 1, page: 1, page_size: 80, total_pages: 1 };
    }
    if (path === "/jobs/complete-detail") {
      if (holdDetails) await detailGate;
      body = { ...job, chunk_summaries: [], subtitle_quality: clearQuality ? null : {
        source_coverage: 1, timing_candidates: candidates, warnings,
      } };
    }
    if (path.endsWith("/timing-candidates") || path.endsWith("/stage-events")) body = { items: [] };
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "任务", exact: true }).click();
  await page.getByRole("cell", { name: "完整详情任务", exact: true }).click();
  await page.getByText("高级诊断", { exact: true }).click();
  await expect(page.getByText(/candidate-5/)).toBeVisible();
  await expect(page.getByText(/full-detail-warning-six/)).toBeVisible();
  holdDetails = true;
  try {
    const before = listCalls;
    await page.getByRole("button", { name: "刷新", exact: true }).first().click();
    await expect.poll(() => listCalls).toBeGreaterThan(before);
    await page.waitForTimeout(150);
    await expect(page.getByText(/candidate-5/)).toBeVisible();
    await expect(page.getByText(/full-detail-warning-six/)).toBeVisible();
    clearQuality = true;
    await page.getByRole("button", { name: "刷新", exact: true }).first().click();
    await expect(page.getByText(/candidate-5/)).toHaveCount(0);
    await expect(page.getByText(/full-detail-warning-six/)).toHaveCount(0);
  } finally {
    releaseDetail();
  }
});

for (const staleSource of ["detail", "summary"] as const) {
  test(`late ${staleSource} cannot replace a newer task revision`, async ({ page }) => {
    let releaseDetail!: () => void;
    const detailGate = new Promise<void>((resolve) => { releaseDetail = resolve; });
    let listCalls = 0;
    let detailReturned = 0;
    const current = {
      id: "job-revision", display_name: "当前任务版本", revision: 20,
      mode: "rest", language: "en-US", account_id: "local-subtitle", region: "local",
      voice: { short_name: "local-subtitle-only", output_format: "audio-24khz-160kbitrate-mono-mp3", rate: 1, pitch_hz: 0, volume: 1, style: "default", style_degree: 1 },
      input_path: "source.txt", output_dir: "output", status: "completed", total_chunks: 1,
      completed_chunks: 1, failed_chunks: 0, input_characters: 12,
      subtitle_status: "completed", created_at: "2026-09-07T00:00:00Z", updated_at: "2026-09-07T00:00:20Z",
    };
    const old = { ...current, revision: 19, display_name: "过期任务版本", updated_at: "2026-09-07T00:00:19Z" };
    await page.addInitScript(() => {
      window.__SUPEIYIN_RUNTIME__ = { apiBaseUrl: "http://revisions.test", sessionToken: "test" };
    });
    await page.route("http://revisions.test/**", async (route) => {
      const path = new URL(route.request().url()).pathname;
      let body: unknown = {};
      if (path === "/accounts") body = [];
      if (path === "/jobs-page") {
        listCalls += 1;
        body = { items: [staleSource === "summary" && listCalls > 1 ? old : current], total: 1, page: 1, page_size: 80, total_pages: 1 };
      }
      if (path === "/jobs/job-revision") {
        await detailGate;
        body = { ...(staleSource === "detail" || listCalls > 1 ? old : current), chunk_summaries: [], subtitle_quality: { source_coverage: 1 } };
        detailReturned += 1;
      }
      if (path.endsWith("/timing-candidates") || path.endsWith("/stage-events")) body = { items: [] };
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto("/");
    await page.getByRole("button", { name: "全部任务", exact: true }).click();
    const currentCell = page.getByRole("cell", { name: "当前任务版本", exact: true });
    await expect(currentCell).toBeVisible();
    releaseDetail();
    await expect.poll(() => detailReturned).toBeGreaterThan(0);
    if (staleSource === "summary") {
      await page.getByRole("button", { name: "刷新", exact: true }).first().click();
      await expect.poll(() => listCalls).toBeGreaterThan(1);
    }
    // Allow the deliberately late network response to reach React before the assertion.
    await page.waitForTimeout(200);
    await expect(currentCell).toBeVisible();
    await expect(page.getByRole("cell", { name: "过期任务版本", exact: true })).toHaveCount(0);
  });
}
