"use client";

import { Empty } from "@/components/Empty";

/** What a page shows when it could not be drawn: the API did not answer, and
 *  no earlier copy of the page is stored. Nothing of this is cached. */
export default function PageError() {
  return (
    <main className="grid min-h-[80svh] place-items-center pt-20">
      <Empty title="The ledger is closed">
        The data service is not answering.{" "}
        <button type="button" className="ui-link cursor-pointer" onClick={() => window.location.reload()}>
          Try again
        </button>
      </Empty>
    </main>
  );
}
