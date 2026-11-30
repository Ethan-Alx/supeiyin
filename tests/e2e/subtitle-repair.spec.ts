import { expect, test } from "@playwright/test";

for (const viewport of [{width:1366,height:768},{width:1200,height:800},{width:1080,height:720}]) {
  test(`one repair button executes without algorithm questions ${viewport.width}`, async ({page}) => {
    await page.setViewportSize(viewport);
    let repaired = 0;
    let plans = 0;
    let dialogs = 0;
    page.on("dialog", async dialog => { dialogs++; await dialog.dismiss(); });
    const job = () => ({
      id:"repair-case",display_name:"失败字幕修复验证",revision:20+repaired,
      mode:"rest",language:"en-US",account_id:"local-subtitle",region:"local",
      voice:{short_name:"local-subtitle-only",output_format:"audio-24khz-160kbitrate-mono-mp3",rate:1,pitch_hz:0,volume:1,style:"default",style_degree:1},
      input_path:"source.txt",output_dir:"output",merged_path:"audio.mp3",status:repaired?"subtitling":"completed",
      total_chunks:1,completed_chunks:1,failed_chunks:0,input_characters:12,
      subtitle_status:repaired?"generating":"needs_repair",
      created_at:"2026-09-08T00:00:00Z",updated_at:`2026-09-08T00:00:${20+repaired}Z`,
      audio_artifact:{status:"completed",duration_ms:120000},
      subtitle_quality:{quality_level:"needs_repair",hard_issue_count:1},
    });
    await page.addInitScript(() => {window.__SUPEIYIN_RUNTIME__={apiBaseUrl:"http://repair.test",sessionToken:"test"};});
    await page.route("http://repair.test/**", async route => {
      const path = new URL(route.request().url()).pathname;
      let body:unknown={};
      if(path==="/accounts") body=[];
      if(path==="/jobs-page") body={items:[job()],total:1,page:1,page_size:80,total_pages:1};
      if(path==="/jobs/repair-case") body={...job(),chunk_summaries:[]};
      if(path.endsWith("/recovery-plan")) {plans++;body={executable:true,alignment_profile:"repair"};}
      if(path==="/jobs/repair-case/subtitles") {repaired++;body=job();expect(route.request().postDataJSON()).toEqual({});}
      if(path.endsWith("/timing-candidates")||path.endsWith("/stage-events")) body={items:[]};
      await route.fulfill({contentType:"application/json",body:JSON.stringify(body)});
    });
    await page.goto("/");
    await page.getByRole("button",{name:"任务",exact:true}).click();
    await page.getByRole("cell",{name:"失败字幕修复验证",exact:true}).click();
    await expect(page.getByText("高级修复",{exact:true})).toHaveCount(0);
    for(const label of ["重新本地对齐","仅重排版","重做异常窗口","清缓存后重建"]) {
      await expect(page.getByRole("button",{name:label,exact:true})).toHaveCount(0);
    }
    const repair=page.getByRole("button",{name:"修复字幕",exact:true});
    await expect(repair).toHaveCount(1);
    await repair.scrollIntoViewIfNeeded();
    await expect(repair).toBeInViewport({ratio:1});
    await page.screenshot({path:`output/playwright/one-repair-${viewport.width}.png`,fullPage:true});
    await repair.click();
    await expect.poll(()=>repaired).toBe(1);
    expect(plans).toBe(1);
    expect(dialogs).toBe(0);
  });
}
