export type DropSlot =
  | "synthesis-manuscript"
  | "subtitle-audio"
  | "subtitle-bundle"
  | "subtitle-manuscript";

export type DropPage = "synthesis" | "subtitle" | "unsupported";
export type DroppedPathKind = "manuscript" | "audio" | "bundle" | "unsupported";

export type DroppedPath = {
  path: string;
  kind: DroppedPathKind;
};

export type DropAssignments = Partial<Record<DropSlot, string>>;

export type DropDecision =
  | { kind: "accept"; assignments: DropAssignments }
  | { kind: "reject"; message: string };

export type DesktopFileDropDelivery = {
  page: DropPage;
  decision: DropDecision;
};

const MANUSCRIPT_EXTENSIONS = new Set([".txt", ".docx", ".ssml", ".md"]);
const AUDIO_EXTENSIONS = new Set([".mp3", ".wav", ".m4a", ".aac", ".flac"]);

function extensionOf(path: string): string {
  const fileName = path.replaceAll("\\", "/").split("/").at(-1) ?? "";
  const dot = fileName.lastIndexOf(".");
  return dot > 0 ? fileName.slice(dot).toLocaleLowerCase("en-US") : "";
}

export function classifyDroppedPath(path: string): DroppedPath {
  const extension = extensionOf(path);
  return {
    path,
    kind: MANUSCRIPT_EXTENSIONS.has(extension)
      ? "manuscript"
      : AUDIO_EXTENSIONS.has(extension)
        ? "audio"
        : extension === ".zip" ? "bundle"
        : "unsupported",
  };
}

function normalizedWindowsPath(path: string): string {
  return path.trim().replaceAll("/", "\\").toLocaleLowerCase("en-US");
}

function slotAccepts(slot: DropSlot, path: DroppedPath): boolean {
  if (slot === "subtitle-bundle") {
    return path.kind === "bundle";
  }
  return slot.endsWith("manuscript") ? path.kind === "manuscript" : path.kind === "audio";
}

export function decideFileDrop(
  page: DropPage,
  paths: string[],
  targetSlot?: DropSlot | null,
): DropDecision {
  if (page === "unsupported") {
    return { kind: "reject", message: "当前页面没有可接收文件的区域" };
  }
  if (paths.length === 0) {
    return { kind: "reject", message: "没有检测到拖入的文件" };
  }
  if (paths.length > 2) {
    return { kind: "reject", message: "一次最多拖入一个音频和一个原稿" };
  }
  const normalized = paths.map(normalizedWindowsPath);
  if (new Set(normalized).size !== normalized.length) {
    return { kind: "reject", message: "同一次拖入中包含重复文件" };
  }
  const dropped = paths.map(classifyDroppedPath);
  if (page === "subtitle" && dropped.some((item) => item.kind === "bundle")) {
    if (dropped.length !== 1 || targetSlot === "subtitle-manuscript") {
      return { kind: "reject", message: "请单独拖入一个配音结果 ZIP；需要补充原稿时再选择原稿" };
    }
    return { kind: "accept", assignments: { "subtitle-bundle": dropped[0].path } };
  }
  if (dropped.some((item) => item.kind === "unsupported")) {
    return {
      kind: "reject",
      message: "支持配音结果 .zip、稿件 .txt/.docx/.ssml/.md 和音频 .mp3/.wav/.m4a/.aac/.flac",
    };
  }

  if (targetSlot) {
    const expectedPage = targetSlot.startsWith("synthesis") ? "synthesis" : "subtitle";
    if (page !== expectedPage) {
      return { kind: "reject", message: "请把文件拖到当前页面对应的文件框" };
    }
    if (dropped.length !== 1 || !slotAccepts(targetSlot, dropped[0])) {
      const expected =
        targetSlot === "subtitle-bundle"
          ? "配音结果 ZIP"
          : targetSlot.endsWith("manuscript")
            ? "原稿文件"
            : "音频文件";
      return { kind: "reject", message: `此区域只接受一个${expected}` };
    }
    return { kind: "accept", assignments: { [targetSlot]: dropped[0].path } };
  }

  if (page === "synthesis") {
    if (dropped.length !== 1 || dropped[0].kind !== "manuscript") {
      return { kind: "reject", message: "配音工作台一次只接受一个原稿文件" };
    }
    return {
      kind: "accept",
      assignments: { "synthesis-manuscript": dropped[0].path },
    };
  }

  if (dropped.length === 1) {
    const item = dropped[0];
    return {
      kind: "accept",
      assignments:
        item.kind === "audio"
          ? { "subtitle-audio": item.path }
          : { "subtitle-manuscript": item.path },
    };
  }
  const audio = dropped.filter((item) => item.kind === "audio");
  const manuscripts = dropped.filter((item) => item.kind === "manuscript");
  if (audio.length !== 1 || manuscripts.length !== 1) {
    return { kind: "reject", message: "仅字幕页每次只能接收一个音频和一个原稿" };
  }
  return {
    kind: "accept",
    assignments: {
      "subtitle-audio": audio[0].path,
      "subtitle-manuscript": manuscripts[0].path,
    },
  };
}

