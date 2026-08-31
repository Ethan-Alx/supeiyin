import type { UserPreferences } from "../../preferences";

export function SettingsPage({
  onClearBatchCapabilityCache,
  onPreferencesChange,
  preferences
}: {
  onClearBatchCapabilityCache: () => Promise<void>;
  onPreferencesChange: (preferences: UserPreferences) => void;
  preferences: UserPreferences;
}) {
  const updatePreference = (next: Partial<UserPreferences>) => {
    onPreferencesChange({ ...preferences, ...next });
  };
  return (
    <section className="workspace-panel page-panel full-span">
      <div className="panel-title-row">
        <div>
          <h1>设置</h1>
          <p>这些设置会立即影响本机工作流；不会上传到 Azure，也不会改变历史任务。</p>
        </div>
      </div>
      <div className="settings-grid">
        <div className="settings-card">
          <h2>工作流偏好</h2>
          <label className="settings-field">
            <span>任务刷新间隔</span>
            <div className="settings-inline-control">
              <input
                min={1.5}
                max={15}
                step={0.5}
                type="number"
                value={preferences.pollIntervalSeconds}
                onChange={(event) =>
                  updatePreference({ pollIntervalSeconds: Number(event.target.value) })
                }
              />
              <em>秒</em>
            </div>
            <small>任务很多或电脑负载高时可调大；默认 2.5 秒。</small>
          </label>
          <label className="toggle-row">
            <input
              checked={preferences.notificationsEnabled}
              onChange={(event) => updatePreference({ notificationsEnabled: event.target.checked })}
              type="checkbox"
            />
            <span>
              <strong>任务完成时允许系统通知</strong>
              <small>应用不在前台时，完成或失败会弹出系统通知并标记窗口标题。</small>
            </span>
          </label>
          <label className="toggle-row">
            <input
              checked={preferences.taskDetailOpenByDefault}
              onChange={(event) => updatePreference({ taskDetailOpenByDefault: event.target.checked })}
              type="checkbox"
            />
            <span>
              <strong>进入任务页时默认展开任务详情</strong>
              <small>关闭后任务页优先给列表留空间，详情可手动打开。</small>
            </span>
          </label>
        </div>
        <div className="settings-card">
          <h2>运行参数说明</h2>
          <dl className="settings-definition-list">
            <dt>同 Key 并发任务</dt>
            <dd>sidecar 默认 gate：global 5 / per-key 5 / per-key requests 5。</dd>
            <dt>Batch 下载连接</dt>
            <dd>全局 Range 连接预算 32，单任务按可用预算动态分配。</dd>
            <dt>字幕输出</dt>
            <dd>配音任务只保留合并音频和 SRT；仅匹配字幕任务只输出 SRT。</dd>
          </dl>
        </div>
        <div className="settings-card">
          <h2>维护工具</h2>
          <p>Batch 能力缓存按账号、region、音色和输出格式实测保存。换账号或遇到 Azure 策略变化时可手动清理。</p>
          <button className="secondary-button" onClick={() => void onClearBatchCapabilityCache()} type="button">
            清除 Batch 能力缓存
          </button>
        </div>
      </div>
    </section>
  );
}
