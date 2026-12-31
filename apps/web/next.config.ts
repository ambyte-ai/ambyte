import type { NextConfig } from "next";
import { version } from "./package.json";

const nextConfig: NextConfig = {
	output: "standalone",
	// The only image is the logo, so skip on-the-fly optimization and its native library (sharp),
	// which would also tie the build to one CPU architecture.
	images: { unoptimized: true },
	outputFileTracingExcludes: {
		"*": ["node_modules/@img/**", "node_modules/sharp/**"],
	},
	env: {
		NEXT_PUBLIC_APP_VERSION: `v${version}`,
	},
};

export default nextConfig;
