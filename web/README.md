# flock web

The Next.js site. See "Web UI" in the repository README for how to run it.

- `src/app/` pages: landing (`home/`), `/forum`, `/forum/leaderboards`, `/graph`, `/entity/[id]`, `/feed`, `/about/numbers`. Their folders end in a parameter the address does not show: see "Caching" below
- `src/app/forum/` the Forum: the signals dashboard. `src/app/forum/leaderboards/` the full rankings
- `src/app/error.tsx` what a page shows when the API did not answer and no earlier copy is stored; `src/app/robots.ts` what crawlers may walk
- `src/app/about/numbers/` "About the numbers": what each figure means and what it leaves out, from `GET /api/signals/definitions`
- `src/app/globals.css` the color tokens for dark (the default), paper and Classic (which also has a paper grain), the money chart's category colors, and the shared classes: type roles (`.page-title`, `.panel-title`, `.lede`, `.name`, `.figure`, `.reading`, `.caption`, `.label`, `.ui-link`, `.money`, `.delta`), controls (`.btn`, `.seg`, `.field`, `.chip`, `.check`), tables (`.ledger`), floating surfaces (`.surface`, `.tip`) and art (`.art`)
- `public/art/` the engraving pack, resized to `.webp` by `scripts/build-art.py`, in two tones: `on-dark/` and `on-light/`; and `classic/`, the painted art that only the Classic mode shows
- `src/lib/art.ts` the catalog of those files (sizes, widths), the Classic art's own list, and which medallion a category family gets
- `src/components/Art.tsx` art building blocks: one engraving in the tone that suits the mode (with, for a few pictures on the landing page, a painted twin that Classic shows instead), a painted picture only Classic has, a medallion as a small category icon, the empty-state vignette
- `src/components/Nav.tsx` the top bar: the links, the sample-data mark, the watchlist count, and the Display menu (dark, paper or Classic, motion on or off)
- `src/components/Hero.tsx`, `hero.css` the landing scene: one still engraving along the bottom, the headline, the caption and legend for the birds. Classic's painted variant (sky, scene, boats, leafy frame) is in the same markup, chosen in CSS by `data-theme="classic"`
- `src/components/HeroBoats.tsx` the two boats on the hero's lake: both bob and the sailboat drifts across (CSS, in `hero.css`), paused while the hero is off screen or the tab is hidden, and still when motion is off
- `src/components/HeroParallax.tsx` Classic's scroll parallax: the painted sky and the leafy frame drift as the hero scrolls away (off in Dark and Paper, and when motion is off)
- `src/components/Flock.tsx` the murmuration (boids drawn from sprite strips, `src/lib/sprites.ts`): award birds in the accent, solicitation birds in the text color (in Classic, the painted strips). It belongs to the landing hero: it scrolls with the scene, leaves over the last 30% of the hero's scroll, and is not drawn anywhere else. With the hero's two boats, it is the only ambient motion on the site
- `src/components/landing/StarHero.tsx`, `landing.css` the landing page's second screen: the star chart (real arcs, hover to read one, the copper ones open their source record), the words and the narrated tour beside it, and the feed of the newest awards
- `src/components/landing/Sections.tsx` the landing page under the hero: three ways into the graph (thumbnails drawn from the same data), top recipients, companies per mission
- `src/lib/rewrites.ts` which stored page each address gets; `src/lib/server.ts` the server's requests to the API, and how long a page is kept; `src/lib/server.test.ts` tests of both
- `src/components/UrlSearch.tsx` reading the query string in the browser, and links that change only it; `LinkWait.tsx` dims a link while its page is on the way
- `src/lib/flows.test.ts` unit tests of the tally and the three layouts (`pnpm test`, vitest)
- `src/lib/starChart.ts` the star chart's geometry: agencies on the limb, missions as sectors, companies as stars, placed by rank and a hash of the id
- `src/components/CommandPalette.tsx` Cmd+K: find a company or an agency (`/api/search`) and open its constellation, or jump to a view
- `src/components/Footer.tsx` the one-line footer; on the landing page the terrace engraving sits behind it (in Classic, the painted terrace)
- `src/lib/flows.ts` the explorer's data layer: the types of `GET /api/flows`, the filters, the tally every view draws (`buildModel`), the headline, and the fixed layouts of the Sankey and the constellation
- `src/components/explorer/GraphScreen.tsx` starts the explorer from the address, and afresh on every real navigation
- `src/components/explorer/Explorer.tsx` the `/graph` screen: holds the window, view, selection and filters (all in the address), and lays out the rail, the view, the timeline strip and the inspector
- `src/components/explorer/FlowView.tsx` the flow: Agency → Mission → Recipient as a Sankey with hatched bands; select a node, hover a band, open the folded tail
- `src/components/explorer/ConstellationView.tsx` one company's or agency's neighborhood on two fixed rings, the rest ghosted; click to re-center
- `src/components/explorer/Timeline.tsx` award ticks, the brush (drag, or arrow keys on its handles), solicitation diamonds; one row as a strip, a row per mission as the Timeline view
- `src/components/explorer/FilterRail.tsx`, `Inspector.tsx` the filters on the left; on the right the selection's totals, breakdowns and award records, each linked to its source
- `src/components/explorer/parts.tsx` shared pieces: the hatch pattern, tick ring and diamond, the tooltip, the width measure, the "last visit" record
- `src/components/explorer/explorer.css` the explorer's styles (prefix `ex-`)
- `src/lib/store.tsx` what lives in the browser: the mode (dark, paper or Classic), the motion switch, and the watchlist's pins
- `src/lib/signals.ts` types for the signals API (`/api/signals/*`), the windows and wording helpers
- `src/components/Signals.tsx` shared pieces of the signals pages: panel, change against the prior period, rank change, organization link, stage dots, the "data through" line, loading rows
- `src/components/SignalFilters.tsx` the window and category controls, kept in the URL (`?window=&tag=`)
- `src/components/SeriesChart.tsx` one series as a thin line in the text color, used as a sparkline
- `src/components/forum/` the Forum's panels and the data they load; `MoneyByFamily.tsx` and `MoneyBar.tsx` are "Where the money went", `ForumGutters.tsx` the engraved figures in the margins
- `src/components/forum/JustAnnounced.tsx` contracts announced but not on USAspending yet, on the Forum and on company pages; `src/lib/announced.ts` how their values are worded. They are in no total, and never in the accent color, which means dollars awarded
- `src/components/leaderboards/` the leaderboards: the tabs, each board's columns, the ledger table, the URL state (`view.ts`), and the request for the rows (`answer.ts`), which the server makes for the usual order and the browser (`Leaderboards.tsx`) for any other sort or page
- `src/components/EntitySignals.tsx` the signals row on the entity page: 90-day dollars, rank, stage reached, time since the last award
- `src/components/FlightPath.tsx` the entity page's path to production: one line, four stages, the time between them
- `src/lib/tags.ts` the autonomy categories and their plain-English names

