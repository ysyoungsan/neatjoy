import type { NextConfig } from "next";

import { createSecurityHeaders } from "./lib/security/headers";

const nextConfig: NextConfig = {
  agentRules: false,
  devIndicators: false,
  poweredByHeader: false,
  experimental: {
    agentUpgrade: false,
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: createSecurityHeaders(process.env.NODE_ENV),
      },
    ];
  },
};

export default nextConfig;