export function taskNameFromDroppedPath(path: string): string {
  const fileName = path.replaceAll("\\", "/").split("/").at(-1) ?? path;
  const dot = fileName.lastIndexOf(".");
  return dot > 0 ? fileName.slice(0, dot) : fileName;
}

export function applySynthesisDrop<
  T extends { inputPath: string; inputText: string; displayName: string },
>(current: T, assignments: DropAssignments): T {
  const path = assignments["synthesis-manuscript"];
  if (!path) return current;
  const next = {
    ...current,
    inputPath: path,
    inputText: "",
    displayName: taskNameFromDroppedPath(path),
  };
  return JSON.stringify(next) === JSON.stringify(current) ? current : next;
}

export function applySubtitleDrop<
  T extends {
    audioPath: string;
    inputPath: string;
    inputText: string;
    displayName: string;
  },
>(current: T, assignments: DropAssignments): T {
  const bundlePath = assignments["subtitle-bundle"];
  if (bundlePath) return {
    ...current, importMode: "bundle", bundlePath, bundleEntryId: "", audioPath: "",
    inputPath: "", inputText: "", displayName: taskNameFromDroppedPath(bundlePath),
  };
  const audioPath = assignments["subtitle-audio"];
  const inputPath = assignments["subtitle-manuscript"];
  if (!audioPath && !inputPath) return current;
  const next = {
    ...current,
    ...(audioPath ? { audioPath, ...("importMode" in current ? { importMode: "audio" } : {}) } : {}),
    ...(inputPath ? { inputPath, inputText: "" } : {}),
    displayName: audioPath
      ? taskNameFromDroppedPath(audioPath)
      : current.displayName || taskNameFromDroppedPath(inputPath ?? ""),
  };
  return JSON.stringify(next) === JSON.stringify(current) ? current : next;
}

export function isDesktopFileDropSupported(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

export function desktopFileDropHelpText(): string {
  return isDesktopFileDropSupported()
    ? "可从资源管理器拖入，也可使用浏览按钮。"
    : "桌面版支持拖放；浏览器预览请使用浏览按钮。";
}

function setHighlightedSlot(slot: DropSlot | null): void {
  document.querySelectorAll<HTMLElement>("[data-file-drop-slot]").forEach((element) => {
    element.dataset.fileDropActive = element.dataset.fileDropSlot === slot ? "true" : "false";
  });
}

function slotAtPoint(x: number, y: number): DropSlot | null {
  const element = document.elementFromPoint(x, y)?.closest<HTMLElement>("[data-file-drop-slot]");
  const slot = element?.dataset.fileDropSlot;
  return slot === "synthesis-manuscript" ||
    slot === "subtitle-audio" ||
    slot === "subtitle-bundle" ||
    slot === "subtitle-manuscript"
    ? slot
    : null;
}

export async function subscribeDesktopFileDrops(options: {
  getPage: () => DropPage;
  onDrop: (delivery: DesktopFileDropDelivery) => void;
}): Promise<() => void> {
  if (!isDesktopFileDropSupported()) return () => undefined;
  const [{ getCurrentWebview }, { getCurrentWindow }, { invoke }] = await Promise.all([
    import("@tauri-apps/api/webview"),
    import("@tauri-apps/api/window"),
    import("@tauri-apps/api/core"),
  ]);
  let enteredPaths: string[] = [];
  let disposed = false;
  let eventQueue = Promise.resolve();

  const resolveSlot = async (position: { toLogical(scale: number): { x: number; y: number } }) => {
    const scale = await getCurrentWindow().scaleFactor();
    const logical = position.toLogical(scale);
    return slotAtPoint(logical.x, logical.y);
  };

  const unlisten = await getCurrentWebview().onDragDropEvent((event) => {
    eventQueue = eventQueue
      .then(async () => {
        if (disposed) return;
        const payload = event.payload;
        if (payload.type === "leave") {
          enteredPaths = [];
          setHighlightedSlot(null);
          return;
        }
        const slot = await resolveSlot(payload.position);
        if (payload.type === "enter") enteredPaths = payload.paths;
        if (payload.type === "enter" || payload.type === "over") {
          const preview = decideFileDrop(options.getPage(), enteredPaths, slot);
          setHighlightedSlot(preview.kind === "accept" ? slot : null);
          return;
        }

        setHighlightedSlot(null);
        const page = options.getPage();
        try {
          const validated = await invoke<{ path: string }[]>("validate_dropped_paths", {
            paths: payload.paths,
          });
          options.onDrop({
            page,
            decision: decideFileDrop(
              page,
              validated.map((item) => item.path),
              slot,
            ),
          });
        } catch (error) {
          options.onDrop({
            page,
            decision: {
              kind: "reject",
              message: error instanceof Error ? error.message : String(error),
            },
          });
        }
        enteredPaths = [];
      })
      .catch((error) => {
        if (disposed) return;
        enteredPaths = [];
        setHighlightedSlot(null);
        options.onDrop({
          page: options.getPage(),
          decision: {
            kind: "reject",
            message: error instanceof Error ? error.message : String(error),
          },
        });
      });
  });

  return () => {
    disposed = true;
    enteredPaths = [];
    setHighlightedSlot(null);
    unlisten();
  };
}
