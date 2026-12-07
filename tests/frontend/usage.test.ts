import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

import {
  cleanRedundantWhitespace,
  formatAccountUsageWarning,
} from "../../src/usage.ts";

test("frontend safe whitespace cleaning preserves single word boundaries", () => {
  assert.equal(
    cleanRedundantWhitespace("  Hello     world\tagain\r\n\r\n\r\n中文　　段落  "),
    "Hello world again\n\n中文段落"
  );
});

test("frontend safe whitespace cleaning removes CJK spacing without joining latin", () => {
  assert.equal(
    cleanRedundantWhitespace("他 走 进 Azure Speech 控制台。\n她 说 Hello   world，再看 2026 年 计划。"),
    "他走进 Azure Speech 控制台。\n她说 Hello world，再看 2026 年计划。"
  );
});

test("frontend safe whitespace cleaning preserves Korean word spacing", () => {
  assert.equal(
    cleanRedundantWhitespace(
      "  박씨   집안의\t시아버지는 여러 해 동안 시어머니를 때리고 욕했다.\n\n\n그는   Azure Speech 테스트를 확인했다.  "
    ),
    "박씨 집안의 시아버지는 여러 해 동안 시어머니를 때리고 욕했다.\n\n그는 Azure Speech 테스트를 확인했다."
  );
});


test("frontend does not implement a second billable-character algorithm", () => {
  const usageSource = readFileSync(join(process.cwd(), "src", "usage.ts"), "utf-8");
  const appSource = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf-8");

  assert.doesNotMatch(usageSource, /estimateBillableCharacters/);
  assert.doesNotMatch(appSource, /preflightEstimate/);
  assert.match(appSource, /api[\s\S]*?\.jobPreflight/);
});

test("account usage warning maps quota thresholds to user-facing tones", () => {
  assert.equal(formatAccountUsageWarning(1_200_000).tone, "ok");
  assert.equal(formatAccountUsageWarning(1_600_000).tone, "warning");
  assert.equal(formatAccountUsageWarning(1_900_000).tone, "danger");
});

test("account usage UI exposes adjustments, manual periods, and ledger pagination", () => {
  const apiSource = readFileSync(join(process.cwd(), "src", "api.ts"), "utf-8");
  const appSource = readFileSync(join(process.cwd(), "src", "App.tsx"), "utf-8");
  const accountsPage = readFileSync(
    join(process.cwd(), "src", "features", "accounts", "AccountsPage.tsx"),
    "utf-8",
  );
  const stylesEntry = join(process.cwd(), "src", "styles.css");
  const stylesSource = readFileSync(stylesEntry, "utf-8").replace(
    /@import\s+["']([^"']+)["'];/g,
    (_match, rel: string) => readFileSync(join(stylesEntry, "..", rel), "utf-8"),
  );

  assert.match(apiSource, /createUsageAdjustment:/);
  assert.match(apiSource, /resetQuotaPeriod:/);
  assert.match(appSource, /createUsageAdjustment/);
  assert.match(appSource, /resetQuotaPeriod/);
  assert.match(accountsPage, /人工校准/);
  assert.match(accountsPage, /开启新账期/);
  assert.match(accountsPage, /上一页/);
  assert.match(accountsPage, /下一页/);
  assert.match(stylesSource, /\.account-list-card[\s\S]*?min-width:\s*0/);
  assert.match(stylesSource, /\.account-key-card dd[\s\S]*?overflow-wrap:\s*anywhere/);
  assert.match(stylesSource, /@media \(max-width:\s*1180px\)[\s\S]*?\.account-detail-grid[\s\S]*?grid-template-columns:\s*minmax\(0,\s*1fr\)/);
});
