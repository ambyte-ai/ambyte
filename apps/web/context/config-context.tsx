"use client";

import { createContext, type ReactNode, useContext } from "react";

export interface PublicConfig {
	/** Control Plane base URL, including the version (e.g. http://localhost:8000/v1) */
	apiUrl: string;
	/** Ingest API base URL, without the version (e.g. http://localhost:8001) */
	ingestApiUrl: string;
}

const ConfigContext = createContext<PublicConfig | null>(null);

/**
 * Hands deployment settings from the server to the browser.
 *
 * NEXT_PUBLIC_* variables must not be read in client code: they would be fixed at
 * build time, and the published image has to work for every deployment.
 */
export function ConfigProvider({
	config,
	children,
}: {
	config: PublicConfig;
	children: ReactNode;
}) {
	return (
		<ConfigContext.Provider value={config}>{children}</ConfigContext.Provider>
	);
}

export function useConfig(): PublicConfig {
	const config = useContext(ConfigContext);
	if (!config) {
		throw new Error("useConfig must be used within a ConfigProvider");
	}
	return config;
}
