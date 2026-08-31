import { expect, test } from "@playwright/test";


test("job submission is visible immediately and duplicate clicks create one job", async ({
  page
}) => {
  let createRequests = 0;
  let submittedJob: unknown;
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {
      apiBaseUrl: "http://submission.test",
      sessionToken: "submission-token"
    };
  });
  await page.route("http://submission.test/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const fulfill = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body)
      });

    if (url.pathname === "/accounts") {
      await fulfill([
        {
          id: "account-local",
          display_name: "提交测试账号",
          region: "southeastasia",
          enabled: true,
          created_at: "2026-07-29T00:00:00Z"
        }
      ]);
      return;
    }
    if (url.pathname === "/jobs" && request.method() === "POST") {
      createRequests += 1;
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      const createdJob = {
          id: "job-submitted-once",
          display_name: "粘贴文稿",
          mode: "batch",
          language: "zh-CN",
          account_id: "account-local",
          region: "southeastasia",
          voice: {
            short_name: "zh-CN-XiaoxiaoNeural",
            output_format: "audio-24khz-160kbitrate-mono-mp3",
            rate: 1,
            pitch_hz: 0,
            volume: 1,
            style: "default",
            style_degree: 1
          },
          input_path: "[粘贴文稿]",
          output_dir: "D:\\速配音输出",
          status: "queued",
          input_characters: 13,
          total_chunks: 0,
          completed_chunks: 0,
          failed_chunks: 0,
          created_at: "2026-07-29T00:00:00Z",
          updated_at: "2026-07-29T00:00:00Z"
      };
      submittedJob = createdJob;
      await fulfill(createdJob, 201);
      return;
    }
    if (url.pathname === "/jobs/job-submitted-once") {
      await fulfill(submittedJob ?? {});
      return;
    }
    if (url.pathname === "/jobs/preflight") {
      await fulfill({
        language: "zh-CN",
        raw_text_characters: 13,
        cleaned_text: "这是一次可观察的提交测试。",
        cleaned_text_characters: 13,
        estimated_billable_characters: 26,
        estimated_savings: 0,
        cleaned: false,
        source_qa_warnings: []
      });
      return;
    }
    if (url.pathname === "/jobs-page") {
      await fulfill({ items: [], total: 0, page: 1, page_size: 80, total_pages: 0 });
      return;
    }
    if (url.pathname === "/diagnostics/support") {
      await fulfill({});
      return;
    }
    if (url.pathname.endsWith("/voices")) {
      await fulfill([
        {
          short_name: "zh-CN-XiaoxiaoNeural",
          locale: "zh-CN",
          gender: "Female",
          local_name: "晓晓",
          voice_type: "Neural",
          sample_rate_hertz: 24000,
          styles: ["default"]
        }
      ]);
      return;
    }
    if (url.pathname === "/accounts/account-local") {
      await fulfill({
        id: "account-local",
        display_name: "提交测试账号",
        region: "southeastasia",
        enabled: true,
        usage: {},
        health: { status: "ok" },
        recent_usage: []
      });
      return;
    }
    if (url.pathname.endsWith("/usage-ledger")) {
      await fulfill({ items: [], total: 0, page: 1, page_size: 50, total_pages: 0 });
      return;
    }
    await fulfill({});
  });

  await page.goto("/");
  await expect(page.getByLabel("Azure 账号")).toHaveValue("account-local");
  await page.getByText("直接粘贴文稿（可选）").click();
  await page
    .getByPlaceholder("可直接粘贴完整原文。这里有内容时优先使用粘贴文稿，不读取上方文件。")
    .fill("这是一次可观察的提交测试。");

  const submit = page.getByRole("button", { name: "开始合成" });
  await submit.click();

  await expect(page.getByRole("button", { name: "正在提交…" })).toBeDisabled({
    timeout: 300
  });
  await expect(page.locator(".statusbar")).toContainText("正在提交任务", {
    timeout: 300
  });
  await page.getByRole("button", { name: "正在提交…" }).dispatchEvent("click");
  await expect.poll(() => createRequests).toBe(1);
  await expect(page.locator(".statusbar")).toContainText("任务已提交：粘贴文稿", {
    timeout: 5_000
  });
  expect(createRequests).toBe(1);
});


