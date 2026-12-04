import Link from "next/link";

// "/" is redirected to /activity in next.config.ts. This page only shows if that redirect is removed.
export default function Home() {
  return (
    <Link href="/activity" className="underline">
      Open Agent activity
    </Link>
  );
}
