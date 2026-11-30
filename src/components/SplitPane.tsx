import { useEffect, useRef, useState, type ReactNode } from "react";

interface SplitPaneProps {
  className?: string;
  storageKey: string;
  primary: ReactNode;
  secondary: ReactNode;
  defaultPrimaryPercent?: number;
  minPrimaryPercent?: number;
  minSecondaryPercent?: number;
  label?: string;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function SplitPane({
  className = "",
  storageKey,
  primary,
  secondary,
  defaultPrimaryPercent = 62,
  minPrimaryPercent = 42,
  minSecondaryPercent = 24,
  label = "调整面板宽度"
}: SplitPaneProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [primaryPercent, setPrimaryPercent] = useState(defaultPrimaryPercent);
  const [collapsed, setCollapsed] = useState(
    () => window.localStorage.getItem(`${storageKey}.collapsed`) === "1"
  );
  const min = minPrimaryPercent;
  const max = 100 - minSecondaryPercent;

  useEffect(() => {
    const stored = window.localStorage.getItem(storageKey);
    const saved = stored?.trim() ? Number(stored) : NaN;
    setPrimaryPercent(clamp(Number.isFinite(saved) ? saved : defaultPrimaryPercent, min, max));
  }, [defaultPrimaryPercent, max, min, storageKey]);

  const commit = (nextValue: number) => {
    const next = clamp(nextValue, min, max);
    setPrimaryPercent(next);
    window.localStorage.setItem(storageKey, String(Math.round(next * 10) / 10));
    if (collapsed) {
      setCollapsed(false);
      window.localStorage.setItem(`${storageKey}.collapsed`, "0");
    }
  };

  const toggleCollapsed = () => {
    setCollapsed((current) => {
      const next = !current;
      window.localStorage.setItem(`${storageKey}.collapsed`, next ? "1" : "0");
      return next;
    });
  };

  const reset = () => {
    setCollapsed(false);
    window.localStorage.setItem(`${storageKey}.collapsed`, "0");
    commit(defaultPrimaryPercent);
  };

  const updateFromClientX = (clientX: number) => {
    const rect = containerRef.current?.getBoundingClientRect();
    if (!rect || rect.width <= 0) return;
    commit(((clientX - rect.left) / rect.width) * 100);
  };

  const startDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    event.currentTarget.setPointerCapture(event.pointerId);
    updateFromClientX(event.clientX);
  };

  const moveDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
    updateFromClientX(event.clientX);
  };

  const handleKey = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      commit(primaryPercent - 3);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      commit(primaryPercent + 3);
    } else if (event.key === "Home") {
      event.preventDefault();
      commit(min);
    } else if (event.key === "End") {
      event.preventDefault();
      commit(max);
    } else if (event.key === "Enter") {
      event.preventDefault();
      toggleCollapsed();
    }
  };

  return (
    <div
      className={`split-pane ${collapsed ? "is-secondary-collapsed" : ""} ${className}`.trim()}
      ref={containerRef}
      style={{
        gridTemplateColumns: collapsed
          ? "minmax(0, 1fr) 10px 0"
          : `${primaryPercent}% 10px minmax(0, 1fr)`
      }}
    >
      <div className="split-pane-primary">{primary}</div>
      <div
        aria-label={label}
        aria-orientation="vertical"
        aria-valuemax={max}
        aria-valuemin={min}
        aria-valuenow={Math.round(primaryPercent)}
        aria-valuetext={collapsed ? "次要面板已折叠" : `主面板 ${Math.round(primaryPercent)}%`}
        className="split-pane-separator"
        onDoubleClick={reset}
        onKeyDown={handleKey}
        onPointerDown={startDrag}
        onPointerMove={moveDrag}
        role="separator"
        tabIndex={0}
        title="拖动或方向键调整；Enter 折叠；双击重置"
      />
      <div className="split-pane-secondary">{secondary}</div>
    </div>
  );
}