test("a hung local create request is reconciled without a duplicate submission", async ({
  page
}) => {
  const requestIds: string[] = [];
  let createAttempts = 0;
  await page.addInitScript(() => {
    window.__SUPEIYIN_RUNTIME__ = {
      apiBaseUrl: "http://submission-timeout.test",
      sessionToken: "submission-token"
    };
    (
      window.__SUPEIYIN_RUNTIME__ as unknown as Record<string, unknown>
    ).requestTimeoutMs = 500;
  });
  await page.route("http://submission-timeout.test/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const fulfill = (body: unknown) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body)
      });

    if (url.pathname === "/jobs" && request.method() === "POST") {
      createAttempts += 1;
      requestIds.push(
        String(
          (request.postDataJSON() as { client_request_id?: string })
            .client_request_id ?? "",
        ),
      );
      if (createAttempts === 1) {
        await new Promise((resolve) => setTimeout(resolve, 2_000));
        await route.abort();
        return;
      }
      throw new Error("submission must not be repeated after an ambiguous timeout");
    }
    if (url.pathname === "/job-requests/lookup") {
      await fulfill({
        found: true,
        job: {
          id: "job-timeout-reconciled",
          display_name: "粘贴文稿",
          mode: "batch",
          language: "zh-CN",
          account_id: "account-local",
          region: "southeastasia",
          voice: {
            short_name: "zh-CN-XiaoxiaoNeural",
            output_format: "audio-24khz-160kbitrate-mono-mp3",
            rate: 1,
            pitch_hz: 0,
            volume: 1,
            style: "default",
            style_degree: 1
          },
          input_path: "[粘贴文稿]",
          output_dir: "D:\\速配音输出",
          status: "queued",
          total_chunks: 0,
          completed_chunks: 0,
          failed_chunks: 0,
          created_at: "2026-07-29T00:00:00Z",
          updated_at: "2026-07-29T00:00:00Z"
        }
      });
      return;
    }
    if (url.pathname === "/accounts") {
      await fulfill([
        {
          id: "account-local",
          display_name: "超时测试账号",
          region: "southeastasia",
          enabled: true
        }
      ]);
      return;
    }
    if (url.pathname === "/jobs-page") {
      await fulfill({ items: [], total: 0, page: 1, page_size: 80, total_pages: 0 });
      return;
    }
    if (url.pathname === "/jobs/job-timeout-reconciled") {
      await fulfill({
        id: "job-timeout-reconciled",
        display_name: "粘贴文稿",
        mode: "batch",
        language: "zh-CN",
        account_id: "account-local",
        region: "southeastasia",
        voice: {
          short_name: "zh-CN-XiaoxiaoNeural",
          output_format: "audio-24khz-160kbitrate-mono-mp3",
          rate: 1,
          pitch_hz: 0,
          volume: 1,
          style: "default",
          style_degree: 1
        },
        input_path: "[粘贴文稿]",
        output_dir: "D:\\速配音输出",
        status: "queued",
        total_chunks: 0,
        completed_chunks: 0,
        failed_chunks: 0,
        created_at: "2026-07-29T00:00:00Z",
        updated_at: "2026-07-29T00:00:00Z"
      });
      return;
    }
    if (url.pathname.startsWith("/jobs/job-timeout-reconciled/")) {
      await fulfill([]);
      return;
    }
    if (url.pathname === "/jobs/preflight") {
      await fulfill({
        language: "zh-CN",
        raw_text_characters: 8,
        cleaned_text: "测试提交超时。",
        cleaned_text_characters: 8,
        estimated_billable_characters: 16,
        estimated_savings: 0,
        cleaned: false,
        source_qa_warnings: []
      });
      return;
    }
    if (url.pathname === "/diagnostics/support") {
      await fulfill({});
      return;
    }
    if (url.pathname.endsWith("/voices")) {
      await fulfill([
        {
          short_name: "zh-CN-XiaoxiaoNeural",
          locale: "zh-CN",
          gender: "Female",
          local_name: "晓晓",
          voice_type: "Neural",
          sample_rate_hertz: 24000,
          styles: ["default"]
        }
      ]);
      return;
    }
    if (url.pathname === "/accounts/account-local") {
      await fulfill({
        id: "account-local",
        display_name: "超时测试账号",
        region: "southeastasia",
        enabled: true,
        usage: {},
        health: { status: "ok" },
        recent_usage: []
      });
      return;
    }
    if (url.pathname.endsWith("/usage-ledger")) {
      await fulfill({ items: [], total: 0, page: 1, page_size: 50, total_pages: 0 });
      return;
    }
    await fulfill({});
  });

  await page.goto("/");
  await expect(page.getByLabel("Azure 账号")).toHaveValue("account-local");
  await page.getByText("直接粘贴文稿（可选）").click();
  await page
    .getByPlaceholder("可直接粘贴完整原文。这里有内容时优先使用粘贴文稿，不读取上方文件。")
    .fill("测试提交超时。");
  await page.getByRole("button", { name: "开始合成" }).click();

  await expect(page.locator(".statusbar")).toContainText("任务已确认接收：粘贴文稿", {
    timeout: 2_000
  });
  await expect(page.getByRole("button", { name: "开始合成" })).toBeEnabled();
  expect(requestIds).toHaveLength(1);
  expect(requestIds[0]).toBeTruthy();
});
