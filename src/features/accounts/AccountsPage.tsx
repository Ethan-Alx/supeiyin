import { Download, Edit3, KeyRound, RefreshCw, Save } from "lucide-react";
import { useState, type Dispatch, type SetStateAction } from "react";

import { accountHealthPresentation } from "../../jobForm";
import type {
  AccountUsageEvent,
  AccountUsageLedger,
  AzureAccount,
  AzureAccountDetail
} from "../../types";
import { formatCharacters } from "../tasks/taskUtils";

type AccountFormState = {
  displayName: string;
  region: string;
  apiKey: string;
  initialBillableCharacters: number;
  quotaCharacters: number;
  resetCycle: string;
  note: string;
};

type AccountEditFormState = AccountFormState & {
  enabled: boolean;
};

export function AccountsPage({
  accountForm,
  accounts,
  selectedAccountId,
  accountDetail,
  accountLedger,
  expandedLedgerJobId,
  ledgerEvents,
  editingAccountId,
  accountEditForm,
  onAccountFormChange,
  onAccountEditFormChange,
  onCreateAccount,
  onStartEditAccount,
  onSaveAccountEdit,
  onCancelAccountEdit,
  onSelectAccount,
  onTestAccount,
  onDeleteAccount,
  onToggleLedgerJob,
  onExportUsageCsv,
  onCreateUsageAdjustment,
  onResetQuotaPeriod,
  onLedgerPageChange
}: {
  accountForm: AccountFormState;
  accounts: AzureAccount[];
  selectedAccountId: string;
  accountDetail: AzureAccountDetail | null;
  accountLedger: AccountUsageLedger | null;
  expandedLedgerJobId: string;
  ledgerEvents: AccountUsageEvent[];
  editingAccountId: string;
  accountEditForm: AccountEditFormState;
  onAccountFormChange: Dispatch<SetStateAction<AccountFormState>>;
  onAccountEditFormChange: Dispatch<SetStateAction<AccountEditFormState>>;
  onCreateAccount: () => Promise<void>;
  onStartEditAccount: (account: AzureAccount) => void;
  onSaveAccountEdit: () => Promise<void>;
  onCancelAccountEdit: () => void;
  onSelectAccount: (accountId: string) => void;
  onTestAccount: (accountId: string) => Promise<void>;
  onDeleteAccount: (account: AzureAccount) => Promise<void>;
  onToggleLedgerJob: (jobId: string) => void;
  onExportUsageCsv: (accountId: string) => void;
  onCreateUsageAdjustment: (accountId: string, characters: number, note: string) => void;
  onResetQuotaPeriod: (accountId: string, openingBalance: number, timezone: string) => void;
  onLedgerPageChange: (page: number) => void;
}) {
  const [adjustmentInput, setAdjustmentInput] = useState("");
  const parsedAdjustment = Number(adjustmentInput.trim());
  const adjustmentCharacters =
    adjustmentInput.trim() !== "" &&
    Number.isFinite(parsedAdjustment) &&
    Number.isInteger(parsedAdjustment)
      ? parsedAdjustment
      : 0;
  const [adjustmentNote, setAdjustmentNote] = useState("");
  const [openingBalance, setOpeningBalance] = useState(0);
  const usage = accountDetail?.usage;
  const ledgerPageCount = accountLedger
    ? Math.max(1, Math.ceil(accountLedger.total / accountLedger.page_size))
    : 1;
  const usagePercent = usage ? Math.round(usage.usage_ratio * 100) : 0;
  const usageTone =
    usage?.warning_level === "critical"
      ? "critical"
      : usage?.warning_level === "warning"
        ? "warning"
        : "ok";
  const dailyUsagePercent = usage ? Math.round(usage.daily_usage_ratio * 100) : 0;
  const dailyUsageTone =
    usage?.daily_warning_level === "critical"
      ? "critical"
      : usage?.daily_warning_level === "warning"
        ? "warning"
        : "ok";
  const health = accountHealthPresentation({
    status: accountDetail?.health?.status ?? "unknown",
    tone: accountDetail?.health?.tone,
    usage_warning_level: usage?.warning_level,
    daily_warning_level: usage?.daily_warning_level,
    today_billable_characters: usage?.today_billable_characters,
    daily_critical_threshold: usage?.daily_critical_threshold,
    voice_count: accountDetail?.health?.voice_count,
    last_error: accountDetail?.health?.last_error
  });
  return (
    <div className="accounts-layout">
      <section className="workspace-panel page-panel account-side-panel">
        <div className="panel-title-row">
          <div>
            <h1>Azure 账号</h1>
            <p>Key 只写入 Windows 凭据存储，界面和诊断包不显示明文。</p>
          </div>
          <KeyRound size={22} aria-hidden />
        </div>
        <div className="form-grid">
          <label className="field">
            <span>账号名称</span>
            <input
              value={accountForm.displayName}
              onChange={(event) =>
                onAccountFormChange((current) => ({
                  ...current,
                  displayName: event.target.value
                }))
              }
              placeholder="例如：河豚一号"
            />
          </label>
          <label className="field">
            <span>Azure 区域</span>
            <input
              value={accountForm.region}
              onChange={(event) =>
                onAccountFormChange((current) => ({ ...current, region: event.target.value }))
              }
              placeholder="southeastasia / canadacentral / eastus"
            />
          </label>
          <label className="field span-2">
            <span>Speech Key</span>
            <input
              type="password"
              value={accountForm.apiKey}
              onChange={(event) =>
                onAccountFormChange((current) => ({ ...current, apiKey: event.target.value }))
              }
              placeholder="粘贴 Azure Speech key"
            />
          </label>
          <label className="field">
            <span>初始已用字符</span>
            <input
              min={0}
              type="number"
              value={accountForm.initialBillableCharacters}
              onChange={(event) =>
                onAccountFormChange((current) => ({
                  ...current,
                  initialBillableCharacters: Math.max(0, Number(event.target.value) || 0)
                }))
              }
            />
          </label>
          <label className="field">
            <span>账号额度</span>
            <input
              min={1}
              type="number"
              value={accountForm.quotaCharacters}
              onChange={(event) =>
                onAccountFormChange((current) => ({
                  ...current,
                  quotaCharacters: Math.max(1, Number(event.target.value) || 2_000_000)
                }))
              }
            />
          </label>
          <label className="field">
            <span>重置周期</span>
            <select
              value={accountForm.resetCycle}
              onChange={(event) =>
                onAccountFormChange((current) => ({ ...current, resetCycle: event.target.value }))
              }
            >
              <option value="none">不自动重置</option>
              <option value="monthly">每月</option>
              <option value="manual">手动周期</option>
            </select>
          </label>
          <label className="field">
            <span>备注</span>
            <input
              value={accountForm.note}
              onChange={(event) =>
                onAccountFormChange((current) => ({ ...current, note: event.target.value }))
              }
              placeholder="购买日期、负责人或额度来源"
            />
          </label>
        </div>
        <div className="action-row">
          <button className="primary-button" onClick={() => void onCreateAccount()} type="button">
            添加账号
          </button>
        </div>
        <h2 className="section-title">已保存账号</h2>
        <div className="card-list">
          {accounts.map((account) => (
            <article
              className={`small-card account-list-card ${
                account.id === selectedAccountId ? "selected-card" : ""
              }`}
              key={account.id}
            >
              <div>
                <strong>{account.display_name}</strong>
                <span>{account.region}</span>
                {account.note && <span className="account-note">{account.note}</span>}
                {account.id === selectedAccountId && usage && (
                  <span>
                    {formatCharacters(usage.total_billable_characters)} /{" "}
                    {formatCharacters(usage.quota_characters)}
                  </span>
                )}
              </div>
              <div className="row-actions">
                <button onClick={() => onSelectAccount(account.id)} type="button">
                  {account.id === selectedAccountId ? "当前" : "设为当前"}
                </button>
                <button onClick={() => void onTestAccount(account.id)} type="button">
                  测试
                </button>
                <button onClick={() => onStartEditAccount(account)} type="button">
                  <Edit3 size={14} aria-hidden />
                  编辑
                </button>
                <button
                  className="danger-button"
                  onClick={() => void onDeleteAccount(account)}
                  type="button"
                >
                  删除
                </button>
              </div>
            </article>
          ))}
          {accounts.length === 0 && <p>还没有账号。添加后才能提交真实配音任务。</p>}
        </div>
      </section>

      <section className="workspace-panel page-panel account-main-panel">
        <div className="panel-title-row">
          <div>
            <h2>账号资产与用量</h2>
            <p>本页是本地估算账本，不等同于 Azure 门户账单。</p>
          </div>
          {accountDetail && (
            <div className="detail-title-actions">
              <button
                className="ghost-button"
                onClick={() => void onTestAccount(accountDetail.id)}
                type="button"
              >
                <RefreshCw size={16} aria-hidden />
                测试连接
              </button>
              <button
                className="ghost-button"
                onClick={() => onExportUsageCsv(accountDetail.id)}
                type="button"
              >
                <Download size={16} aria-hidden />
                导出 CSV
              </button>
            </div>
          )}
        </div>
        {accountDetail ? (
          <div className="account-detail-grid">
            <div className={`metric-card usage-card ${usageTone}`}>
              <span>Azure 计费字符估算</span>
              <strong>{formatCharacters(usage?.total_billable_characters ?? usage?.total_characters ?? 0)}</strong>
              <div className="progress-track">
                <div className="progress-fill" style={{ width: `${usagePercent}%` }} />
              </div>
              <p>
                {usagePercent}% / {formatCharacters(usage?.quota_characters ?? 2_000_000)}
                {usage?.warning_level === "warning" && "，已超过 160 万，请准备切换账号。"}
                {usage?.warning_level === "critical" && "，接近 200 万上限，建议停止使用该账号。"}
              </p>
            </div>
            <div className={`metric-card usage-card ${dailyUsageTone}`}>
              <span>今日消耗提醒</span>
              <strong>{formatCharacters(usage?.today_billable_characters ?? 0)}</strong>
              <div className="progress-track">
                <div className="progress-fill" style={{ width: `${dailyUsagePercent}%` }} />
              </div>
              <p>
                {dailyUsagePercent}% / 每日提醒线{" "}
                {formatCharacters(usage?.daily_quota_characters ?? 1_000_000)}
                {usage?.daily_warning_level === "warning" &&
                  "，今天消耗较高，建议留意账号余量。"}
                {usage?.daily_warning_level === "critical" &&
                  "，今天已达到 100 万提醒线，建议暂停或切换账号。"}
              </p>
            </div>
            <dl className="detail-list account-key-card">
              {editingAccountId === accountDetail.id ? (
                <>
                  <dt>账号</dt>
                  <dd>
                    <input
                      value={accountEditForm.displayName}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          displayName: event.target.value
                        }))
                      }
                    />
                  </dd>
                  <dt>区域</dt>
                  <dd>
                    <input
                      value={accountEditForm.region}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          region: event.target.value
                        }))
                      }
                    />
                  </dd>
                  <dt>新 Key</dt>
                  <dd>
                    <input
                      placeholder="留空则不修改 key"
                      type="password"
                      value={accountEditForm.apiKey}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          apiKey: event.target.value
                        }))
                      }
                    />
                  </dd>
                  <dt>启用</dt>
                  <dd>
                    <input
                      checked={accountEditForm.enabled}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          enabled: event.target.checked
                        }))
                      }
                      type="checkbox"
                    />
                  </dd>
                  <dt>初始已用</dt>
                  <dd>
                    <input
                      min={0}
                      type="number"
                      value={accountEditForm.initialBillableCharacters}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          initialBillableCharacters: Math.max(0, Number(event.target.value) || 0)
                        }))
                      }
                    />
                  </dd>
                  <dt>账号额度</dt>
                  <dd>
                    <input
                      min={1}
                      type="number"
                      value={accountEditForm.quotaCharacters}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          quotaCharacters: Math.max(1, Number(event.target.value) || 2_000_000)
                        }))
                      }
                    />
                  </dd>
                  <dt>重置周期</dt>
                  <dd>
                    <select
                      value={accountEditForm.resetCycle}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          resetCycle: event.target.value
                        }))
                      }
                    >
                      <option value="none">不自动重置</option>
                      <option value="monthly">每月</option>
                      <option value="manual">手动周期</option>
                    </select>
                  </dd>
                  <dt>备注</dt>
                  <dd>
                    <input
                      value={accountEditForm.note}
                      onChange={(event) =>
                        onAccountEditFormChange((current) => ({
                          ...current,
                          note: event.target.value
                        }))
                      }
                    />
                  </dd>
                  <dt>操作</dt>
                  <dd className="row-actions">
                    <button onClick={() => void onSaveAccountEdit()} type="button">
                      <Save size={14} aria-hidden />
                      保存
                    </button>
                    <button onClick={onCancelAccountEdit} type="button">
                      取消
                    </button>
                  </dd>
                </>
              ) : (
                <>
                  <dt>账号</dt>
                  <dd>{accountDetail.display_name}</dd>
                  <dt>区域</dt>
                  <dd>{accountDetail.region}</dd>
                  <dt>Key</dt>
                  <dd>{accountDetail.key_preview}</dd>
                  <dt>状态</dt>
                  <dd>{accountDetail.enabled ? "启用" : "停用"}</dd>
                  <dt>初始已用</dt>
                  <dd>{formatCharacters(accountDetail.initial_billable_characters ?? 0)}</dd>
                  <dt>账号额度</dt>
                  <dd>{formatCharacters(accountDetail.quota_characters ?? 2_000_000)}</dd>
                  <dt>重置周期</dt>
                  <dd>{accountDetail.reset_cycle ?? "none"}</dd>
                  <dt>备注</dt>
                  <dd>{accountDetail.note || "-"}</dd>
                  <dt>Azure 健康</dt>
                  <dd>
                    <span className={`inline-health ${health.tone}`}>{health.label}</span>
                    <small>{health.detail}</small>
                  </dd>
                  <dt>操作</dt>
                  <dd className="row-actions">
                    <button onClick={() => onStartEditAccount(accountDetail)} type="button">
                      <Edit3 size={14} aria-hidden />
                      编辑账号
                    </button>
                  </dd>
                </>
              )}
            </dl>
            <div className="metric-card">
              <span>文本原始字符</span>
              <strong>{formatCharacters(usage?.total_text_characters ?? 0)}</strong>
              <p>用于核对稿件长度；CJK 表意文字计费估算会高于文本字符。</p>
            </div>
            <div className="metric-card">
              <span>本地计费估算</span>
              <strong>{formatCharacters(usage?.total_billable_characters ?? 0)}</strong>
              <p>按 Azure 计费规则在本地估算，不会被提交量或官方回报覆盖。</p>
            </div>
            <div className="metric-card">
              <span>确认提交字符</span>
              <strong>{formatCharacters(usage?.submitted_billable_characters ?? 0)}</strong>
              <p>仅统计已经向 Azure 发出的物理请求；重试按物理尝试分别记账。</p>
            </div>
            <div className="metric-card">
              <span>Azure 回报字符</span>
              <strong>
                {(usage?.provider_reported_characters ?? 0) > 0
                  ? formatCharacters(usage?.provider_reported_characters ?? 0)
                  : "暂无"}
              </strong>
              <p>仅当 Azure Batch 返回 billingDetails 等官方数据时填充；本地估算仍需和门户核对。</p>
            </div>
            <div className="metric-card">
              <span>REST / Batch / 补段</span>
              <strong>
                {formatCharacters(usage?.rest_billable_characters ?? 0)} /{" "}
                {formatCharacters(usage?.batch_billable_characters ?? 0)} /{" "}
                {formatCharacters(usage?.recovery_billable_characters ?? 0)}
              </strong>
              <p>按提交或成功请求估算，失败但 Azure 已处理的极端网络场景可能偏低。</p>
            </div>
            <section className="usage-maintenance-card">
              <div>
                <h3>人工校准</h3>
                <p>根据 Azure 门户核对结果增加或扣减差额，记录为独立事件，不修改历史任务。</p>
                <div className="usage-maintenance-form">
                  <label className="field">
                    <span>差额字符</span>
                    <input
                      type="number"
                      step={1}
                      value={adjustmentInput}
                      onChange={(event) => setAdjustmentInput(event.target.value)}
                      placeholder="例如：-1200 或 3500"
                    />
                  </label>
                  <label className="field">
                    <span>校准备注</span>
                    <input
                      value={adjustmentNote}
                      onChange={(event) => setAdjustmentNote(event.target.value)}
                      placeholder="例如：Azure 门户 7 月账单核对"
                    />
                  </label>
                  <button
                    disabled={adjustmentCharacters === 0}
                    onClick={() => {
                      onCreateUsageAdjustment(
                        accountDetail.id,
                        adjustmentCharacters,
                        adjustmentNote
                      );
                      setAdjustmentInput("");
                      setAdjustmentNote("");
                    }}
                    type="button"
                  >
                    记录校准
                  </button>
                </div>
              </div>
              <div>
                <h3>开启新账期</h3>
                <p>为手动购买周期建立新账期；旧账期和全部历史记录继续保留。</p>
                <div className="usage-maintenance-form">
                  <label className="field">
                    <span>新账期起始已用</span>
                    <input
                      min={0}
                      type="number"
                      value={openingBalance}
                      onChange={(event) =>
                        setOpeningBalance(Math.max(0, Number(event.target.value) || 0))
                      }
                    />
                  </label>
                  <button
                    onClick={() =>
                      onResetQuotaPeriod(accountDetail.id, openingBalance, "Asia/Shanghai")
                    }
                    type="button"
                  >
                    开启新账期
                  </button>
                </div>
              </div>
            </section>
            <div className="usage-events">
              <div className="usage-ledger-heading">
                <div>
                  <h3>全部使用记录</h3>
                  <p>按任务汇总，展开后可核对分段、补跑和人工校准明细。</p>
                </div>
                {accountLedger && accountLedger.total > 0 && (
                  <div className="ledger-pagination" aria-label="用量账本分页">
                    <button
                      disabled={accountLedger.page <= 1}
                      onClick={() => onLedgerPageChange(accountLedger.page - 1)}
                      type="button"
                    >
                      上一页
                    </button>
                    <span>
                      {accountLedger.page} / {ledgerPageCount}
                    </span>
                    <button
                      disabled={accountLedger.page >= ledgerPageCount}
                      onClick={() => onLedgerPageChange(accountLedger.page + 1)}
                      type="button"
                    >
                      下一页
                    </button>
                  </div>
                )}
              </div>
              {accountLedger && accountLedger.items.length > 0 ? (
                <div className="usage-ledger">
                  {accountLedger.items.map((item) => (
                    <div className="ledger-row" key={item.job_id}>
                      <button
                        className="ledger-row-main"
                        onClick={() => onToggleLedgerJob(item.job_id)}
                        type="button"
                      >
                        <span>
                          <strong>{item.job_name}</strong>
                          <small>
                            {item.mode.toUpperCase()} · {item.voice_name} ·{" "}
                            {new Date(item.created_at).toLocaleString()}
                          </small>
                        </span>
                        <span>
                          估算 {formatCharacters(item.azure_billable_chars)}
                          <small>
                            提交 {formatCharacters(item.submitted_billable_characters ?? 0)}
                          </small>
                          {(item.provider_reported_chars ?? 0) > 0 && (
                            <small>官方 {formatCharacters(item.provider_reported_chars ?? 0)}</small>
                          )}
                        </span>
                      </button>
                      {expandedLedgerJobId === item.job_id && (
                        <div className="ledger-events">
                          {ledgerEvents.map((event) => (
                            <div className="ledger-event" key={event.id}>
                              <span>{event.scope}</span>
                              <span>{event.mode.toUpperCase()}</span>
                              <span>
                                {event.mode === "adjustment"
                                  ? `${(event.adjustment_characters ?? 0) > 0 ? "+" : ""}${formatCharacters(
                                      event.adjustment_characters ?? 0
                                    )}`
                                  : formatCharacters(event.azure_billable_chars)}
                              </span>
                              <span>
                                {formatCharacters(event.submitted_billable_characters ?? 0)}
                              </span>
                              <span>
                                {(event.provider_reported_chars ?? 0) > 0
                                  ? formatCharacters(event.provider_reported_chars ?? 0)
                                  : "-"}
                              </span>
                              <span>{event.note || event.request_id || "-"}</span>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <p>暂无用量记录。只有实际提交到 Azure 的任务和试听才会计入。</p>
              )}
            </div>
          </div>
        ) : (
          <p>选择一个账号后，这里会显示 Key 脱敏信息、区域和字符消耗。</p>
        )}
      </section>
    </div>
  );
}
