import type { MetadataRoute } from "next";

/** The main pages and the organizations are open. Closed: the API, and the
 *  same pages under a query (every window, category, sort and page of a list),
 *  which a crawler could walk forever and would draw anew each night. */
export default function robots(): MetadataRoute.Robots {
  return {
    rules: {
      userAgent: "*",
      allow: "/",
      disallow: ["/api/", "/graph?", "/forum?", "/forum/leaderboards?", "/feed?", "/about/numbers?", "/entity/*?"],
    },
  };
}
