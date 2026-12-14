"use client";
import { useCallback, useEffect, useState } from "react";
import { ApiError } from "@/lib/api-error";
import { safeWhatsAppUrl } from "@/lib/assisted";
import { hostedClient as client } from "@/lib/hosted/runtime";
import { hostedActions } from "@/lib/hosted/actions";
import { HostedAvailabilityNotice } from "./availability";
import { clearRecovery, readRecovery, saveRecovery } from "@/lib/hosted/recovery";
import type { Approval, Audit, Contact, Decision, Job, Link, ManualSent, Membership, OwnerContact, Permission, Registration, Review, Session } from "@/lib/hosted/types";
import type { AgentRun, AgentStep } from "@/lib/types";

const input = "w-full rounded border px-3 py-2 bg-white text-slate-950";
const button = "rounded bg-emerald-700 px-4 py-2 text-white disabled:opacity-50 hover:bg-emerald-800";
const secondary = "rounded border px-4 py-2 hover:bg-slate-100 disabled:opacity-50";
const terminal = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
const message = (error: unknown) => error instanceof ApiError ? `${error.message} (${error.status})` : error instanceof Error ? error.message : String(error);
const auditDetail = (detail: Audit["detail"]) => Object.entries(detail ?? {}).map(([key, value]) => `${key}: ${String(value)}`).join(", ");
const scoped = <T,>(method: string, path: string, body?: unknown) => client.request<T>(method, path, body, { workspace: true, timeoutMs: 15000 });

export function HostedDashboard() {
  const [session, setSession] = useState<Session | null>(client.session);
  const [switching, setSwitching] = useState(client.switching);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState("");
  const [tab, setTab] = useState<"activity" | "contacts" | "approvals">("activity");
  useEffect(() => client.subscribe(() => { setSession(client.session); setSwitching(client.switching); setError(""); }), []);
  useEffect(() => { client.restore().catch(e => setError(message(e))).finally(() => setReady(true)); }, []);
  const active = session?.memberships.find(m => m.workspace_id === session.selected_workspace_id);
  const choose = async (id: string) => { setError(""); try { await client.select(id); setTab("activity"); } catch (e) { setError(message(e)); } };
  return <div className="w-full min-h-screen bg-slate-50 text-slate-900">
    <header className="border-b bg-white px-4 py-3 flex flex-wrap items-center gap-3">
      <strong className="text-xl">UdyogSaathi</strong><span className="text-sm text-slate-600">Hosted workspace</span>
      {session && <div className="ml-auto flex flex-wrap items-center gap-2"><span>{session.user.username}</span>
        <button className={secondary} onClick={() => client.logout().catch(e => setError(message(e)))}>Log out</button></div>}
    </header>
    <main className="mx-auto max-w-5xl p-4 sm:p-6 space-y-4">
      <HostedAvailabilityNotice />
      {error && <p role="alert" className="rounded border border-red-300 bg-red-50 p-3">{error} <button className="underline" onClick={() => client.restore().catch(e => setError(message(e)))}>Refresh session</button></p>}
      {!ready ? <p role="status">Restoring session…</p> : !session ? <Access onLogin={() => setError("")} /> : <>
        <section className="rounded border bg-white p-4 space-y-2"><h1 className="text-2xl font-bold">Workspace</h1>
          <label className="block">Selected business
            <select className={input} value={session.selected_workspace_id ?? ""} onChange={e => void choose(e.target.value)}>
              <option value="" disabled>Choose a workspace</option>
              {session.memberships.filter(m => m.state === "active").map(m => <option key={m.workspace_id} value={m.workspace_id}>{m.unit_name} ({m.kind}, {m.role})</option>)}
            </select></label>
          {active && <p>{active.unit_name} · {active.kind} workspace · {active.role} · verification: {active.verification === "not_applicable" ? "not applicable" : `${active.verification} (mock check only)`}</p>}
          {active?.kind === "trial" && <p className="rounded bg-amber-50 p-2 text-amber-900">Fictional trial data. No actual outbound actions are available.</p>}
          {!active && <p>Select an active workspace to continue.</p>}
        </section>
        {active && !switching && <div key={`${active.workspace_id}:${client.epoch}`}>
          <nav aria-label="Workspace sections" className="flex flex-wrap gap-2 mb-4">
            <button className={tab === "activity" ? button : secondary} onClick={() => setTab("activity")}>Agent activity</button>
            {active.role === "owner" && <button className={tab === "contacts" ? button : secondary} onClick={() => setTab("contacts")}>Contacts</button>}
            {active.role === "owner" && <button className={tab === "approvals" ? button : secondary} onClick={() => setTab("approvals")}>Approvals</button>}
          </nav>
          {tab === "activity" && <Activity userId={session.user.user_id} workspaceId={active.workspace_id} />}
          {tab === "contacts" && active.role === "owner" && <Contacts trial={active.kind === "trial"} />}
          {tab === "approvals" && active.role === "owner" && <Approvals member={active} onContacts={() => setTab("contacts")} />}
        </div>}
        {switching && <p role="status">Switching workspace…</p>}
      </>}
    </main>
  </div>;
}

