import { RefreshCw, Search, Star, Volume2 } from "lucide-react";
import { useMemo, useState } from "react";

import { VirtualList } from "../../components/VirtualList";
import type { AzureAccount, AzureVoice } from "../../types";
import { languageLabel, voiceMatchesType, voiceModelGroup } from "./voiceUtils";

const voiceLanguageFilters = [
  ["en-US", "English (en-US)"],
  ["en-GB", "English (en-GB)"],
  ["en-AU", "English (en-AU)"],
  ["zh-CN", "中文 (zh-CN)"],
  ["zh-TW", "中文 (zh-TW)"],
  ["ja-JP", "日本語 (ja-JP)"],
  ["ko-KR", "한국어 (ko-KR)"],
  ["fr-FR", "Français (fr-FR)"],
  ["de-DE", "Deutsch (de-DE)"],
  ["es-ES", "Español (es-ES)"],
  ["es-MX", "Español (es-MX)"],
  ["pt-BR", "Português (pt-BR)"],
  ["pt-PT", "Português (pt-PT)"],
  ["it-IT", "Italiano (it-IT)"],
  ["hi-IN", "Hindi (hi-IN)"],
  ["hu-HU", "Hungarian (hu-HU)"],
  ["nl-NL", "Nederlands (nl-NL)"],
  ["ro-RO", "Romanian (ro-RO)"],
  ["ru-RU", "Русский (ru-RU)"],
  ["th-TH", "ไทย (th-TH)"],
  ["tr-TR", "Türkçe (tr-TR)"]
] as const;

const voiceTypeFilters = [
  "MAI 全部",
  "MAI-Voice-2 (Build 2026 多语言)",
  "MAI-Voice-1 (英文情感)",
  "DragonHD (最强)",
  "Multilingual (多语言)",
  "Neural HD (48kHz)",
  "Neural (标准)",
  "有情感/风格 (StyleList)"
] as const;

export function VoicesPage({
  account,
  voices,
  selectedVoice,
  favoriteVoices,
  resourceStatus,
  onRefresh,
  onSelectVoice,
  onToggleFavorite,
  onPreviewVoice
}: {
  account?: AzureAccount;
  voices: AzureVoice[];
  selectedVoice: string;
  favoriteVoices: Set<string>;
  resourceStatus: string;
  onRefresh: () => void;
  onSelectVoice: (voice: AzureVoice) => void;
  onToggleFavorite: (shortName: string) => void;
  onPreviewVoice: (voice: AzureVoice) => void;
}) {
  const [query, setQuery] = useState("");
  const [languageFilter, setLanguageFilter] = useState("全部");
  const [modelFilter, setModelFilter] = useState("全部");
  const [genderFilter, setGenderFilter] = useState("全部");
  const [favoriteOnly, setFavoriteOnly] = useState(false);

  const filteredVoices = useMemo(() => {
    const normalizedQuery = query.trim().toLowerCase();
    return voices.filter((voice) => {
      const haystack = [
        voice.short_name,
        voice.local_name,
        voice.locale,
        voice.gender,
        voice.voice_type,
        voiceModelGroup(voice),
        voice.styles.join(" ")
      ]
        .join(" ")
        .toLowerCase();
      if (normalizedQuery && !haystack.includes(normalizedQuery)) return false;
      if (favoriteOnly && !favoriteVoices.has(voice.short_name)) return false;
      if (languageFilter !== "全部" && voice.locale !== languageFilter) return false;
      if (!voiceMatchesType(voice, modelFilter)) return false;
      if (genderFilter !== "全部" && (voice.gender || "未知") !== genderFilter) return false;
      return true;
    });
  }, [favoriteOnly, favoriteVoices, genderFilter, languageFilter, modelFilter, query, voices]);

  return (
    <section className="workspace-panel page-panel full-span">
      <div className="panel-title-row">
        <div>
          <h1>音色中心</h1>
          <p>
            {account ? `当前账号：${account.display_name} / ${account.region}` : "请先添加账号"}
            {` · 显示 ${filteredVoices.length}/${voices.length}`}
          </p>
          <p aria-live="polite">{resourceStatus}</p>
        </div>
        <button className="ghost-button" onClick={onRefresh} type="button">
          <RefreshCw size={17} aria-hidden />
          刷新音色
        </button>
      </div>
      <div className="voice-toolbar">
        <label className="search-field">
          <Search size={17} aria-hidden />
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索音色名、语言、MAI、Neural..."
          />
        </label>
        <select value={languageFilter} onChange={(event) => setLanguageFilter(event.target.value)}>
          <option value="全部">全部语言</option>
          {voiceLanguageFilters.map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </select>
        <select value={modelFilter} onChange={(event) => setModelFilter(event.target.value)}>
          <option value="全部">全部类型</option>
          {voiceTypeFilters.map((option) => (
            <option key={option}>{option}</option>
          ))}
        </select>
        <select value={genderFilter} onChange={(event) => setGenderFilter(event.target.value)}>
          <option value="全部">全部性别</option>
          <option value="Female">Female (女)</option>
          <option value="Male">Male (男)</option>
        </select>
        <button
          className={favoriteOnly ? "ghost-button is-active-filter" : "ghost-button"}
          onClick={() => setFavoriteOnly((current) => !current)}
          type="button"
        >
          <Star size={16} fill={favoriteOnly ? "currentColor" : "none"} aria-hidden />
          只看收藏
        </button>
      </div>
      {filteredVoices.length > 0 && (
        <VirtualList
          ariaLabel="Azure 音色列表"
          className="voice-list"
          itemHeight={66}
          itemKey={(voice) => voice.short_name}
          items={filteredVoices}
          renderItem={(voice) => {
          const isFavorite = favoriteVoices.has(voice.short_name);
          return (
            <div
              className={voice.short_name === selectedVoice ? "voice-row is-active" : "voice-row"}
              key={voice.short_name}
              onClick={() => onSelectVoice(voice)}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  onSelectVoice(voice);
                }
              }}
              role="button"
              style={{ height: "100%" }}
              tabIndex={0}
            >
              <span className="voice-main">
                <strong>{voice.short_name}</strong>
                <span>{voice.local_name || "未命名"}</span>
              </span>
              <span className="voice-meta">{languageLabel(voice.locale)}</span>
              <span className="voice-meta">{voice.gender || "未知"}</span>
              <span className="voice-meta">{voiceModelGroup(voice)}</span>
              <button
                aria-label={`试听 ${voice.short_name}`}
                className="voice-action-button"
                onClick={(event) => {
                  event.stopPropagation();
                  onPreviewVoice(voice);
                }}
                type="button"
              >
                <Volume2 size={17} aria-hidden />
              </button>
              <button
                aria-label={isFavorite ? "取消收藏" : "收藏"}
                className={isFavorite ? "favorite-button is-favorite" : "favorite-button"}
                onClick={(event) => {
                  event.stopPropagation();
                  onToggleFavorite(voice.short_name);
                }}
                type="button"
              >
                <Star size={17} fill={isFavorite ? "currentColor" : "none"} aria-hidden />
              </button>
            </div>
          );
          }}
        />
      )}
      <div className="voice-list-empty">
        {voices.length === 0 && <p>暂无音色。请确认账号 key 与 region 可访问 Azure Speech。</p>}
        {voices.length > 0 && filteredVoices.length === 0 && <p>没有符合条件的音色。</p>}
      </div>
    </section>
  );
}
