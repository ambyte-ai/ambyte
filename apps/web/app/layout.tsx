import { ClerkProvider } from "@clerk/nextjs";
import { dark } from "@clerk/themes";
import { connection } from "next/server";
import { ConfigProvider } from "@/context/config-context";
import "./global.css";

export default async function RootLayout({
	children,
}: {
	children: React.ReactNode;
}) {
	// Render per request, so that settings come from the running container and not from the build
	await connection();
	const config = {
		apiUrl: process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/v1",
		ingestApiUrl:
			process.env.NEXT_PUBLIC_INGEST_API_URL || "http://localhost:8001",
	};

	return (
		<ClerkProvider
			publishableKey={process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY}
			afterSignOutUrl="/sign-in"
			appearance={{
				baseTheme: dark,
				variables: { colorPrimary: "#0ea5e9" }, // Cyan-500 (Ambyte Brand)
			}}
		>
			<html lang="en" className="dark">
				<body className="bg-background text-foreground min-h-screen">
					<ConfigProvider config={config}>{children}</ConfigProvider>
				</body>
			</html>
		</ClerkProvider>
	);
}
