import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  applySubtitleDrop,
  applySynthesisDrop,
  classifyDroppedPath,
  decideFileDrop,
  desktopFileDropHelpText,
} from "../../src/fileDrop.ts";

test("drop classifier handles supported extensions case-insensitively", () => {
  assert.equal(classifyDroppedPath("C:\\稿件\\故事.DOCX").kind, "manuscript");
  assert.equal(classifyDroppedPath("C:\\音频\\日本語.FLAC").kind, "audio");
  assert.equal(classifyDroppedPath("C:\\其他\\archive.zip").kind, "bundle");
});

test("subtitle ZIP drop selects bundle mode without retaining another manuscript", () => {
  const decision = decideFileDrop("subtitle", ["D:\\results (19).ZIP"]);
  assert.deepEqual(decision, { kind: "accept", assignments: { "subtitle-bundle": "D:\\results (19).ZIP" } });
  if (decision.kind !== "accept") return;
  const current = { audioPath: "old.mp3", inputPath: "old.txt", inputText: "old source",
    displayName: "old", importMode: "audio", bundlePath: "", bundleEntryId: "",
    language: "en-US", outputDir: "D:\\output" };
  const next = applySubtitleDrop(current, decision.assignments);
  assert.equal(next.importMode, "bundle");
  assert.equal(next.bundlePath, "D:\\results (19).ZIP");
  assert.equal(next.inputText, "");
  assert.equal(next.inputPath, "");
  assert.equal(next.outputDir, current.outputDir);
  assert.equal(decideFileDrop("subtitle", ["D:\\a.zip", "D:\\b.zip"]).kind, "reject");
});

test("synthesis accepts exactly one manuscript and rejects audio or multiple files", () => {
  assert.deepEqual(decideFileDrop("synthesis", ["D:\\稿件\\故事.md"]), {
    kind: "accept",
    assignments: { "synthesis-manuscript": "D:\\稿件\\故事.md" },
  });
  assert.equal(decideFileDrop("synthesis", ["D:\\audio.mp3"]).kind, "reject");
  assert.equal(
    decideFileDrop("synthesis", ["D:\\one.txt", "D:\\two.txt"]).kind,
    "reject",
  );
});

test("explicit subtitle zones reject the wrong type instead of silently rerouting", () => {
  assert.equal(
    decideFileDrop("subtitle", ["D:\\voice.wav"], "subtitle-manuscript").kind,
    "reject",
  );
  assert.deepEqual(
    decideFileDrop("subtitle", ["D:\\voice.wav"], "subtitle-audio"),
    {
      kind: "accept",
      assignments: { "subtitle-audio": "D:\\voice.wav" },
    },
  );
});

test("subtitle page routes one file by type and atomically accepts one audio plus one manuscript", () => {
  assert.deepEqual(decideFileDrop("subtitle", ["D:\\story.SSML"]), {
    kind: "accept",
    assignments: { "subtitle-manuscript": "D:\\story.SSML" },
  });
  assert.deepEqual(
    decideFileDrop("subtitle", ["D:\\原稿.docx", "D:\\音频.m4a"]),
    {
      kind: "accept",
      assignments: {
        "subtitle-audio": "D:\\音频.m4a",
        "subtitle-manuscript": "D:\\原稿.docx",
      },
    },
  );
  assert.equal(
    decideFileDrop("subtitle", ["D:\\a.wav", "D:\\b.mp3"]).kind,
    "reject",
  );
});

test("duplicate, unknown, empty and excessive drops are rejected without assignments", () => {
  const decisions = [
    decideFileDrop("subtitle", ["D:\\A.mp3", "d:/a.MP3"]),
    decideFileDrop("subtitle", ["D:\\unknown.bin"]),
    decideFileDrop("subtitle", []),
    decideFileDrop("subtitle", ["D:\\a.mp3", "D:\\b.txt", "D:\\c.txt"]),
  ];
  for (const decision of decisions) {
    assert.equal(decision.kind, "reject");
    assert.equal("assignments" in decision, false);
  }
});

test("synthesis drop replaces source name and text while preserving remembered parameters", () => {
  const current = {
    inputPath: "D:\\old.txt",
    inputText: "pasted text",
    displayName: "old",
    accountId: "account-1",
    voice: "en-US-KaiNeural",
    rate: 1.2,
    outputDir: "D:\\output",
  };
  const next = applySynthesisDrop(current, {
    "synthesis-manuscript": "D:\\新稿件\\新故事.docx",
  });
  assert.deepEqual(next, {
    ...current,
    inputPath: "D:\\新稿件\\新故事.docx",
    inputText: "",
    displayName: "新故事",
  });
});

test("subtitle pair updates once, clears pasted text and uses the audio task name", () => {
  const current = {
    audioPath: "",
    inputPath: "",
    inputText: "old pasted manuscript",
    displayName: "",
    language: "ja-JP",
    outputDir: "D:\\output",
  };
  const next = applySubtitleDrop(current, {
    "subtitle-manuscript": "D:\\字幕\\原稿.docx",
    "subtitle-audio": "D:\\字幕\\完成音频.mp3",
  });
  assert.deepEqual(next, {
    ...current,
    audioPath: "D:\\字幕\\完成音频.mp3",
    inputPath: "D:\\字幕\\原稿.docx",
    inputText: "",
    displayName: "完成音频",
  });
});

test("manuscript-only subtitle drop keeps an existing task name", () => {
  const current = {
    audioPath: "D:\\audio.wav",
    inputPath: "",
    inputText: "",
    displayName: "自定义名称",
  };
  const next = applySubtitleDrop(current, {
    "subtitle-manuscript": "D:\\稿件\\story.txt",
  });
  assert.equal(next.displayName, "自定义名称");
  assert.equal(next.inputPath, "D:\\稿件\\story.txt");
});

test("subtitle bundle drop zone rejects audio files instead of accepting mp3", () => {
  const rejected = decideFileDrop("subtitle", ["D:\\audio\\voice.mp3"], "subtitle-bundle");
  assert.equal(rejected.kind, "reject");
  assert.match(rejected.message, /配音结果 ZIP/);
  const accepted = decideFileDrop("subtitle", ["D:\\batch\\result.zip"], "subtitle-bundle");
  assert.equal(accepted.kind, "accept");
  assert.deepEqual(accepted.assignments, { "subtitle-bundle": "D:\\batch\\result.zip" });
});

test("desktop app owns exactly one drop subscription and always returns its cleanup", () => {
  const appSource = readFileSync(new URL("../../src/App.tsx", import.meta.url), "utf8");
  const subscriptionCalls = appSource.match(/subscribeDesktopFileDrops\s*\(/g) ?? [];
  assert.equal(subscriptionCalls.length, 1);
  assert.match(appSource, /return\s*\(\)\s*=>\s*\{/);
  assert.match(appSource, /unlisten\?\.\(\)/);
  assert.match(appSource, /if\s*\(disposed\)\s*cleanup\(\)/);
  const routerSource = readFileSync(new URL("../../src/fileDrop.ts", import.meta.url), "utf8");
  assert.match(routerSource, /eventQueue\s*=\s*eventQueue\s*\.then/);
});

test("browser preview explicitly directs users to the Browse fallback", () => {
  assert.equal(
    desktopFileDropHelpText(),
    "桌面版支持拖放；浏览器预览请使用浏览按钮。",
  );
});
