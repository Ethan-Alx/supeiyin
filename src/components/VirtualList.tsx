import {
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode
} from "react";

export function VirtualList<T>({
  ariaLabel,
  className,
  itemHeight,
  items,
  itemKey,
  overscan = 6,
  renderItem
}: {
  ariaLabel: string;
  className?: string;
  itemHeight: number;
  items: T[];
  itemKey: (item: T) => string;
  overscan?: number;
  renderItem: (item: T, index: number, style: CSSProperties) => ReactNode;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(600);

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const updateHeight = () => setViewportHeight(Math.max(itemHeight, viewport.clientHeight));
    updateHeight();
    const observer = new ResizeObserver(updateHeight);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [itemHeight]);

  const start = Math.max(0, Math.floor(scrollTop / itemHeight) - overscan);
  const visibleCount = Math.ceil(viewportHeight / itemHeight) + overscan * 2;
  const end = Math.min(items.length, start + visibleCount);
  const visibleItems = items.slice(start, end);

  return (
    <div
      aria-label={ariaLabel}
      aria-rowcount={items.length}
      className={className}
      onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}
      ref={viewportRef}
      role="rowgroup"
    >
      <div className="virtual-list-spacer" style={{ height: items.length * itemHeight }}>
        {visibleItems.map((item, offset) => {
          const index = start + offset;
          return (
            <div
              className="virtual-list-item"
              key={itemKey(item)}
              role="row"
              style={{
                height: itemHeight - 8,
                position: "absolute",
                top: index * itemHeight,
                width: "100%"
              }}
            >
              {renderItem(item, index, { height: itemHeight - 8 })}
            </div>
          );
        })}
      </div>
    </div>
  );
}
