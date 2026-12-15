// The one error type every screen handles. Its own module so pure modules (and node --test) can use it without
// importing the mock data that api.ts bundles.
// status 0 = the API could not be reached (the request may or may not have arrived); -1 = no answer in time.
// retryAfter is the API's Retry-After for a temporary 429, in seconds (null when the answer carried none).
export class ApiError extends Error {
  status: number;
  retryAfter: number | null;
  constructor(status: number, message: string, retryAfter: number | null = null) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}
