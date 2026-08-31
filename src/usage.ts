export interface UsageWarningPresentation {
  tone: "ok" | "warning" | "danger";
  label: string;
}

const horizontalWhitespacePattern = /[ \t\f\v\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+/gu;
const cjkInternalSpacePattern =
  /(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]) (?=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])/gu;

export function cleanRedundantWhitespace(text: string): string {
  const normalized = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const lines = normalized
    .split("\n")
    .map((line) =>
      line.replace(horizontalWhitespacePattern, " ").trim().replace(cjkInternalSpacePattern, "")
    );
  return lines.join("\n").trim().replace(/\n{3,}/g, "\n\n");
}

export function formatAccountUsageWarning(totalBillableCharacters: number): UsageWarningPresentation {
  if (totalBillableCharacters >= 1_900_000) {
    return { tone: "danger", label: "额度即将耗尽" };
  }
  if (totalBillableCharacters >= 1_600_000) {
    return { tone: "warning", label: "额度预警" };
  }
  return { tone: "ok", label: "额度正常" };
}
