import { useEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from "react";

import { api } from "../api";
import type { NavKey } from "../components/AppShell";
import {
  PREVIEW_TEXT_LIMIT,
  type WorkbenchFormState,
} from "../features/workbench/WorkbenchForm";
import { accountHealthPresentation, safeStyleForVoice } from "../jobForm";
import type {
  AccountUsageEvent,
  AccountUsageLedger,
  AzureAccount,
  AzureAccountDetail,
  AzureVoice,
  CreateAccountPayload,
} from "../types";
import {
  clientRequestIdFor,
  FAVORITE_VOICES_KEY,
  previewTextFor,
  readFavoriteVoices,
  type PendingSubmission,
  type ResourceLoadState,
} from "./appHelpers";

const EMPTY_ACCOUNT_EDIT = {
  displayName: "",
  region: "",
  apiKey: "",
  enabled: true,
  initialBillableCharacters: 0,
  quotaCharacters: 2_000_000,
  resetCycle: "none",
  note: "",
};

export function useAccountsState(params: {
  form: WorkbenchFormState;
  setForm: Dispatch<SetStateAction<WorkbenchFormState>>;
  setActiveNav: (nav: NavKey) => void;
  setToast: (message: string) => void;
  openOutputPath: (path: string | null | undefined, label: string) => Promise<void>;
}) {
  const { form, setForm, setActiveNav, setToast, openOutputPath } = params;
  const [accounts, setAccounts] = useState<AzureAccount[]>([]);
  const [loadedDetail, setAccountDetail] = useState<AzureAccountDetail | null>(null);
  const [loadedLedger, setAccountLedger] = useState<AccountUsageLedger | null>(null);
  const [accountLedgerPage, setAccountLedgerPage] = useState(1);
  const [expandedLedgerJobId, setExpandedLedgerJobId] = useState("");
  const [ledgerEvents, setLedgerEvents] = useState<AccountUsageEvent[]>([]);
  const [editingAccountId, setEditingAccountId] = useState("");
  const [accountEditForm, setAccountEditForm] = useState(EMPTY_ACCOUNT_EDIT);
  const [accountForm, setAccountForm] = useState({
    displayName: "",
    region: "southeastasia",
    apiKey: "",
    initialBillableCharacters: 0,
    quotaCharacters: 2_000_000,
    resetCycle: "none",
    note: "",
  });
  const [loadedVoices, setVoices] = useState<AzureVoice[]>([]);
  const [favoriteVoices, setFavoriteVoices] = useState<Set<string>>(readFavoriteVoices);
  const [resourceLoadState, setResourceLoadState] =
    useState<ResourceLoadState>("loading_local");

  const accountCreateInFlightRef = useRef(false);
  const accountUsageRequestSeqRef = useRef(0);
  const voicesRefreshRequestSeqRef = useRef(0);
  const pendingAccountSubmissionRef = useRef<PendingSubmission | null>(null);

  const selectedAccount = useMemo(
    () => accounts.find((account) => account.id === form.accountId) ?? accounts[0],
    [accounts, form.accountId],
  );
  const voiceAccountId = selectedAccount?.id || "";
  const currentAccount = useRef(voiceAccountId);
  currentAccount.current = voiceAccountId;
  const [ledgerOwner, setLedgerOwner] = useState("");
  const [voicesOwner, setVoicesOwner] = useState("");
  const accountDetail = loadedDetail?.id === voiceAccountId ? loadedDetail : null;
  const accountLedger = ledgerOwner === voiceAccountId ? loadedLedger : null;
  const voices = voicesOwner === voiceAccountId ? loadedVoices : [];
  const selectedVoice = useMemo(
    () => voices.find((voice) => voice.short_name === form.voice) ?? voices[0],
    [voices, form.voice],
  );

  useEffect(() => {
    const accountId = voiceAccountId;
    const seq = ++voicesRefreshRequestSeqRef.current;
    const stale = () => seq !== voicesRefreshRequestSeqRef.current ||
      accountId !== currentAccount.current;
    setVoicesOwner("");
    setLedgerEvents([]);
    setExpandedLedgerJobId("");
    if (!accountId) {
      setVoices([]);
      setResourceLoadState("local_loaded");
      return;
    }
    let cancelled = false;
    const applyVoiceCatalog = (nextVoices: AzureVoice[]) => {
      if (cancelled || stale()) return;
      setVoicesOwner(accountId);
      setVoices(nextVoices);
      setForm((current) => {
        if (nextVoices.some((voice) => voice.short_name === current.voice)) {
          return current;
        }
        const nextVoice = nextVoices.find(v => v.locale === current.language) ?? nextVoices[0];
        return {
          ...current,
          language: nextVoice?.locale || current.language,
          voice: nextVoice?.short_name ?? current.voice,
          style: safeStyleForVoice(current.style, nextVoice?.styles),
        };
      });
    };
    setResourceLoadState("azure_validating");
    void (async () => {
      try {
        applyVoiceCatalog(await api.voices(accountId, false));
      } catch {
        applyVoiceCatalog([]);
      }
      if (cancelled || stale()) return;
      try {
        const liveVoices = await api.voices(accountId, true);
        applyVoiceCatalog(liveVoices);
        if (!cancelled && !stale()) setResourceLoadState("azure_ready");
      } catch (error: unknown) {
        if (cancelled || stale()) return;
        setResourceLoadState("azure_error");
        setToast(
          `Azure 音色后台验证失败，继续使用本地缓存：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [voiceAccountId]);

  useEffect(() => {
    if (!voiceAccountId) {
      setAccountDetail(null);
      setAccountLedger(null);
      setAccountLedgerPage(1);
      return;
    }
    void refreshAccountUsage(voiceAccountId, accountLedgerPage, true);
    return () => { ++accountUsageRequestSeqRef.current; };
  }, [voiceAccountId, accountLedgerPage]);

  useEffect(() => {
    if (!selectedAccount || !expandedLedgerJobId) {
      setLedgerEvents([]);
      return;
    }
    let cancelled = false;
    void api
      .accountUsageEvents(selectedAccount.id, expandedLedgerJobId)
      .then((events) => {
        if (!cancelled) setLedgerEvents(events);
      })
      .catch(() => {
        if (!cancelled) setLedgerEvents([]);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedAccount?.id, expandedLedgerJobId]);

  const azureHealth = useMemo(
    () =>
      accountHealthPresentation({
        status: accountDetail?.health?.status ?? "unknown",
        tone: accountDetail?.health?.tone,
        usage_warning_level: accountDetail?.usage?.warning_level,
        daily_warning_level: accountDetail?.usage?.daily_warning_level,
        today_billable_characters: accountDetail?.usage?.today_billable_characters,
        daily_critical_threshold: accountDetail?.usage?.daily_critical_threshold,
        voice_count: accountDetail?.health?.voice_count ?? voices.length,
        last_error: accountDetail?.health?.last_error,
      }),
    [accountDetail, voices.length],
  );

  async function refreshAccountUsage(
    accountId: string,
    ledgerPage = accountLedgerPage,
    interactive = false,
  ) {
    if (currentAccount.current !== accountId) return;
    const seq = ++accountUsageRequestSeqRef.current;
    const current = () => accountUsageRequestSeqRef.current === seq &&
      currentAccount.current === accountId;
    await Promise.all([
      api.account(accountId).then(detail => {
        if (current() && detail.id === accountId) setAccountDetail(detail);
      }).catch(() => {
        if (interactive && current()) {
          setAccountDetail(null);
          setToast("账号详情刷新失败，请重试");
        }
      }),
      api.accountUsageLedger(accountId, ledgerPage).then(ledger => {
        if (!current()) return;
        setLedgerOwner(accountId);
        setAccountLedger(ledger);
      }).catch(() => {
        if (interactive && current()) setAccountLedger(null);
      }),
    ]);
  }

  function canWriteUsage(accountId: string) {
    if (accountId === currentAccount.current && accountDetail?.id === accountId) return true;
    setToast("账号已切换，请核对当前账号后重试");
    return false;
  }

  async function createUsageAdjustment(
    accountId: string,
    characters: number,
    note: string,
  ) {
    if (!canWriteUsage(accountId)) return;
    if (!Number.isFinite(characters) || characters === 0) {
      setToast("人工校准字符必须是非零整数");
      return;
    }
    try {
      await api.createUsageAdjustment(accountId, {
        characters: Math.trunc(characters),
        note: note.trim(),
      });
      if (currentAccount.current !== accountId) return;
      setAccountLedgerPage(1);
      await refreshAccountUsage(accountId, 1);
      setToast(
        `已记录人工校准：${characters > 0 ? "+" : ""}${Math.trunc(characters)}`,
      );
    } catch (error) {
      setToast(
        `人工校准失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function resetQuotaPeriod(
    accountId: string,
    openingBalance: number,
    timezone: string,
  ) {
    if (!canWriteUsage(accountId)) return;
    if (!Number.isFinite(openingBalance) || openingBalance < 0) {
      setToast("新账期起始用量不能小于 0");
      return;
    }
    try {
      await api.resetQuotaPeriod(accountId, {
        opening_balance: Math.trunc(openingBalance),
        timezone,
      });
      if (currentAccount.current !== accountId) return;
      setAccountLedgerPage(1);
      await refreshAccountUsage(accountId, 1);
      setExpandedLedgerJobId("");
      setToast("新账期已开启，历史账本仍保留");
    } catch (error) {
      setToast(
        `开启新账期失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  function toggleFavoriteVoice(shortName: string) {
    setFavoriteVoices((current) => {
      const next = new Set(current);
      if (next.has(shortName)) {
        next.delete(shortName);
      } else {
        next.add(shortName);
      }
      window.localStorage.setItem(FAVORITE_VOICES_KEY, JSON.stringify([...next]));
      return next;
    });
  }

  async function createAccount() {
    if (accountCreateInFlightRef.current) {
      return;
    }
    if (!accountForm.displayName.trim() || !accountForm.apiKey.trim()) {
      setToast("账号名称和 Azure Key 不能为空");
      return;
    }
    accountCreateInFlightRef.current = true;
    try {
      const payloadWithoutRequestId: CreateAccountPayload = {
        display_name: accountForm.displayName.trim(),
        region: accountForm.region.trim(),
        api_key: accountForm.apiKey.trim(),
        initial_billable_characters: accountForm.initialBillableCharacters,
        quota_characters: accountForm.quotaCharacters,
        reset_cycle: accountForm.resetCycle,
        note: accountForm.note.trim(),
      };
      const account = await api.createAccount({
        ...payloadWithoutRequestId,
        client_request_id: clientRequestIdFor(
          pendingAccountSubmissionRef,
          payloadWithoutRequestId,
        ),
      });
      pendingAccountSubmissionRef.current = null;
      setAccounts((current) => [
        ...current.filter((item) => item.id !== account.id),
        account,
      ]);
      setForm((current) => ({ ...current, accountId: account.id }));
      setAccountForm((current) => ({ ...current, apiKey: "" }));
      setToast(`账号已添加：${account.display_name}`);
    } catch (error) {
      setToast(
        `账号添加失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      accountCreateInFlightRef.current = false;
    }
  }

  function startEditAccount(account: AzureAccount) {
    setEditingAccountId(account.id);
    setAccountEditForm({
      displayName: account.display_name,
      region: account.region,
      apiKey: "",
      enabled: account.enabled,
      initialBillableCharacters: account.initial_billable_characters ?? 0,
      quotaCharacters: account.quota_characters ?? 2_000_000,
      resetCycle: account.reset_cycle ?? "none",
      note: account.note ?? "",
    });
  }

  async function saveAccountEdit() {
    if (!editingAccountId) return;
    try {
      const updated = await api.updateAccount(editingAccountId, {
        display_name: accountEditForm.displayName.trim(),
        region: accountEditForm.region.trim(),
        api_key: accountEditForm.apiKey.trim() || undefined,
        enabled: accountEditForm.enabled,
        initial_billable_characters: accountEditForm.initialBillableCharacters,
        quota_characters: accountEditForm.quotaCharacters,
        reset_cycle: accountEditForm.resetCycle,
        note: accountEditForm.note.trim(),
      });
      setAccounts((current) =>
        current.map((account) => (account.id === updated.id ? updated : account)),
      );
      setEditingAccountId("");
      setAccountEditForm(EMPTY_ACCOUNT_EDIT);
      await refreshAccountUsage(updated.id);
      setToast(`账号已更新：${updated.display_name}`);
    } catch (error) {
      setToast(
        `账号更新失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function exportAccountUsageCsv(accountId: string) {
    try {
      const csv = await api.accountUsageCsv(accountId);
      const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `supeiyin-usage-${accountId}.csv`;
      link.click();
      window.setTimeout(() => window.URL.revokeObjectURL(url), 5_000);
      setToast("用量账本 CSV 已导出");
    } catch (error) {
      setToast(
        `导出失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function testAccount(accountId: string) {
    try {
      const result = await api.testAccount(accountId);
      setAccountDetail((current) =>
        current?.id === accountId ? { ...current, health: result } : current,
      );
      setToast(`${result.label}：${result.detail}`);
    } catch (error) {
      setToast(
        `账号测试失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function deleteAccount(account: AzureAccount) {
    const confirmed = window.confirm(
      `删除 Azure 账号“${account.display_name}”？\n\n这会删除本地保存的 Speech Key。历史任务记录会保留，但正在运行或后续重跑的任务不能再使用这个账号。`,
    );
    if (!confirmed) return;
    try {
      await api.deleteAccount(account.id);
      const nextAccounts = await api.accounts();
      setAccounts(nextAccounts);
      setForm((current) => ({
        ...current,
        accountId:
          current.accountId === account.id
            ? (nextAccounts[0]?.id ?? "")
            : current.accountId,
      }));
      if (form.accountId === account.id) {
        setVoices([]);
      }
      setToast(`账号已删除：${account.display_name}`);
    } catch (error) {
      setToast(
        `账号删除失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function refreshCurrentAccountVoices() {
    if (!selectedAccount) {
      setToast("请先选择 Azure 账号");
      return;
    }
    const targetAccountId = selectedAccount.id;
    const requestSeq = ++voicesRefreshRequestSeqRef.current;
    setResourceLoadState("azure_validating");
    try {
      const nextVoices = await api.voices(targetAccountId, true);
      if (currentAccount.current !== targetAccountId || voicesRefreshRequestSeqRef.current !== requestSeq) {
        return;
      }
      setVoicesOwner(targetAccountId);
      setVoices(nextVoices);
      setResourceLoadState("azure_ready");
      setToast(`音色目录已刷新：当前账号返回 ${nextVoices.length} 个音色`);
    } catch (error) {
      if (currentAccount.current !== targetAccountId || voicesRefreshRequestSeqRef.current !== requestSeq) {
        return;
      }
      setResourceLoadState("azure_error");
      setToast(
        `音色目录刷新失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function previewVoice(voice?: AzureVoice, sample?: string) {
    if (!selectedAccount) {
      setToast("请先添加并选择 Azure 账号");
      setActiveNav("accounts");
      return;
    }
    const targetVoice = voice ??
      selectedVoice ?? {
        short_name: form.voice,
        locale: form.language,
        gender: "",
        local_name: form.voice,
        voice_type: "",
        sample_rate_hertz: 0,
        styles: [],
      };
    const language = targetVoice.locale || form.language;
    const style = safeStyleForVoice(form.style, targetVoice.styles);
    const previewText = (
      sample?.trim() || form.previewText.trim() || previewTextFor(language)
    ).slice(0, PREVIEW_TEXT_LIMIT);
    try {
      setToast(`正在生成试听：${targetVoice.short_name}`);
      const result = await api.previewVoice(selectedAccount.id, {
        language,
        text: previewText,
        voice: {
          short_name: targetVoice.short_name,
          output_format: form.outputFormat,
          rate: form.rate,
          pitch_hz: form.pitch,
          volume: form.volume,
          style,
          style_degree: form.styleDegree,
        },
      });
      await openOutputPath(result.audio_path, "试听音频");
      void refreshAccountUsage(selectedAccount.id);
    } catch (error) {
      setToast(
        `试听失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  return {
    accounts,
    setAccounts,
    accountDetail,
    accountLedger,
    accountLedgerPage,
    setAccountLedgerPage,
    expandedLedgerJobId,
    setExpandedLedgerJobId,
    ledgerEvents,
    editingAccountId,
    setEditingAccountId,
    accountEditForm,
    setAccountEditForm,
    accountForm,
    setAccountForm,
    voices,
    favoriteVoices,
    resourceLoadState,
    setResourceLoadState,
    selectedAccount,
    selectedVoice,
    azureHealth,
    refreshAccountUsage,
    createUsageAdjustment,
    resetQuotaPeriod,
    toggleFavoriteVoice,
    createAccount,
    startEditAccount,
    saveAccountEdit,
    exportAccountUsageCsv,
    testAccount,
    deleteAccount,
    refreshCurrentAccountVoices,
    previewVoice,
  };
}
