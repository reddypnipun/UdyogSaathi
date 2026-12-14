// The one error type every screen handles. Its own module so pure modules (and node --test) can use it without
// importing the mock data that api.ts bundles.
// status 0 = the API could not be reached (the request may or may not have arrived); -1 = no answer in time.
export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}
