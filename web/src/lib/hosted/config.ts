// Hosted deployment is selected at build time. Local and mock builds retain their existing routes.
export const HOSTED = process.env.NEXT_PUBLIC_HOSTED_MODE === "1";
export const HOSTED_API_URL = "/api"; // Same-origin server proxy; no internal address enters browser JavaScript.
