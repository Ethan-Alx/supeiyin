import {
  Bell,
  ChevronLeft,
  ChevronRight,
  CircleHelp,
  ClipboardList,
  Gauge,
  PanelsTopLeft,
  Mic2,
  FileText,
  Settings,
  UserRound,
  AudioLines,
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

const navItems: { key: NavKey; label: string; icon: typeof PanelsTopLeft }[] = [
  { key: "workbench", label: "工作台", icon: PanelsTopLeft },
  { key: "tasks", label: "任务", icon: ClipboardList },
  { key: "subtitles", label: "字幕", icon: FileText },
  { key: "voices", label: "音色", icon: Mic2 },
  { key: "accounts", label: "账号", icon: UserRound },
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
  manuscriptName,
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
  manuscriptName: string;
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
        <nav className="nav-list" aria-label="主导航">
          <div className="nav-heading">制作</div>
          {navItems.map((item) => {
            const Icon = item.icon;
            const selected = activeNav === item.key;
            return (
              <button
                className={selected ? "nav-item is-active" : "nav-item"}
                key={item.key}
                aria-label={item.label}
                aria-current={selected ? "page" : undefined}
                data-section={item.key}
                onClick={() => onNavChange(item.key)}
                title={item.label}
                type="button"
              >
                <Icon size={20} aria-hidden />
                <span>{item.key === "voices" ? "音色库" : item.label}</span>
              </button>
            );
          })}
        </nav>
        <div className="sidebar-footer">
          <button
            className="collapse-button"
            aria-label={sidebarCollapsed ? "展开导航" : "收起导航"}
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

        <header className="topbar">
          <div className="brand">
            <div className="brand-mark"><AudioLines size={21} aria-hidden /></div>
            <div className="brand-title">速配音</div>
          </div>
          <div className="studio-path">
            {navItems.find(item => item.key === activeNav)?.label}
            {activeNav === "workbench" && <><span>/</span><strong>{manuscriptName || "新建任务"}</strong></>}
          </div>
          {selectedAccount ? (
            <div className={`connection-pill ${accountHealth.tone}`}>
              <span className="status-dot" />
              <span title={accountHealth.detail}>{accountHealth.label}</span>
            </div>
          ) : null}
          <button className="account-pill" type="button" onClick={() => onNavChange("accounts")}
            title={selectedAccount?.region ?? "配置 Azure 账号"}>
            <UserRound size={16} aria-hidden />
            <strong>{selectedAccount?.display_name ?? "添加账号"}</strong>
            <ChevronRight size={14} aria-hidden />
          </button>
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
      <main className="main">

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
          <span role="status" title={toast}>{loading ? "正在刷新资源..." : toast}</span>
          {selectedAccount && <span>{selectedAccount.region}</span>}
          <span>运行中：{runningCount}/5</span>
          <span>排队：{queuedCount}</span>
          <span>任务总数：{jobCount}</span>
        </footer>
      </main>
    </div>
  );
}
