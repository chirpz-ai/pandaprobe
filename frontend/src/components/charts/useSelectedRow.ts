import { useLayoutEffect, useRef } from "react";

export function useSelectedRow(selected: string, selectedIndex: number) {
  const viewport = useRef<HTMLDivElement>(null);
  const header = useRef<HTMLDivElement>(null);
  const activeRow = useRef<HTMLButtonElement>(null);

  // Clearing a filter can move the selected row. Scroll only the list.
  useLayoutEffect(() => {
    const list = viewport.current;
    const row = activeRow.current;
    if (!list || !row || !header.current) return;
    const top = row.offsetTop - header.current.offsetHeight;
    const bottom = row.offsetTop + row.offsetHeight;
    if (top < list.scrollTop) list.scrollTop = top;
    else if (bottom > list.scrollTop + list.clientHeight)
      list.scrollTop = bottom - list.clientHeight;
  }, [selected, selectedIndex]);

  return { viewport, header, activeRow };
}
