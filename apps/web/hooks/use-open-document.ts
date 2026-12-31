import { useAuth } from "@clerk/nextjs";
import { useCallback, useState } from "react";
import { toast } from "sonner";
import { useConfig } from "@/context/config-context";
import { useProject } from "@/context/project-context";

/**
 * Opens an uploaded source document (s3://bucket/{project}/{job}.pdf) in a new tab.
 *
 * Object storage is private, so the file is fetched through the Ingest API with
 * the user's credentials instead of being linked to directly.
 */
export function useOpenDocument() {
	const { getToken } = useAuth();
	const { projectId } = useProject();
	const { ingestApiUrl } = useConfig();
	const [isOpening, setIsOpening] = useState(false);

	const openDocument = useCallback(
		async (uri: string) => {
			// Must be opened synchronously in the click handler or popup blockers reject it
			const tab = window.open("", "_blank");
			setIsOpening(true);

			try {
				const token = await getToken();
				const headers = new Headers({ Authorization: `Bearer ${token}` });
				if (projectId) headers.set("X-Ambyte-Project-Id", projectId);

				const baseUrl = ingestApiUrl.replace(/\/v1\/?$/, "");
				const key = uri.replace(/^s3:\/\/[^/]+\//, "");

				const response = await fetch(`${baseUrl}/v1/documents/${key}`, {
					headers,
				});
				if (!response.ok) {
					throw new Error(
						response.status === 404
							? "This document is no longer available."
							: "Could not open the document.",
					);
				}

				const file = new Blob([await response.arrayBuffer()], {
					type: "application/pdf",
				});
				const url = URL.createObjectURL(file);
				if (tab) {
					tab.location.href = url;
				} else {
					window.location.href = url;
				}
				// Leave the new tab enough time to load before releasing the memory
				setTimeout(() => URL.revokeObjectURL(url), 60_000);
			} catch (err) {
				tab?.close();
				toast.error(
					err instanceof Error ? err.message : "Could not open the document.",
				);
			} finally {
				setIsOpening(false);
			}
		},
		[getToken, projectId, ingestApiUrl],
	);

	return { openDocument, isOpening };
}
