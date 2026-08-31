export const subtitleLanguageOptions = [
  { value: "zh-CN", label: "中文（普通话）" },
  { value: "en-US", label: "英语（美国）" },
  { value: "es-MX", label: "西班牙语（墨西哥）" },
  { value: "de-DE", label: "德语（德国）" },
  { value: "ja-JP", label: "日语（日本）" },
  { value: "ko-KR", label: "韩语（韩国）" },
] as const;

export const supportedSubtitleLanguages = subtitleLanguageOptions.map(
  (option) => option.value,
);

export type SupportedSubtitleLanguage =
  (typeof subtitleLanguageOptions)[number]["value"];