function Access({ onLogin }: { onLogin: () => void }) {
  const [mode, setMode] = useState<"login" | "business" | "trial">("login");
  const [registration, setRegistration] = useState<Registration | null>(null);
  const [username, setUsername] = useState(""); const [password, setPassword] = useState("");
  const [unit, setUnit] = useState(""); const [city, setCity] = useState(""); const [gstin, setGstin] = useState("");
  const [busy, setBusy] = useState(false); const [note, setNote] = useState("");
  useEffect(() => { client.request<Registration>("GET", "/auth/registration").then(setRegistration).catch(e => setNote(message(e))); }, []);
  const submit = async (e: React.FormEvent) => { e.preventDefault(); setBusy(true); setNote(""); try {
    if (mode === "login") { await client.login(username, password); onLogin(); }
    else { await client.request("POST", "/auth/register", { kind: mode, username, password, ...(mode === "business" ? { business: { unit_name: unit, ...(city ? { city } : {}), ...(gstin ? { gstin } : {}) } } : {}) }); setMode("login"); setPassword(""); setNote("Registration complete. Log in to select your workspace. Business verification is a mock format check only."); }
  } catch (err) { setNote(message(err)); } finally { setBusy(false); } };
  return <section className="mx-auto max-w-md rounded border bg-white p-5 space-y-4"><h1 className="text-2xl font-bold">{mode === "login" ? "Log in" : mode === "trial" ? "Create fictional trial" : "Register business"}</h1>
    <div className="flex flex-wrap gap-2"><button className={secondary} onClick={() => setMode("login")}>Login</button>
      {registration?.enabled && registration.kinds.includes("business") && <button className={secondary} onClick={() => setMode("business")}>Business registration</button>}
      {registration?.enabled && registration.kinds.includes("trial") && <button className={secondary} onClick={() => setMode("trial")}>Try fictional sample</button>}</div>
    {mode !== "login" && <p className="text-sm text-amber-900">Business verification is a mock format check only; it does not verify documents or registry records. Trial data is fictional.</p>}
    <form onSubmit={submit} className="space-y-3"><label className="block">Username<input className={input} value={username} onChange={e => setUsername(e.target.value)} required autoComplete="username" /></label>
      <label className="block">Password<input className={input} type="password" value={password} onChange={e => setPassword(e.target.value)} required minLength={mode === "login" ? undefined : 10} autoComplete={mode === "login" ? "current-password" : "new-password"} /></label>
      {mode === "business" && <><label className="block">Unit name<input className={input} value={unit} onChange={e => setUnit(e.target.value)} required /></label><label className="block">City (optional)<input className={input} value={city} onChange={e => setCity(e.target.value)} /></label><label className="block">GSTIN (optional, format only)<input className={input} value={gstin} onChange={e => setGstin(e.target.value)} /></label></>}
      <button disabled={busy} className={button}>{busy ? "Please wait…" : mode === "login" ? "Log in" : "Create account"}</button></form>
    {note && <p role="status" className="rounded bg-slate-100 p-2">{note}</p>}</section>;
}

