import type { AzureVoice } from "../../types";

const languageLabels = new Map<string, string>([
  ["zh-CN", "中文（普通话）"],
  ["en-US", "英语（美国）"],
  ["es-MX", "西班牙语（墨西哥）"],
  ["de-DE", "德语（德国）"],
  ["ja-JP", "日语（日本）"],
  ["ko-KR", "韩语（韩国）"]
]);

export function languageLabel(locale: string): string {
  return languageLabels.get(locale) ?? locale ?? "未知语言";
}

export function voiceModelGroup(voice: AzureVoice): string {
  const value = `${voice.short_name} ${voice.voice_type}`.toLowerCase();
  const compact = voice.short_name.replaceAll("-", "").replaceAll("_", "").toLowerCase();
  if (value.includes("mai-voice-2")) return "MAI-Voice-2";
  if (value.includes("mai-voice-1")) return "MAI-Voice-1";
  if (value.includes("mai")) return "MAI";
  if (compact.includes("dragonhd")) {
    if (compact.includes("omni")) return "DragonHD Omni";
    if (compact.includes("flash")) return "DragonHD Flash";
    return "DragonHD";
  }
  if (value.includes("multilingual")) return "Multilingual";
  if (voice.sample_rate_hertz === 48_000) return "Neural HD";
  return "Neural";
}

export function voiceMatchesType(voice: AzureVoice, filter: string): boolean {
  const tier = voiceModelGroup(voice);
  if (filter === "全部") return true;
  if (filter === "MAI 全部") return voice.short_name.toLowerCase().includes("mai");
  if (filter.includes("MAI-Voice-2")) return tier === "MAI-Voice-2";
  if (filter.includes("MAI-Voice-1")) return tier === "MAI-Voice-1";
  if (filter.includes("DragonHD")) return tier.startsWith("DragonHD");
  if (filter.includes("Multilingual")) return tier === "Multilingual";
  if (filter.includes("Neural HD")) return tier === "Neural HD";
  if (filter.includes("Neural")) return tier === "Neural";
  if (filter.includes("StyleList")) return voice.styles.length > 0;
  return true;
}
