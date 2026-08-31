import assert from "node:assert/strict";
import test from "node:test";

import {
  supportedSubtitleLanguages,
  subtitleLanguageOptions,
} from "../../src/languages.ts";

test("synthesis and subtitle-only forms expose the same six supported subtitle languages", () => {
  assert.deepEqual(
    subtitleLanguageOptions.map((option) => option.value),
    ["zh-CN", "en-US", "es-MX", "de-DE", "ja-JP", "ko-KR"],
  );
  assert.deepEqual(
    supportedSubtitleLanguages,
    ["zh-CN", "en-US", "es-MX", "de-DE", "ja-JP", "ko-KR"],
  );
  assert.equal(
    subtitleLanguageOptions.find((option) => option.value === "de-DE")?.label,
    "德语（德国）",
  );
});
