import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

function loadBundledCss(entryPath: string): string {
  const raw = readFileSync(entryPath, "utf-8");
  const baseDir = join(entryPath, "..");
  return raw.replace(/@import\s+["']([^"']+)["'];/g, (_match, rel: string) =>
    readFileSync(join(baseDir, rel), "utf-8"),
  );
}

const css = loadBundledCss(join(process.cwd(), "src", "styles.css"));
const app = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf-8");
const taskCenter = readFileSync(
  join(process.cwd(), "src", "features", "tasks", "TaskCenter.tsx"),
  "utf-8",
);
const diagnosticsPage = readFileSync(
  join(process.cwd(), "src", "features", "diagnostics", "DiagnosticsPage.tsx"),
  "utf-8",
);
const settingsPage = readFileSync(
  join(process.cwd(), "src", "features", "settings", "SettingsPage.tsx"),
  "utf-8",
);
const workbenchPage = readFileSync(
  join(process.cwd(), "src", "features", "workbench", "WorkbenchPage.tsx"),
  "utf-8",
);
const tasksPage = readFileSync(
  join(process.cwd(), "src", "features", "tasks", "TasksPage.tsx"),
  "utf-8",
);

test("app delegates chrome and page composition to feature-owned components", () => {
  const appShell = readFileSync(
    join(process.cwd(), "src", "components", "AppShell.tsx"),
    "utf-8",
  );
  assert.match(app, /<AppShell/);
  assert.match(app, /<WorkbenchPage/);
  assert.match(app, /<TasksPage/);
  assert.doesNotMatch(app, /<aside className="sidebar">/);
  assert.doesNotMatch(app, /className=\{`workbench-main-split/);
  assert.match(appShell, /aria-label="主导航"/);
  assert.match(
    workbenchPage,
    /storageKey="supeiyin\.workbench\.mainSplit\.v1"/,
  );
  assert.match(tasksPage, /storageKey="supeiyin\.tasks\.detailSplit\.v1"/);
});

test("task page layout keeps useful columns dense and detail panel non-scrolling horizontally", () => {
  assert.match(css, /table\s*{[^}]*table-layout:\s*fixed;/s);
  assert.match(
    css,
    /\.tasks-panel:not\(\.compact\)\s+\.col-name\s*{[^}]*width:\s*32%;/s,
  );
  assert.match(
    css,
    /\.tasks-panel:not\(\.compact\)\s+\.col-progress\s*{[^}]*width:\s*22%;/s,
  );
  assert.match(
    css,
    /\.page-grid:not\(\.detail-closed\)\s+\.tasks-panel:not\(\.compact\)\s+\.col-voice\s*{[^}]*display:\s*none;/s,
  );
  assert.match(
    css,
    /\.page-grid:not\(\.detail-closed\)\s+\.tasks-panel:not\(\.compact\)\s+\.col-actions\s*{[^}]*width:\s*92px;/s,
  );
  assert.match(
    css,
    /\.page-grid:not\(\.detail-closed\)\s+\.tasks-panel:not\(\.compact\)\s+\.row-actions\s*>\s*button\s*{[^}]*font-size:\s*0;/s,
  );
  assert.match(css, /\.detail-panel\s*{[^}]*min-width:\s*0;/s);
  assert.match(css, /\.detail-title-actions\s*{[^}]*flex-wrap:\s*wrap;/s);
});

test("workbench layout prioritizes the core task form over secondary preflight cards", () => {
  assert.match(
    css,
    /\.workbench-content\s*{[^}]*display:\s*flex;[^}]*flex-direction:\s*column;[^}]*overflow-y:\s*auto;/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.task-panel\s*{[^}]*display:\s*block;[^}]*max-height:\s*min\(620px,\s*calc\(100vh - 170px\)\);[^}]*overflow:\s*auto;/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.form-grid\s*{[^}]*overflow:\s*visible;/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.action-row\s*{[^}]*position:\s*sticky;[^}]*bottom:\s*-12px;/s,
  );
  assert.doesNotMatch(
    css,
    /\.workbench-content\s+\.task-panel\s*{[^}]*grid-template-rows:\s*auto minmax\(0,\s*1fr\) auto auto;/s,
  );
  assert.match(
    css,
    /\.preflight-grid\s*{[^}]*grid-template-columns:\s*repeat\(auto-fit,\s*minmax\(140px,\s*1fr\)\);/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.content-grid\s*{[^}]*grid-template-areas:\s*"main"\s*"tasks";/s,
  );
  assert.match(
    workbenchPage,
    /<SplitPane[\s\S]*className=\{`workbench-main-split/,
  );
  assert.match(
    workbenchPage,
    /storageKey="supeiyin\.workbench\.mainSplit\.v1"/,
  );
  assert.match(css, /\.workbench-main-split\s*{[^}]*grid-area:\s*main;/s);
  assert.match(
    css,
    /@media\s*\(max-width:\s*1400px\)\s*{[\s\S]*?\.workbench-content\s+\.content-grid\s*{[^}]*grid-template-areas:\s*"main"\s*"tasks";/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.tasks-panel\s*{[^}]*grid-area:\s*tasks;/s,
  );
  assert.match(
    css,
    /@media\s*\(max-width:\s*1400px\)\s*{[\s\S]*?\.workbench-content\s+\.form-grid\s*{[^}]*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\);/s,
  );
  assert.match(
    css,
    /\.workbench-content\s+\.tasks-panel\s*{[\s\S]*?flex-basis:\s*190px;[\s\S]*?min-height:\s*180px;/s,
  );
  assert.match(
    workbenchPage,
    /defaultPrimaryPercent=\{74\}/,
  );
  assert.match(
    css,
    /@media\s*\(max-width:\s*1400px\)\s*{[\s\S]*?\.workbench-content\s+\.preflight-summary\s*{[^}]*display:\s*none;/s,
  );
});

test("task detail keeps copy diagnostics in a sticky toolbar", () => {
  assert.match(app, /onCopyDetails=\{copyJobDiagnostics\}/);
  assert.match(tasksPage, /onCopyDetails=\{onCopyDetails\}/);
  assert.match(
    taskCenter,
    /<button className="ghost-button" onClick=\{\(\) => void onCopyDetails\(job\)\} type="button">\s*复制详情\s*<\/button>/s,
  );
  assert.match(
    css,
    /\.detail-panel\s+\.panel-title-row\s*{[^}]*position:\s*sticky;[^}]*top:\s*0;/s,
  );
  assert.match(css, /\.detail-title-actions\s*{[^}]*flex:\s*0 0 auto;/s);
});

test("task page uses an accessible resizable split pane for list and detail", () => {
  const splitPane = readFileSync(
    join(process.cwd(), "src", "components", "SplitPane.tsx"),
    "utf-8",
  );
  assert.match(
    tasksPage,
    /<SplitPane[\s\S]*className="page-grid task-split-pane"/,
  );
  assert.match(tasksPage, /storageKey="supeiyin\.tasks\.detailSplit\.v1"/);
  assert.match(splitPane, /role="separator"/);
  assert.match(splitPane, /aria-valuenow=\{Math\.round\(primaryPercent\)\}/);
  assert.match(splitPane, /window\.localStorage\.setItem\(storageKey/);
  assert.match(css, /\.split-pane-separator\s*{[^}]*cursor:\s*col-resize;/s);
  assert.match(
    css,
    /@media\s*\(max-width:\s*980px\)\s*{[\s\S]*?\.split-pane\.page-grid\s*{[^}]*display:\s*block !important;[\s\S]*?\.task-split-pane\s+\.split-pane-secondary\s*{[^}]*position:\s*fixed;/s,
  );
});

test("task lists include search and status filters before rendering history", () => {
  assert.match(taskCenter, /selectVisibleJobs\(jobs,\s*{/s);
  assert.match(taskCenter, /placeholder="搜索任务名、音色、状态"/);
  assert.match(
    taskCenter,
    /<option value="needs_repair">仅字幕待修复<\/option>/,
  );
  assert.match(
    css,
    /\.task-list-controls\s*{[^}]*grid-template-columns:\s*minmax\(180px,\s*1fr\)\s*150px\s*auto;/s,
  );
});

test("voice center virtualizes the large Azure catalog instead of mounting every row", () => {
  const voicesPage = readFileSync(
    join(process.cwd(), "src", "features", "voices", "VoicesPage.tsx"),
    "utf-8",
  );
  const virtualList = readFileSync(
    join(process.cwd(), "src", "components", "VirtualList.tsx"),
    "utf-8",
  );
  assert.match(voicesPage, /<VirtualList/);
  assert.doesNotMatch(voicesPage, /filteredVoices\.map/);
  assert.match(virtualList, /overscan/);
  assert.match(virtualList, /ResizeObserver/);
  assert.match(virtualList, /aria-rowcount/);
});

test("diagnostics page exposes support details beyond simple counters", () => {
  const diagnosticsHook = readFileSync(
    join(process.cwd(), "src", "hooks", "useDiagnosticsActions.ts"),
    "utf-8",
  );
  const diagnosticsSource = `${app}\n${diagnosticsHook}`;
  assert.match(diagnosticsSource, /api\.supportDiagnostics\(\)/);
  assert.match(diagnosticsSource, /api\.supportBundle\(\)/);
  assert.match(diagnosticsPage, /<h2>本地服务<\/h2>/);
  assert.match(diagnosticsPage, /<h2>数据库<\/h2>/);
  assert.match(diagnosticsPage, /<h2>发布资源<\/h2>/);
  assert.match(diagnosticsPage, /生成诊断包/);
  assert.match(diagnosticsPage, /local_service/);
  assert.match(diagnosticsPage, /integrity_check/);
  assert.match(diagnosticsPage, /free_bytes/);
  assert.match(diagnosticsPage, /resource_manifest/);
  assert.match(diagnosticsPage, /安全清理缓存/);
  assert.match(diagnosticsPage, /刷新当前账号音色/);
  assert.match(
    css,
    /\.support-grid\s*{[^}]*grid-template-columns:\s*repeat\(auto-fit,\s*minmax\(320px,\s*1fr\)\);/s,
  );
});

test("settings page stores real local preferences instead of static cards", () => {
  assert.match(app, /readUserPreferences/);
  assert.match(app, /writeUserPreferences/);
  assert.match(app, /Math\.round\(preferences\.pollIntervalSeconds \* 1000\)/);
  assert.match(app, /preferences\.notificationsEnabled/);
  assert.match(settingsPage, /任务刷新间隔/);
  assert.match(settingsPage, /任务完成时允许系统通知/);
  assert.match(settingsPage, /进入任务页时默认展开任务详情/);
  assert.match(
    css,
    /\.settings-grid\s*{[^}]*grid-template-columns:\s*minmax\(320px,\s*1\.2fr\)\s*minmax\(300px,\s*1fr\);/s,
  );
});
