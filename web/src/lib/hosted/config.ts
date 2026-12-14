// Hosted deployment is selected at build time. Local and mock builds retain their existing routes.
export const HOSTED = process.env.NEXT_PUBLIC_HOSTED_MODE === "1";
export const HOSTED_API_URL = ""; // Hosted API must share the dashboard origin; browser cookies are host-only.