## Caching

The data changes once a night, so a page is drawn once and stored (ISR), and
after that the CDN serves it without running a function.

- A page may not read `searchParams`, cookies or headers: that would run a
  function on every view. Query values that choose what the server draws
  (`window`, `tag`, `tab`) are turned into path segments by the rewrites in
  `src/lib/rewrites.ts`. Unknown values and parameters get the default page. A
  new window, tab or category must be added there (a test checks it).
- Everything else in the address is read in the browser: the graph's view, focus
  and filters, and a leaderboard's sort and page, whose rows it asks the API for.
- Nothing is drawn during `next build`, where the API cannot be reached: every
  page has a parameter and an empty `generateStaticParams`, so its first visit
  after a deploy draws it.
- `serverGet` throws when the API fails, so a page without its data is never
  stored: the last good copy stays up, or the visitor sees `error.tsx`.
- `serverTry` is for a panel the page can do without (the announced contracts):
  if it fails, the page is drawn without it and kept for fifteen minutes only.
- A page is kept until the next nightly load should be in (10:00 UTC). If that
  load is late, it is redrawn every hour or so until it arrives. A copy older
  than two days is redrawn before it is served (`expireTime`).
- Links outside the top bar have `prefetch={false}`: a prefetch of a page not
  stored yet would draw it.

Use `pnpm build && pnpm start` to see this (`x-nextjs-cache` in the response);
`pnpm dev` draws every page on every request.

Stylesheets beside components (`hero.css`, `landing/landing.css`, `explorer/explorer.css`, `footer.css`, `forum/forum.css`) are
plain CSS with prefixed class names. CSS Modules are not available here, because
`next.config.ts` sends every `.css` file through the Tailwind loader.

`API_URL` (default `http://127.0.0.1:8000`) is where the FastAPI service runs.
