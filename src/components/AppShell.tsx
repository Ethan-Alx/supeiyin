import {
  Bell,
  ChevronLeft,
  ChevronRight,
  CircleHelp,
  ClipboardList,
  Gauge,
  Home,
  Mic2,
  FileText,
  Settings,
  UserRound,
  Volume2,
} from "lucide-react";
import type { ReactNode } from "react";

import type { AzureAccount } from "../types";

export type NavKey =
  | "workbench"
  | "tasks"
  | "subtitles"
  | "accounts"
  | "voices"
  | "settings"
  | "diagnostics";

const navItems: { key: NavKey; label: string; icon: typeof Home }[] = [
  { key: "workbench", label: "工作台", icon: Home },
  { key: "tasks", label: "任务", icon: ClipboardList },
  { key: "subtitles", label: "字幕", icon: FileText },
  { key: "accounts", label: "账号", icon: UserRound },
  { key: "voices", label: "音色", icon: Mic2 },
  { key: "settings", label: "设置", icon: Settings },
  { key: "diagnostics", label: "诊断", icon: Gauge },
];

interface AccountHealthView {
  tone: string;
  label: string;
  detail: string;
}

export function AppShell({
  activeNav,
  accountHealth,
  appVersion,
  children,
  jobCount,
  loading,
  onHelp,
  onNavChange,
  onNotifications,
  onToggleSidebar,
  queuedCount,
  runningCount,
  selectedAccount,
  sidebarCollapsed,
  toast,
}: {
  activeNav: NavKey;
  accountHealth: AccountHealthView;
  appVersion: string;
  children: ReactNode;
  jobCount: number;
  loading: boolean;
  onHelp: () => void;
  onNavChange: (key: NavKey) => void;
  onNotifications: () => Promise<void>;
  onToggleSidebar: () => void;
  queuedCount: number;
  runningCount: number;
  selectedAccount?: AzureAccount;
  sidebarCollapsed: boolean;
  toast: string;
}) {
  return (
    <div
      className={sidebarCollapsed ? "app-shell sidebar-collapsed" : "app-shell"}
    >
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">
            <Volume2 size={20} aria-hidden />
          </div>
          <div>
            <div className="brand-title">速配音</div>
            <div className="brand-subtitle">Azure 长文配音</div>
          </div>
        </div>
        <nav className="nav-list" aria-label="主导航">
          {navItems.map((item) => {
            const Icon = item.icon;
            const selected = activeNav === item.key;
            return (
              <button
                className={selected ? "nav-item is-active" : "nav-item"}
                key={item.key}
                onClick={() => onNavChange(item.key)}
                title={item.label}
                type="button"
              >
                <Icon size={20} aria-hidden />
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>
        <div className="sidebar-footer">
          <button
            className="collapse-button"
            onClick={onToggleSidebar}
            type="button"
          >
            {sidebarCollapsed ? (
              <ChevronRight size={16} aria-hidden />
            ) : (
              <ChevronLeft size={16} aria-hidden />
            )}
            <span>{sidebarCollapsed ? "展开" : "收起"}</span>
          </button>
          <span>版本 {appVersion}</span>
        </div>
      </aside>

      <main className="main">
        <header className="topbar">
          <div className="account-pill">
            <UserRound size={20} aria-hidden />
            <span>当前账号：</span>
            <strong>{selectedAccount?.display_name ?? "未配置"}</strong>
          </div>
          <div className="connection-pill ok">
            <span className="status-dot" />
            <span>
              {selectedAccount ? "本地服务已连接" : "等待配置账号"}
              {selectedAccount ? `（${selectedAccount.region}）` : ""}
            </span>
          </div>
          {selectedAccount ? (
            <div className={`connection-pill ${accountHealth.tone}`}>
              <span className="status-dot" />
              <span title={accountHealth.detail}>{accountHealth.label}</span>
            </div>
          ) : null}
          <div className="topbar-actions">
            <button
              aria-label="通知"
              className="icon-button"
              onClick={() => void onNotifications()}
              type="button"
            >
              <Bell size={20} />
            </button>
            <button
              aria-label="帮助"
              className="icon-button"
              onClick={onHelp}
              type="button"
            >
              <CircleHelp size={20} />
            </button>
          </div>
        </header>

        <section
          className={
            activeNav === "workbench"
              ? "content workbench-content"
              : "content page-content"
          }
        >
          {children}
        </section>

        <footer className="statusbar">
          <span>{loading ? "正在刷新资源..." : toast}</span>
          <span>运行中：{runningCount}/5</span>
          <span>排队：{queuedCount}</span>
          <span>任务总数：{jobCount}</span>
        </footer>
      </main>
    </div>
  );
}
