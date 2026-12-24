"use client";

import { useEffect, useState } from "react";
import { Empty } from "@/components/Empty";
import { SignalFilters } from "@/components/SignalFilters";
import { clientGet, ofLoad } from "@/lib/api";
import type { Definitions, Page } from "@/lib/signals";
import { UrlSearch } from "../UrlSearch";
import { askBoard, type Answer } from "./answer";
import { BOARDS } from "./boards";
import { Ledger, LedgerSkeleton } from "./Ledger";
import { Tabs } from "./Tabs";
import { BASE, defaultSort, filterParams, parseView, sameSort, tabOf, viewKey, type View } from "./view";

type Rows = Answer<Page<unknown>>;

/** The filters, the tabs and the ledger. The server draws one page per tab,
 *  window and category, with its first rows in the usual order (`first`). The
 *  sort and the page number stay out of the server: there are too many of them
 *  to store a page for each, so the browser reads them from the address and
 *  asks the API for those rows itself. */
export function Leaderboards({ base, first, record }: { base: View; first: Rows; record: Definitions }) {
  const [search, setSearch] = useState("");
  const asked = parseView(Object.fromEntries(new URLSearchParams(search)));
  const tab = tabOf(base.tab);
  const view: View = {
    ...(asked.tab === base.tab ? asked : base),
    tab: base.tab,
    window: base.window,
    // A board that ignores the category still hands it on to the other tabs.
    tag: tab.usesTag ? base.tag : asked.tag,
  };
  const key = viewKey(view);
  const usual = view.page === 1 && sameSort(view, defaultSort(tab));

  // The last rows fetched here, or null in them when the API did not answer.
  const [got, setGot] = useState<{ key: string; rows: Rows | null } | null>(null);
  useEffect(() => {
    if (usual) return;
    const ctl = new AbortController();
    // The same nightly load the page was drawn from, so the rows agree with it.
    askBoard((path) => clientGet(ofLoad(path, record.refreshed_at), ctl.signal), BOARDS[view.tab], view)
      .then((rows) => !ctl.signal.aborted && setGot({ key, rows }))
      .catch(() => !ctl.signal.aborted && setGot({ key, rows: null }));
    return () => ctl.abort();
    // `key` is everything in the view.
  }, [key, usual]);
  const rows = usual ? first : got?.key === key ? got.rows : undefined;

  return (
    <>
      <UrlSearch onChange={setSearch} />
      <div className="mt-6">
        {/* Topics are the categories: the category filter is hidden there,
            but its window links keep the category for the other tabs. */}
        <SignalFilters
          basePath={BASE}
          window={view.window}
          tag={view.tag}
          asOf={view.tab === "topics" ? record.solicitations_as_of : record.as_of}
          of={view.tab === "topics" ? "solicitation" : "award"}
          showTag={tab.usesTag}
          params={filterParams(view)}
        />
        <div className="mt-6">
          <Tabs view={view} />
        </div>
      </div>
      <div className="mt-6">
        {rows ? (
          <Ledger board={BOARDS[view.tab]} view={view} answer={rows} record={record} />
        ) : rows === undefined ? (
          <LedgerSkeleton title={tab.label} />
        ) : (
          <Empty title="Nothing to rank right now">
            The data service is not answering, so there are no figures to show.
          </Empty>
        )}
      </div>
    </>
  );
}
