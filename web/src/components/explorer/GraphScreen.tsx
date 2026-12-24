"use client";

import { useCallback, useRef, useState } from "react";
import type { Flows } from "@/lib/flows";
import { UrlSearch } from "../UrlSearch";
import { Explorer } from "./Explorer";

/** The explorer, started from the address. The server draws the default view
 *  of the window; the rest of the address is known only here. A real
 *  navigation (a link, the command palette) starts the explorer afresh; its
 *  own edits to the address do not. */
export function GraphScreen({ initial }: { initial: Flows }) {
  const [nav, setNav] = useState<{ search: string | null; n: number }>({ search: null, n: 0 });
  const written = useRef<string | null>(null);
  const onWrite = useCallback((search: string) => {
    written.current = search;
  }, []);
  const onChange = useCallback((search: string) => {
    if (search === written.current) return;
    written.current = null;
    // With nothing in the address the view on screen is already the right one.
    setNav((was) => ({ search, n: was.search === null && !search ? 0 : was.n + 1 }));
  }, []);
  return (
    <>
      <UrlSearch onChange={onChange} />
      <Explorer key={nav.n} initial={initial} search={nav.search} onWrite={onWrite} />
    </>
  );
}
