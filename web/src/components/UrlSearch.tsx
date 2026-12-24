"use client";

import { useSearchParams } from "next/navigation";
import { useLayoutEffect } from "react";

// The pages are drawn without knowing the query string (src/lib/rewrites.ts),
// so what depends on it is settled in the browser, with these two pieces.

/** Reports the query string ("a=1&b=2") after the page's HTML has been taken
 *  over, and again whenever it changes: links, back and forward, pushState. */
export function UrlSearch({ onChange }: { onChange: (search: string) => void }) {
  const search = useSearchParams().toString();
  // Before the browser paints, so arriving by a link never flashes the default view.
  useLayoutEffect(() => onChange(search), [search, onChange]);
  return null;
}

/** A link to the page already on screen with another query string. It changes
 *  the address and nothing else, so the server is not asked for anything. It
 *  is still a real link: it can be copied or opened in a new tab. */
export function QueryLink({
  href,
  className,
  children,
}: {
  href: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <a
      href={href}
      rel="nofollow"
      className={className}
      onClick={(e) => {
        if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        window.history.pushState(null, "", href);
        const hash = href.split("#")[1];
        if (hash) document.getElementById(hash)?.scrollIntoView();
      }}
    >
      {children}
    </a>
  );
}
