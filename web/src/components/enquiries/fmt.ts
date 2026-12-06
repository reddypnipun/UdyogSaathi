// Display helpers for the costing screens only (no business maths: values come from the API as strings).
export function rs(v: string | number | null | undefined): string {
  if (v === null || v === undefined || v === "") return "not given";
  const n = Number(v);
  if (Number.isNaN(n)) return String(v);
  return `Rs ${n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

// "0.1552" -> "15.5%" (unit change for display only)
export function pct(v: string | null | undefined): string {
  if (v === null || v === undefined || v === "") return "not given";
  const n = Number(v);
  if (Number.isNaN(n)) return String(v);
  return `${(n * 100).toLocaleString("en-IN", { maximumFractionDigits: 1 })}%`;
}
