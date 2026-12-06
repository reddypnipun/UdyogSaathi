// TEMPORARY mocks for the Day 3 costing and settings screens (mock mode only). No web/mock file exists yet for
// POST /enquiries, GET /enquiries/{id}/price or GET/PUT /settings; shapes are from shared/models.py and
// docs/CONTRACTS.md. Listed for Nipun in docs/progress/Priyanshu.md.
//
// mock-price-table.json was generated once by engine.price_check() on web/mock/enquiry_result.json with the
// default Settings, every Rs 0.50 from 107 to 149 (plus the floor, suggested and stretch prices). The mock /price
// answers with the nearest row: a lookup, not maths. It does not react to mock settings changes.
import priceTable from "./mock-price-table.json";
import type { EnquiryCreated, PricePoint, Settings } from "./types";

class MockHttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

let mockSettings: Settings = {
  floor_pct: "0.15",
  cushion_pct: "0.02",
  target_pct: "0.20",
  stretch_pct: "0.25",
  buffer_volatile: "0.03",
  buffer_verbal_freight: "0.05",
  draft_wastage: "0.05",
  cost_of_money: "0.18",
  owner_phone: "91******0000", // masked, as the API returns it
};

function nearestPoint(p: number): PricePoint {
  let best = priceTable[0];
  for (const row of priceTable) if (Math.abs(Number(row.price) - p) < Math.abs(Number(best.price) - p)) best = row;
  return best as PricePoint;
}

// Same messages as the Settings validator in shared/models.py, so the 422 path can be shown on mocks.
function checkSettings(s: Settings) {
  const floor = Number(s.floor_pct);
  const cushion = Number(s.cushion_pct);
  if (!(floor >= 0 && floor <= 0.6))
    throw new MockHttpError(422, `Value error, floor_pct must be between 0 and 60% (0 to 0.60), got ${s.floor_pct}`);
  if (!(cushion >= 0 && cushion <= 0.1))
    throw new MockHttpError(422, `Value error, cushion_pct must be between 0 and 10% (0 to 0.10), got ${s.cushion_pct}`);
  if (Number(s.target_pct) <= floor)
    throw new MockHttpError(422, `Value error, target_pct (${s.target_pct}) must be above floor_pct (${s.floor_pct})`);
}

// Returns undefined when the path is not one of these, so api.ts falls through to its other mocks.
export function mockCosting(method: string, url: URL, body: unknown): { value: unknown } | { error: MockHttpError } | undefined {
  const p = url.pathname;
  try {
    if (method === "POST" && p === "/enquiries") return { value: { enquiry_id: "enq_demo", run_id: "run_7" } satisfies EnquiryCreated };
    if (method === "GET" && /^\/enquiries\/[^/]+\/price$/.test(p)) {
      const price = Number(url.searchParams.get("p"));
      if (!(price > 0)) throw new MockHttpError(422, "price must be above 0");
      return { value: nearestPoint(price) };
    }
    if (method === "GET" && p === "/settings") return { value: mockSettings };
    if (method === "PUT" && p === "/settings") {
      // Like the API: owner_phone cannot be changed here, whatever the body says.
      const next = { ...mockSettings, ...(body as Partial<Settings>), owner_phone: mockSettings.owner_phone };
      checkSettings(next);
      mockSettings = next;
      return { value: mockSettings };
    }
  } catch (e) {
    if (e instanceof MockHttpError) return { error: e };
    throw e;
  }
  return undefined;
}
