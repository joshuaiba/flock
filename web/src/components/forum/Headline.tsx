import { Delta } from "@/components/Signals";
import { money } from "@/lib/format";
import { getRecord } from "@/lib/server";
import { endDay, forSolicitations, periodLabel } from "@/lib/signals";
import { getOverview } from "./data";
import type { PanelProps } from "./shared";
import "./forum.css";

// The top of the Forum: the summary row, four totals in plain figures, each
// with its change against the prior period.

/** One total: what it counts, the figure, and the line under it (the change,
 *  or why there is none). */
function Stat({
  label,
  value,
  money: isMoney = false,
  children,
}: {
  label: string;
  value: string;
  /** the accent: only for dollars awarded */
  money?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div className="forum-kpi">
      <dt className="forum-kpi-label">{label}</dt>
      <dd className={`figure forum-kpi-value ${isMoney ? "money" : ""}`}>{value}</dd>
      <dd className="forum-kpi-delta">{children}</dd>
    </div>
  );
}

/** Total dollars awarded, awards, new entrants and open solicitations in the
 *  window, each against the prior period. */
export async function HeadlineStats({ days, tag }: PanelProps) {
  const [o, defs] = await Promise.all([getOverview(days, tag), getRecord()]);
  // With no solicitation source loaded there is nothing to count: say so,
  // rather than print a zero that looks like a finding.
  const noSolicitations = defs.opportunities === 0;
  // A change in dollars gets no percentage when the prior period is under the
  // baseline (see "About the numbers"); the overview carries no pct of its own.
  const thinPrior = o.prev_amount > 0 && o.prev_amount < defs.min_baseline;
  return (
    <dl className="forum-kpis mt-6">
      <Stat label={`Awarded, ${periodLabel(o)}`} value={money(o.amount)} money>
        <Delta cur={o.amount} prev={o.prev_amount} pct={thinPrior ? null : undefined} env={o} />
      </Stat>
      <Stat label="Awards" value={o.awards.toLocaleString("en-US")}>
        <Delta cur={o.awards} prev={o.prev_awards} env={o} />
      </Stat>
      <Stat label="New entrants" value={o.new_entrants.toLocaleString("en-US")}>
        <Delta cur={o.new_entrants} prev={o.prev_new_entrants} env={o} />
        {/* "New" is new to this record, which starts when the sources do. */}
        <span className="block text-muted">first award in this record</span>
      </Stat>
      {noSolicitations ? (
        <Stat label="Open solicitations" value="—">
          <span className="text-muted">no solicitations on record</span>
        </Stat>
      ) : (
        // Open on the day of the newest solicitation, which is well after the
        // awards' last day: the label names it.
        <Stat label={`Open solicitations, ${endDay(o.solicitations_as_of)}`} value={o.open_solicitations.toLocaleString("en-US")}>
          <Delta cur={o.open_solicitations} prev={o.prev_open_solicitations} env={forSolicitations(o)} point />
        </Stat>
      )}
    </dl>
  );
}
