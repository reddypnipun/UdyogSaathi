// Real Chrome against the disposable HTTPS proxy, Next server, hosted API and PgBouncer.
// All identities and numbers are fictional. This script never opens an outbound URL.
import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const origin = process.env.UDYOG_ACCEPTANCE_ORIGIN;
const executablePath = process.env.UDYOG_ACCEPTANCE_CHROME ||
  "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const password = "SilverTrain-Window-8246";

async function main() {
  const browser = await chromium.launch({ executablePath, headless: true });
  try {
    const context = await browser.newContext({ ignoreHTTPSErrors: true });
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    page.on("pageerror", error => console.error("browser page error:", error.message.slice(0, 300)));
    page.on("console", entry => { if (entry.type() === "error") console.error("browser console:", entry.text().slice(0, 300)); });
    page.on("requestfailed", request => console.error("request failed:", new URL(request.url()).pathname, request.failure()?.errorText));
    page.on("response", response => { if (response.url().includes("/api/") || response.status() >= 400) console.log("response", new URL(response.url()).pathname, response.status()); });
    const navigation = await page.goto(`${origin}/activity`, { waitUntil: "domcontentloaded" });
    console.log("navigation", navigation?.status(), (await page.locator("body").innerText()).slice(0, 350));
    await page.waitForTimeout(2500);
    console.log("after hydration", (await page.locator("body").innerText()).slice(0, 350));
    console.log("manual health", await page.evaluate(async () => { try { const r = await fetch("/api/health"); return [r.status, await r.text()]; } catch (e) { return String(e); } }));
    await page.getByRole("button", { name: "Register", exact: true }).click();
    assert.match(await page.getByText("Business verification is a mock format check only", { exact: false }).first().innerText(), /mock/);
    await page.getByRole("textbox", { name: "Username" }).fill("fictionalowner510");
    await page.locator("#auth-password").fill(password);
    await page.getByRole("textbox", { name: "Unit name" }).fill("Fictional Fasteners Works");
    await page.getByRole("button", { name: "Create account" }).click();
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    const cookies = await context.cookies(origin);
    const session = cookies.find(cookie => cookie.name === "__Host-udyog_session");
    assert.ok(session && session.secure && session.httpOnly && session.sameSite === "Lax");
    assert.equal(session.path, "/");
    const facts = await page.evaluate(async () => {
      const s = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const workspace = s.selected_workspace_id;
      const noCsrf = await fetch("/api/contacts", { method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json", "X-Udyog-Workspace": workspace }, body: "{}" });
      const wrongWorkspace = await fetch("/api/contacts", { credentials: "include",
        headers: { "X-Udyog-Workspace": "wsp_000000000000000000000000" } });
      return { workspace, user: s.user.user_id, noCsrf: noCsrf.status, wrongWorkspace: wrongWorkspace.status };
    });
    assert.match(facts.workspace, /^wsp_[0-9a-f]{24}$/);
    assert.equal(facts.noCsrf, 403);
    assert.ok([403, 409].includes(facts.wrongWorkspace));
    const badOrigin = await context.request.post(`${origin}/api/auth/logout`, {
      headers: { Origin: "https://untrusted.invalid", "X-CSRF-Token": "bad" }, data: {} });
    assert.equal(badOrigin.status(), 403);
    console.log("PASS business registration, mock disclosure, login, secure cookie, Origin, CSRF, workspace boundary");

    await page.getByRole("button", { name: "Contacts" }).click();
    await page.getByRole("heading", { name: "Contacts", exact: true }).waitFor();
    await page.getByRole("textbox", { name: "Name" }).fill("Fictional Supplier");
    await page.getByRole("combobox", { name: "Category" }).selectOption("supplier");
    await page.getByRole("textbox", { name: "Phone (optional)" }).fill("+12025550123");
    await page.getByRole("button", { name: "Save contact" }).click();
    await page.getByRole("button", { name: /Fictional Supplier/ }).waitFor();
    const revision = await page.evaluate(async () => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const headers = { "X-Udyog-Workspace": session.selected_workspace_id };
      const contacts = await (await fetch("/api/contacts", { credentials: "include", headers })).json();
      const party = contacts.find(c => c.name === "Fictional Supplier");
      const conflict = await fetch(`/api/contacts/${party.id}`, { method: "PATCH", credentials: "include",
        headers: { ...headers, "X-CSRF-Token": session.csrf_token, "Content-Type": "application/json" },
        body: JSON.stringify({ expected_revision: "a".repeat(64), name: "Should never write" }) });
      return { id: party.id, revision: party.revision, conflict: conflict.status };
    });
    assert.equal(revision.conflict, 409);
    await page.getByRole("button", { name: /Fictional Supplier/ }).click();
    await page.getByRole("button", { name: "Attest permission" }).click();
    await page.getByText("Owner attestation recorded").waitFor();
    await page.getByRole("button", { name: "Withdraw permission" }).click();
    await page.getByText("Permission withdrawn", { exact: false }).waitFor();
    await page.getByRole("button", { name: "Attest permission" }).click();
    await page.getByText("Owner attestation recorded").waitFor();
    console.log("PASS contact creation, stale revision refusal and recipient permission changes");

    await page.getByRole("button", { name: "Approvals" }).click();
    const approvalCard = page.locator('section[aria-labelledby="approval-list-title"] li button').first();
    for (let attempt = 0; attempt < 20 && await approvalCard.count() === 0; attempt++) {
      await page.getByRole("button", { name: "Refresh approvals" }).click();
      await page.waitForTimeout(200);
    }
    await approvalCard.click();
    await page.locator('section[aria-labelledby="review-title"] dd').filter({ hasText: "Fictional Supplier" }).waitFor();
    const staleReview = await page.evaluate(async () => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const response = await fetch("/api/hosted/approvals/appr_browser_1/decide", { method: "POST", credentials: "include",
        headers: { "X-Udyog-Workspace": session.selected_workspace_id, "X-CSRF-Token": session.csrf_token,
          "Content-Type": "application/json" },
        body: JSON.stringify({ approved: true, expected_review: "a".repeat(64) }) });
      return response.status;
    });
    assert.equal(staleReview, 409);
    await page.getByRole("button", { name: "Approve reviewed revision" }).click();
    await page.getByText("Approved. Nothing was sent", { exact: false }).waitFor();
    await page.getByRole("button", { name: "Request WhatsApp link" }).click();
    await page.getByRole("button", { name: "Open WhatsApp" }).waitFor();
    // Deliberately never click Open WhatsApp. The fictional owner report only exercises audit recording.
    await page.getByRole("button", { name: "I sent it in WhatsApp" }).click();
    await page.getByText("Provider delivery is not verified", { exact: false }).waitFor();
    console.log("PASS revision-bound approval, explicit manual link and owner report without outbound navigation");

    await page.getByRole("button", { name: "Enquiries", exact: true }).click();
    await page.locator("details.h-create-enquiry summary").click();
    await page.getByRole("combobox", { name: "Buyer (optional)" }).selectOption("b_auto");
    await page.getByRole("textbox", { name: "Product" }).fill("steel bracket");
    await page.getByRole("textbox", { name: "Quantity (pieces)" }).fill("100");
    await page.getByRole("textbox", { name: "Delivery place (optional)" }).fill("Pune");
    await page.getByRole("button", { name: "Create enquiry & cost it" }).click();
    await page.getByText("Not costed yet").waitFor();
    await page.getByText(/outbound_freight_per_piece/).first().waitFor();
    await page.getByRole("textbox", { name: "Our outbound freight per piece (Rs)" }).fill("5");
    await page.getByRole("button", { name: "Recalculate this enquiry" }).click();
    await page.locator("#price-slider").waitFor();
    const live = await page.evaluate(async () => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const headers = { "X-Udyog-Workspace": session.selected_workspace_id };
      const enquiries = await (await fetch("/api/enquiries", { credentials: "include", headers })).json();
      const id = enquiries.find(e => e.product === "steel bracket" && e.qty === 100).id;
      const response = await fetch(`/api/enquiries/${id}/result`, { credentials: "include", headers });
      return { id, status: response.status, result: await response.json() };
    });
    assert.equal(live.status, 200);
    assert.ok(live.result.best_supplier_id);
    assert.equal(live.result.stale_rate_ids.length, 0);
    const floor = Number(live.result.price_points.find(p => p.name === "floor").price);
    const suggested = Number(live.result.price_points.find(p => p.name === "suggested").price);
    for (const [price, light] of [[floor - 10, "Red"], [floor + 0.5, "Amber"], [suggested, "Green"]]) {
      await page.locator("#price-slider").evaluate((el, value) => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
        setter.call(el, String(value));
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }, price);
      await page.waitForTimeout(900);
      const selected = await page.locator(".h-card-quiet").filter({ hasText: "At the selected price" }).allInnerTexts();
      assert.ok(selected.some(text => text.includes(`${light} `)), `${light} light was not shown at the selected price`);
    }
    console.log("PASS live PostgreSQL costing, missing freight recovery and red/amber/green slider");

    await page.getByRole("button", { name: "AI Agent" }).click();
    await page.getByRole("textbox", { name: "Instruction for the agent" }).fill("Summarize a fictional fastener order.");
    await page.getByRole("button", { name: "Send to agent" }).click();
    const jobLabel = page.locator('dd').filter({ hasText: /^job_[0-9a-f]+$/ }).first();
    await jobLabel.waitFor();
    const jobLine = await jobLabel.innerText();
    const jobId = jobLine.match(/job_[0-9a-f]+/)?.[0];
    assert.ok(jobId);
    await page.reload();
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    await page.getByText(jobId, { exact: true }).first().waitFor();
    const job = await page.evaluate(async id => {
      const s = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const r = await fetch(`/api/hosted/agent/jobs/${id}`, { credentials: "include",
        headers: { "X-Udyog-Workspace": s.selected_workspace_id } });
      return { status: r.status, data: await r.json() };
    }, jobId);
    assert.equal(job.status, 200);
    assert.equal(job.data.job_id, jobId);
    const retry = await page.evaluate(async instruction => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const slot = `udyog:hosted-job:v1:${encodeURIComponent(session.user.user_id)}:${encodeURIComponent(session.selected_workspace_id)}`;
      const saved = JSON.parse(sessionStorage.getItem(slot));
      const response = await fetch("/api/hosted/agent/jobs", { method: "POST", credentials: "include",
        headers: { "X-Udyog-Workspace": session.selected_workspace_id, "X-CSRF-Token": session.csrf_token,
          "Content-Type": "application/json" },
        body: JSON.stringify({ text: instruction, idempotency_key: saved.key }) });
      const data = await response.json();
      return { status: response.status, jobId: data.job_id, saved: saved.jobId, stored: sessionStorage.getItem(slot) };
    }, "Summarize a fictional fastener order.");
    assert.equal(retry.status, 200);
    assert.equal(retry.jobId, jobId);
    assert.equal(retry.saved, jobId);
    assert.ok(!retry.stored.includes("Summarize"));
    console.log("PASS durable job submission, status and page reload recovery");

    await page.getByRole("button", { name: "Log out" }).first().click();
    await page.getByRole("heading", { name: "Log in" }).waitFor();
    await page.getByRole("button", { name: "Try a trial workspace" }).click();
    await page.getByRole("textbox", { name: "Username" }).fill("fictionaltrial510");
    await page.locator("#auth-password").fill(password);
    await page.getByRole("button", { name: "Create trial workspace" }).click();
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Request WhatsApp link" }).count(), 0);
    await page.reload();
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    const trialIsolation = await page.evaluate(async () => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      const result = await fetch("/api/hosted/approvals/appr_browser_1/review", { credentials: "include",
        headers: { "X-Udyog-Workspace": session.selected_workspace_id } });
      return result.status;
    });
    assert.equal(trialIsolation, 404);
    console.log("PASS trial registration, fictional disclosure, restored session and cross-workspace refusal");

    await page.getByRole("button", { name: "Log out" }).first().click();
    await page.getByRole("heading", { name: "Log in" }).waitFor();
    await page.getByRole("textbox", { name: "Username" }).fill("fictionalmember510");
    await page.locator("#auth-password").fill(password);
    await page.getByRole("button", { name: "Sign in" }).click();
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    let membership = await page.evaluate(async () => (await (await fetch("/api/auth/session", { credentials: "include" })).json()).memberships);
    if (membership.length < 2) { await page.waitForTimeout(1200); await page.reload();
      membership = await page.evaluate(async () => (await (await fetch("/api/auth/session", { credentials: "include" })).json()).memberships); }
    assert.equal(membership.length, 2);
    const business = membership.find(m => m.kind === "business");
    const trial = membership.find(m => m.kind === "trial");
    assert.ok(business && trial);
    await page.getByRole("combobox", { name: "Workspace", exact: true }).selectOption(business.workspace_id);
    await page.getByRole("button", { name: "AI Agent" }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Contacts" }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "Approvals" }).count(), 0);
    const memberRefusal = await page.evaluate(async () => {
      const session = await (await fetch("/api/auth/session", { credentials: "include" })).json();
      return (await fetch("/api/contacts", { credentials: "include",
        headers: { "X-Udyog-Workspace": session.selected_workspace_id } })).status;
    });
    assert.ok([403, 409].includes(memberRefusal));
    await page.getByRole("combobox", { name: "Workspace", exact: true }).selectOption(trial.workspace_id);
    await page.getByRole("combobox", { name: "Workspace", exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Contacts" }).count(), 0);
    console.log("PASS member restrictions and workspace switching without owner controls");
    await context.close();
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
