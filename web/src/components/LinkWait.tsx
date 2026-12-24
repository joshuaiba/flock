"use client";

import { useLinkStatus } from "next/link";

/** Inside a <Link>: dims it while its page is on the way (`.link-wait` in
 *  globals.css). Most pages come from the cache at once; the first visitor to
 *  one waits while it is drawn. */
export function LinkWait() {
  const { pending } = useLinkStatus();
  return <span hidden className="link-wait" data-pending={pending || undefined} />;
}
