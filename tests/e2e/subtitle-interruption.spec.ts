import { expect, test } from "@playwright/test";

for (const viewport of [{width:1366,height:768},{width:1200,height:800},{width:1080,height:720}]) {
  test(`cancelled subtitle never claims publication at ${viewport.width}`, async ({page}) => {
    await page.setViewportSize(viewport);
    const job = {
      id:"interrupted-subtitle",display_name:"排队中断验证",revision:430,
      mode:"rest",language:"en-US",account_id:"local-subtitle",region:"local",
      voice:{short_name:"local-subtitle-only",output_format:"audio-24khz-160kbitrate-mono-mp3",rate:1,pitch_hz:0,volume:1,style:"default",style_degree:1},
      input_path:"source.txt",output_dir:"output",merged_path:"audio.mp3",srt_path:null,
      status:"completed",subtitle_status:"needs_repair",total_chunks:1,completed_chunks:1,failed_chunks:0,input_characters:37606,
      created_at:"2026-09-12T00:00:00Z",updated_at:"2026-09-12T00:30:00Z",
      audio_artifact:{status:"completed",duration_ms:2422800},
      subtitle_artifact:{status:"needs_repair",srt_path:null},
      queue:{queue_reason:"accepted",queue_since:"2026-09-12T00:00:00Z",current_stage:"accepted"},
      subtitle_quality:{quality_level:"cancelled",alignment_progress:{stage:"waiting_subtitle_slot",progress_percent:39}},
      error_code:"SUBTITLE_CANCELLED",error_message:"Subtitle generation was cancelled by the user."
    };
    await page.addInitScript(() => {window.__SUPEIYIN_RUNTIME__={apiBaseUrl:"http://interruption.test",sessionToken:"test"};});
    await page.route("http://interruption.test/**", async route => {
      const path=new URL(route.request().url()).pathname;
      let body:unknown={};
      if(path==="/accounts") body=[];
      if(path==="/jobs-page") body={items:[job],total:1,page:1,page_size:80,total_pages:1};
      if(path==="/jobs/interrupted-subtitle") body={...job,chunk_summaries:[]};
      if(path.endsWith("/timing-candidates")||path.endsWith("/stage-events")) body={items:[]};
      await route.fulfill({contentType:"application/json",body:JSON.stringify(body)});
    });
    await page.goto("/");
    await page.getByRole("button",{name:"任务",exact:true}).click();
    await page.getByRole("cell",{name:"排队中断验证",exact:true}).click();
    await page.getByText("高级诊断", { exact: true }).click();
    const detail=page.locator(".detail-panel");
    await expect(detail.getByText("可发布",{exact:true})).toHaveCount(0);
    await expect(detail.getByText("等待字幕资源",{exact:true})).toHaveCount(0);
    await expect(detail.getByText("字幕已取消 · 已退出队列",{exact:true})).toBeVisible();
    await expect(detail.getByText("字幕已取消（保留最后进度）",{exact:true})).toBeVisible();
    await expect(page.getByText("39%",{exact:true})).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width+1);
    await page.screenshot({path:`output/playwright/subtitle-interruption-${viewport.width}.png`,fullPage:true});
  });
}
