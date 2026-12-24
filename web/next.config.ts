import type { NextConfig } from "next";
import { PAGE_REWRITES } from "./src/lib/rewrites";

// The FastAPI service (uv run python -m pipeline.api.dev). Server components call
// it directly (src/lib/api.ts). The browser calls same-origin /api/*:
// - On Vercel, vercel.json routes /api/* to the api service before a request
//   reaches Next, so no rewrite of /api is needed here. (The API_URL binding resolves
//   only at request time, so it could not be baked into a rewrite at build time.)
// - Under `pnpm dev` / `pnpm start`, the rewrite below proxies it, so there is no
//   CORS and no public API URL to configure.
const API_URL = process.env.API_URL ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  // Pages are whole and stored (ISR), so `cacheComponents` is off: with it a
  // page may hold a part drawn per request, and that part runs a function on
  // every view. A stored page older than two days is redrawn before it is
  // served, not after, so a seldom visited one never shows last month's data.
  expireTime: 172800,
  async rewrites() {
    return {
      // Before anything else is matched: see src/lib/rewrites.ts.
      beforeFiles: PAGE_REWRITES,
      afterFiles: process.env.VERCEL
        ? []
        : [{ source: "/api/:path*", destination: `${API_URL.replace(/\/$/, "")}/api/:path*` }],
      fallback: [],
    };
  },
  turbopack: {
    rules: {
      // Every .css file goes through Tailwind's loader, by way of a small
      // wrapper that keeps it from serving a stale stylesheet (see the file).
      "*.css": {
        loaders: [require.resolve("./tailwind-loader.cjs")],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
