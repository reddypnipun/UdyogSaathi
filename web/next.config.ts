import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  cacheComponents: true,
  partialPrefetching: true,
  // Send "/" to the main demo screen. Done here, not with redirect() in a page,
  // because cacheComponents' instant validation reports redirect() during prerender as an error.
  async redirects() {
    return [{ source: "/", destination: "/activity", permanent: false }];
  },
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
