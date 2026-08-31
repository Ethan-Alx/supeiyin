import assert from "node:assert/strict";
import test from "node:test";

import {
  checkDesktopUpdate,
  downloadInstallAndRelaunch,
  executeDesktopUpdateTransaction,
  type DesktopUpdateTransaction,
} from "../../src/updater.ts";

test("browser preview reports updater as unsupported without contacting a release server", async () => {
  const result = await checkDesktopUpdate();

  assert.deepEqual(result, {
    supported: false,
    available: false,
    reason: "浏览器预览不支持自动更新",
  });
});

test("browser preview cannot accidentally execute an updater install", async () => {
  await assert.rejects(
    downloadInstallAndRelaunch(() => undefined),
    /浏览器预览不支持自动更新/,
  );
});

function transaction(
  overrides: Partial<DesktopUpdateTransaction> = {},
): { adapter: DesktopUpdateTransaction; calls: string[] } {
  const calls: string[] = [];
  return {
    calls,
    adapter: {
      download: async (onEvent) => {
        calls.push("download");
        onEvent({ event: "Started", contentLength: 10 });
        onEvent({ event: "Progress", chunkLength: 10 });
        onEvent({ event: "Finished" });
      },
      prepareLocalService: async () => {
        calls.push("prepare");
      },
      install: async () => {
        calls.push("install");
      },
      restartLocalService: async () => {
        calls.push("restart");
      },
      relaunch: async () => {
        calls.push("relaunch");
      },
      ...overrides,
    },
  };
}

test("signed update downloads before stopping the local service and then relaunches", async () => {
  const { adapter, calls } = transaction();

  await executeDesktopUpdateTransaction(adapter, () => undefined);

  assert.deepEqual(calls, ["download", "prepare", "install", "relaunch"]);
});

test("failed updater install restores the current sidecar and does not relaunch", async () => {
  const { adapter, calls } = transaction({
    install: async () => {
      calls.push("install");
      throw new Error("installer rejected");
    },
  });

  await assert.rejects(
    executeDesktopUpdateTransaction(adapter, () => undefined),
    /installer rejected/,
  );

  assert.deepEqual(calls, ["download", "prepare", "install", "restart"]);
});

test("failed sidecar preparation attempts recovery before reporting update failure", async () => {
  const { adapter, calls } = transaction({
    prepareLocalService: async () => {
      calls.push("prepare");
      throw new Error("shutdown timeout");
    },
  });

  await assert.rejects(
    executeDesktopUpdateTransaction(adapter, () => undefined),
    /shutdown timeout/,
  );

  assert.deepEqual(calls, ["download", "prepare", "restart"]);
});

test("failed download leaves the running local service untouched", async () => {
  const { adapter, calls } = transaction({
    download: async () => {
      calls.push("download");
      throw new Error("network interrupted");
    },
  });

  await assert.rejects(
    executeDesktopUpdateTransaction(adapter, () => undefined),
    /network interrupted/,
  );

  assert.deepEqual(calls, ["download"]);
});