function Activity({ userId, workspaceId }: { userId: string; workspaceId: string }) {
  const [text, setText] = useState(""); const [submission, setSubmission] = useState<{ text: string | null; key: string } | null>(null);
  const [job, setJob] = useState<Job | null>(null); const [busy, setBusy] = useState(false); const [error, setError] = useState("");
  const [runs, setRuns] = useState<AgentRun[]>([]); const [steps, setSteps] = useState<AgentStep[]>([]); const [selectedRun, setSelectedRun] = useState<string | null>(null);
  useEffect(() => { const timer = setTimeout(() => {
    try { const saved = readRecovery(window.sessionStorage, userId, workspaceId); if (!saved) return;
      setSubmission({ text: null, key: saved.key });
      if (saved.jobId) void scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(saved.jobId)}`).then(setJob).catch(e => setError(`Could not restore job status: ${message(e)}. No job was resubmitted.`));
      else setError("A previous submission may have been admitted. Re-enter its exact original text, then retry with its preserved key. Nothing was resubmitted automatically.");
    } catch (e) { setError(message(e)); }
  }, 0); return () => clearTimeout(timer); }, [userId, workspaceId]);
  const refreshRuns = useCallback(async () => { const epoch = client.epoch; const value = await scoped<AgentRun[]>("GET", "/runs"); if (client.isCurrent(epoch)) setRuns(value); }, []);
  useEffect(() => { const timer = setTimeout(() => { void refreshRuns().catch(e => setError(message(e))); }, 0); return () => clearTimeout(timer); }, [refreshRuns]);
  const showRun = async (id: string) => { setSelectedRun(id); setSteps([]); try { const epoch = client.epoch; const value = await scoped<AgentStep[]>("GET", `/runs/${encodeURIComponent(id)}/steps`); if (client.isCurrent(epoch)) setSteps(value); } catch (e) { setError(message(e)); } };
  const submit = async (e: React.FormEvent) => { e.preventDefault(); if (!text.trim() || busy) return;
    if (submission && submission.text !== null && submission.text !== text.trim()) { setError("An earlier submission may have been admitted. Restore its exact text and retry with the same key, or review its job first."); return; }
    const intended = submission ?? { text: text.trim(), key: crypto.randomUUID() };
    try { saveRecovery(window.sessionStorage, userId, workspaceId, { key: intended.key, jobId: null }); }
    catch { setError("Session storage is unavailable. Submission is paused because its retry key could be lost on reload."); return; }
    setSubmission({ text: text.trim(), key: intended.key }); setBusy(true); setError("");
    try { const admitted = await scoped<Job>("POST", "/hosted/agent/jobs", { text: text.trim(), idempotency_key: intended.key }); setJob(admitted);
      try { saveRecovery(window.sessionStorage, userId, workspaceId, { key: intended.key, jobId: admitted.job_id }); } catch { setError("Job admitted, but its ID could not be saved for reload recovery. Keep this page open and note the job ID."); }
    } catch (err) { if (err instanceof ApiError && err.status === 409) setSubmission({ text: null, key: intended.key }); setError(`${message(err)} Retry keeps the same submission key. Check job status if an ID was returned.`); }
    finally { setBusy(false); }
  };
  const jobId = job?.job_id, jobState = job?.state;
  useEffect(() => { if (!jobId || !jobState || terminal.has(jobState)) return; let alive = true; let attempts = 0; const epoch = client.epoch;
    const tick = async () => { if (!alive || attempts++ >= 60) { if (alive) setError("Automatic status checks stopped. Use Check status; no new job was created."); return; } try { const latest = await scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(jobId)}`); if (alive && client.isCurrent(epoch)) { setJob(latest); setError(""); if (terminal.has(latest.state)) return; } } catch (err) { if (alive && client.isCurrent(epoch)) setError(`Status unavailable: ${message(err)}. No new job was created.`); }
      if (alive) timer = setTimeout(tick, 3000); }; let timer = setTimeout(tick, 3000); return () => { alive = false; clearTimeout(timer); }; }, [jobId, jobState]);
  const cancel = async () => { if (!job) return; try { setJob(await scoped<Job>("POST", `/hosted/agent/jobs/${encodeURIComponent(job.job_id)}/cancel`)); } catch (err) { setError(message(err)); } };
  const check = async () => { if (!job) return; try { setJob(await scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(job.job_id)}`)); setError(""); } catch (err) { setError(message(err)); } };
  return <section className="rounded border bg-white p-4 space-y-3"><h2 className="text-xl font-semibold">Agent job</h2><p>Type an instruction.</p>
    <form onSubmit={submit} className="space-y-2"><label className="block">Instruction<textarea className={input} value={text} onChange={e => setText(e.target.value)} required maxLength={3000} rows={3} /></label>
      <button className={button} disabled={busy || !text.trim()}>{busy ? "Submitting…" : submission && !job ? "Retry same submission" : "Submit job"}</button></form>
    {job && terminal.has(job.state) && <button className={secondary} onClick={() => { clearRecovery(window.sessionStorage, userId, workspaceId); setSubmission(null); setJob(null); setText(""); setError(""); }}>Start a new job</button>}
    {submission && !job && <p className="text-sm text-amber-900">Retry uses the preserved key. After a reload, re-enter the exact original instruction. A different text will be refused by the server; no new key is generated.</p>}
    {error && <p role="alert" className="text-red-800">{error}</p>}
    {job && <div className="rounded bg-slate-100 p-3 space-y-2"><p>Job {job.job_id}: <strong>{job.state}</strong>{job.cancel_requested && " · cancellation requested"}</p><p>Attempts: {job.attempts} · quota units used: {job.quota_used}</p>
      {job.error && <p role="alert">{job.error}</p>}{job.result_run_id && <button className="underline" onClick={() => showRun(job.result_run_id!)}>Show result run {job.result_run_id}</button>}
      <div className="flex gap-2"><button className={secondary} onClick={check}>Check status</button>{!terminal.has(job.state) && <button className={secondary} onClick={cancel}>Cancel job</button>}</div></div>}
    <div className="border-t pt-3 space-y-2"><div className="flex justify-between"><h3 className="font-semibold">Workspace runs</h3><button className={secondary} onClick={() => refreshRuns().catch(e => setError(message(e)))}>Refresh</button></div>
      {runs.length === 0 && <p>No runs yet.</p>}{runs.map(run => <button key={run.id} className="block underline text-left" onClick={() => showRun(run.id)}>{run.id} · {run.status} · {run.final_text ?? "See steps"}</button>)}
      {selectedRun && <div className="rounded bg-slate-100 p-3"><h4 className="font-semibold">Run {selectedRun}</h4>{steps.length === 0 ? <p>No steps yet.</p> : <ol className="list-decimal pl-5">{steps.map(step => <li key={step.idx}>{step.summary}</li>)}</ol>}</div>}</div>
  </section>;
}

function Contacts({ trial }: { trial: boolean }) {
  const [items, setItems] = useState<Contact[]>([]); const [selected, setSelected] = useState<Contact | null>(null);
  const [more, setMore] = useState(false);
  const [owner, setOwner] = useState<OwnerContact | null>(null); const [ownerPhone, setOwnerPhone] = useState("");
  const [name, setName] = useState(""); const [type, setType] = useState<Contact["type"]>("buyer");
  const [phone, setPhone] = useState(""); const [region, setRegion] = useState(""); const [city, setCity] = useState("");
  const [attested, setAttested] = useState<Record<string, boolean>>({}); const [note, setNote] = useState(""); const [busy, setBusy] = useState(false);
  const refresh = useCallback(async () => { const epoch = client.epoch; const [contacts, ownerContact] = await Promise.all([scoped<Contact[]>("GET", "/contacts?limit=100&offset=0"), scoped<OwnerContact>("GET", "/contacts/owner")]);
    if (client.isCurrent(epoch)) { setItems(contacts); setMore(contacts.length === 100); setOwner(ownerContact); setOwnerPhone(ownerContact.phone ?? ""); } }, []);
  const loadMore = async () => { try { const epoch = client.epoch; const page = await scoped<Contact[]>("GET", `/contacts?limit=100&offset=${items.length}`); if (client.isCurrent(epoch)) { setItems(current => [...current, ...page]); setMore(page.length === 100 && items.length + page.length <= 10000); } } catch (e) { setNote(message(e)); } };
  useEffect(() => { const timer = setTimeout(() => { void refresh().catch(e => setNote(message(e))); }, 0); return () => clearTimeout(timer); }, [refresh]);
  const read = async (id: string) => { setNote(""); try { const contact = await scoped<Contact>("GET", `/contacts/${encodeURIComponent(id)}`); setSelected(contact); setName(contact.name); setPhone(contact.phone ?? ""); setCity(contact.city ?? ""); setRegion(""); } catch (e) { setNote(message(e)); setSelected(null); } };
  const save = async (e: React.FormEvent) => { e.preventDefault(); setBusy(true); setNote(""); try { const body = selected
    ? { expected_revision: selected.revision, name, phone: phone || null, city: city || null, ...(region ? { region } : {}) }
    : { name, type, phone: phone || null, city: city || null, ...(region ? { region } : {}) };
    const contact = await scoped<Contact>(selected ? "PATCH" : "POST", selected ? `/contacts/${encodeURIComponent(selected.id)}` : "/contacts", body);
    setSelected(contact); setAttested(s => ({ ...s, [contact.id]: false })); await refresh(); setNote("Contact saved. Phone format does not verify identity or consent.");
  } catch (err) { const problem = message(err); if (err instanceof ApiError && (err.status === 409 || err.status === 404) && selected) await read(selected.id); setNote(`${problem} The latest contact was loaded; review it before saving again.`); } finally { setBusy(false); } };
  const permission = async (contact: Contact, attest: boolean) => { setBusy(true); setNote(""); try { const result = await scoped<Permission>("PUT", `/contacts/${encodeURIComponent(contact.id)}/permission`, { attest, expected_revision: contact.revision }); setAttested(s => ({ ...s, [contact.id]: result.owner_attested })); setNote(result.owner_attested ? "You attested recipient permission. This is your statement, not independent consent verification." : `Permission withdrawn. ${result.invalidated_authorizations} pending authorization(s) invalidated.`); }
    catch (err) { const problem = message(err); if (err instanceof ApiError && err.status === 409) await read(contact.id); setNote(`${problem} Review the current revision.`); } finally { setBusy(false); } };
  const saveOwner = async (e: React.FormEvent) => { e.preventDefault(); setBusy(true); try { const value = await scoped<OwnerContact>("PATCH", "/contacts/owner", { phone: ownerPhone || null, ...(region ? { region } : {}) }); setOwner(value); setNote("Workspace owner business contact saved. Phone ownership was not verified."); } catch (err) { setNote(message(err)); } finally { setBusy(false); } };
  return <section className="rounded border bg-white p-4 space-y-4"><h2 className="text-xl font-semibold">Contacts · owner only</h2><p className="text-sm">Numbers are format checked only. Recipient identity and consent are not independently verified. Enter an international number or a national number with an ISO region.</p>
    {note && <p role="status" className="rounded bg-slate-100 p-2">{note}</p>}
    <div className="grid gap-4 md:grid-cols-[1fr_2fr]"><div><h3 className="font-semibold">Contacts</h3>{items.length === 0 && <p>No contacts yet.</p>}<ul>{items.map(item => <li key={item.id}><button className="w-full text-left underline py-1" onClick={() => read(item.id)}>{item.name} · {item.type}</button></li>)}</ul>{more && <button className={secondary} onClick={loadMore}>Load more</button>}<button className={secondary} onClick={() => { setSelected(null); setName(""); setPhone(""); setCity(""); setRegion(""); }}>New contact</button><button className={secondary + " ml-2"} onClick={() => refresh().catch(e => setNote(message(e)))}>Refresh</button></div>
      <form onSubmit={save} className="space-y-2"><h3 className="font-semibold">{selected ? `Edit ${selected.name}` : "New contact"}</h3><label className="block">Name<input className={input} value={name} onChange={e => setName(e.target.value)} required /></label>
        {!selected && <label className="block">Category<select className={input} value={type} onChange={e => setType(e.target.value as Contact["type"])}><option value="buyer">Buyer</option><option value="supplier">Supplier</option><option value="transporter">Transporter</option></select></label>}
        <label className="block">Phone (optional)<input className={input} type="tel" value={phone} onChange={e => setPhone(e.target.value)} /></label><label className="block">ISO region for national number (optional)<input className={input} value={region} onChange={e => setRegion(e.target.value.toUpperCase())} maxLength={2} placeholder="IN" /></label><label className="block">City (optional)<input className={input} value={city} onChange={e => setCity(e.target.value)} /></label>
        <button className={button} disabled={busy}>Save contact</button>{selected && <p className="text-sm">Revision: {selected.revision}</p>}</form></div>
    {selected && !trial && <div className="border-t pt-3 space-y-2"><h3 className="font-semibold">WhatsApp recipient permission</h3><p>The owner must attest that this recipient agreed to WhatsApp contact. The app cannot verify it. Editing this contact withdraws any earlier permission.</p><div className="flex gap-2"><button className={button} disabled={busy || !selected.phone} onClick={() => permission(selected, true)}>Attest permission</button><button className={secondary} disabled={busy} onClick={() => permission(selected, false)}>Withdraw permission</button></div>{attested[selected.id] && <p role="status">Owner attestation recorded.</p>}</div>}
    <div className="border-t pt-3"><h3 className="font-semibold">Workspace owner business contact</h3>{trial ? <p>Trial workspaces cannot set an outbound owner number.</p> : <form onSubmit={saveOwner} className="flex flex-wrap gap-2 items-end"><label>Phone<input className={input} type="tel" value={ownerPhone} onChange={e => setOwnerPhone(e.target.value)} /></label><button className={button} disabled={busy}>Save owner contact</button></form>}{owner && <p className="text-sm">Current: {owner.phone ?? "none"}. Identity and consent are unverified.</p>}</div>
  </section>;
}

function Approvals({ member, onContacts }: { member: Membership; onContacts: () => void }) {
  const [items, setItems] = useState<Approval[]>([]); const [review, setReview] = useState<Review | null>(null);
  const [audit, setAudit] = useState<Audit[]>([]); const [link, setLink] = useState<Link | null>(null);
  const [decision, setDecision] = useState<Decision | null>(null); const [reported, setReported] = useState<ManualSent | null>(null);
  const [note, setNote] = useState(""); const [busy, setBusy] = useState(false);
  const actions = hostedActions(member, review, audit);
  const refresh = useCallback(async () => { const epoch = client.epoch; const [pending, approved, rejected] = await Promise.all(["pending", "approved", "rejected"].map(status => scoped<Approval[]>("GET", `/approvals?status=${status}`)));
    if (client.isCurrent(epoch)) setItems([...pending, ...approved, ...rejected]); }, []);
  useEffect(() => { const timer = setTimeout(() => { void refresh().catch(e => setNote(message(e))); }, 0); return () => clearTimeout(timer); }, [refresh]);
  const inspect = async (id: string) => { setNote(""); setReview(null); setLink(null); setDecision(null); setReported(null); const epoch = client.epoch;
    try { const [r, events] = await Promise.all([scoped<Review>("GET", `/hosted/approvals/${encodeURIComponent(id)}/review`), scoped<Audit[]>("GET", `/hosted/approvals/${encodeURIComponent(id)}/audit`)]); if (client.isCurrent(epoch)) { setReview(r); setAudit(events); } }
    catch (err) { if (client.isCurrent(epoch)) setNote(message(err)); } };
  const decide = async (approved: boolean) => { if (!review) return; setBusy(true); setNote(""); try { const result = await scoped<Decision>("POST", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/decide`, { approved, expected_review: review.review_revision, note: null }); setDecision(result); await inspect(review.approval_id); await refresh(); setNote(approved ? "Approved. Nothing was sent by the app. Request a WhatsApp link only when ready." : "Rejected. Nothing was sent."); }
    catch (err) { setNote(`${message(err)} Review the stored state before another decision.`); await inspect(review.approval_id); } finally { setBusy(false); } };
  const getLink = async () => { if (!review) return; setBusy(true); setLink(null); try { const result = await scoped<Link>("POST", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/whatsapp-link`); if (!safeWhatsAppUrl(result.url)) throw new Error("Unexpected link destination; nothing was opened."); setLink(result); setAudit(await scoped<Audit[]>("GET", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/audit`)); setNote("Link prepared. Opening it is a separate owner action and does not prove sending."); }
    catch (err) { setNote(`${message(err)} Authorization may have been invalidated; review again.`); await inspect(review.approval_id); } finally { setBusy(false); } };
  const confirm = async () => { if (!review) return; setBusy(true); try { const result = await scoped<ManualSent>("POST", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/manual-sent`); setReported(result); setLink(null); setNote(result.after_invalidation ? "Owner reported sending after authorization was invalidated. This is recorded, not provider verified." : "Owner reported sending. Provider delivery is not verified."); await refresh(); }
    catch (err) { setNote(message(err)); } finally { setBusy(false); } };
  return <section className="rounded border bg-white p-4 space-y-4"><h2 className="text-xl font-semibold">Approvals · owner only</h2><p>Review the exact recipient and message. Approval never sends it. WhatsApp must be opened and sent by the owner.</p>
    {note && <p role="status" className="rounded bg-slate-100 p-2">{note}</p>}
    <button className={secondary} onClick={() => refresh().catch(e => setNote(message(e)))}>Refresh approvals</button>
    {items.length === 0 && <p>No approvals found.</p>}
    <ul className="space-y-2">{items.map(item => <li key={item.id} className="border rounded p-2 flex justify-between gap-2"><span>{item.action} · {item.status} · {item.delivery_status ?? "no delivery record"}</span><button className={secondary} onClick={() => inspect(item.id)}>Review</button></li>)}</ul>
    {review && <div className="border-t pt-4 space-y-3"><h3 className="text-lg font-semibold">Exact review · {review.status}</h3>
      <p>Recipient: {review.recipient ? `${review.recipient.name} (${review.recipient.phone})` : "none"}</p>
      <div><p>Message:</p><pre className="whitespace-pre-wrap break-words rounded bg-slate-100 p-3">{review.preview_text}</pre></div>
      <p>Recipient permission: {review.recipient_permission ? "owner attested" : "not attested"}. Guardrail status: {review.can_approve ? "ready for owner decision" : review.refusal ?? "not ready"}. The attestation is not independent consent verification.</p>
      {review.refusal === "recipient permission required" && <button className={secondary} onClick={onContacts}>Open contacts to attest permission</button>}
      {review.status === "pending" && <div className="flex gap-2"><button className={button} disabled={busy || !actions.approve} onClick={() => decide(true)}>Approve reviewed revision</button><button className={secondary} disabled={busy || !actions.reject} onClick={() => decide(false)}>Reject</button></div>}
      {member.kind === "trial" && <p>Fictional trial: approval and outbound actions are unavailable. Rejection remains available.</p>}
      {actions.requestLink && <div className="space-y-2"><button className={secondary} disabled={busy} onClick={getLink}>Request WhatsApp link</button>
        {link && <div className="rounded bg-amber-50 p-3 space-y-2"><p>To {link.recipient.name} ({link.recipient.phone_masked}). The app has sent nothing.</p><button className={button} onClick={() => { const url = safeWhatsAppUrl(link.url); setLink(null); if (url) window.open(url, "_blank", "noopener,noreferrer"); }}>Open WhatsApp</button><p>Opening the link does not prove the message was sent.</p></div>}
        {!link && <p>Request a fresh link for another opening. Only report sending after you have pressed Send yourself.</p>}
        {actions.reportSent && <button className={secondary} disabled={busy} onClick={confirm}>I sent it in WhatsApp</button>}</div>}
      {decision && <p>Decision: {decision.status}; {decision.delivery_status ?? "no delivery"}; provider verified: no.</p>}
      {reported && <p>Owner report: {reported.delivery_status}; provider verified: no.</p>}
      <h4 className="font-semibold">Audit</h4>{audit.length === 0 ? <p>No audit events.</p> : <ul>{audit.map((event, i) => <li key={i}>{event.at} · {event.event} · {auditDetail(event.detail)}</li>)}</ul>}
    </div>}
  </section>;
}
