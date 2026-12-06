// Support chat widget: talks to the FastAPI service. No framework; ~250 lines of strict TypeScript.
// Confirmations are buttons that call /confirm with an Idempotency-Key, so a double click cannot refund twice.

export type Role = "user" | "assistant" | "confirmation" | "system";

export interface Reply {
  role: Role;
  content?: string | null;
  action_id?: string;
  summary?: string;
  details?: string[];
}

export interface Span {
  kind: "llm" | "tool" | "guard";
  name: string;
  latency_ms: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
}

export interface Trace {
  spans: Span[];
  totals: { llm_calls: number; llm_ms: number; tool_calls: number; tool_ms: number; input_tokens: number;
    output_tokens: number; cost_usd: number; guard_flags: number };
}

/** An HTTP failure. The status is kept for the code; the server's body is never shown to the customer. */
export class ApiError extends Error {
  constructor(public status: number) { super(`HTTP ${status}`); }
}

/** What the customer sees when a request fails: plain words, no server internals. */
export function errorText(e: unknown): string {
  const status = e instanceof ApiError ? e.status : 0;
  if (status === 401) return "Your session has expired. Please sign in again.";
  if (status === 409) return "That couldn't be done right now (it may have changed or already been handled). " +
    "Please try again, or ask for a human agent.";
  if (status === 404) return "This conversation is no longer available. Please start a new one.";
  return "Something went wrong on our side. Please try again in a moment.";
}

export interface CardState { action_id: string; summary: string; details?: string[]; status: string }
export interface Conversation { conversation_id: string; state: string; messages: Reply[]; actions?: CardState[] }

/** After a reload: pending cards come back with buttons; the rest come back as their outcome (no buttons). */
export function restoredCards(actions: CardState[] = []): { reply: Reply; done?: string }[] {
  return actions.map((a) => ({
    reply: { role: "confirmation", action_id: a.action_id, summary: a.summary, details: a.details },
    done: a.status === "pending" ? undefined :
      a.status === "executed" ? "sw-card-done" : a.status === "escalated" ? "sw-card-escalated" : "sw-card-declined",
  }));
}

export interface ActionResult { replies: Reply[]; state: string; action?: { status: string } }

export class Api {
  token: string | null = null;
  guestToken: string | null = null;
  constructor(private base: string) {}

  private async call<T>(path: string, init: RequestInit = {}, extra: Record<string, string> = {}): Promise<T> {
    const headers: Record<string, string> = { "content-type": "application/json", ...extra };
    if (this.token) headers["X-Session-Token"] = this.token;
    else if (this.guestToken) headers["X-Guest-Token"] = this.guestToken;
    const r = await fetch(this.base + path, { ...init, headers });
    if (!r.ok) throw new ApiError(r.status);
    return (await r.json()) as T;
  }

  async login(userId: string): Promise<void> {
    const r = await this.call<{ session_token: string }>("/v1/demo/login", {
      method: "POST", body: JSON.stringify({ user_id: userId }) });
    this.token = r.session_token;
  }

  async start(): Promise<{ conversation_id: string; messages: Reply[] }> {
    const c = await this.call<{ conversation_id: string; messages: Reply[]; guest_token?: string }>(
      "/v1/conversations", { method: "POST", body: "{}" });
    if (c.guest_token) this.guestToken = c.guest_token; // a guest conversation is bound to this token
    return c;
  }

  send(cid: string, text: string): Promise<{ replies: Reply[]; state: string }> {
    return this.call(`/v1/conversations/${cid}/messages`, { method: "POST", body: JSON.stringify({ text }) });
  }

  act(cid: string, actionId: string, confirm: boolean, key: string): Promise<ActionResult> {
    const verb = confirm ? "confirm" : "decline";
    return this.call(`/v1/conversations/${cid}/actions/${actionId}/${verb}`, { method: "POST" },
      confirm ? { "Idempotency-Key": key } : {});
  }

  get(cid: string): Promise<Conversation> {
    return this.call(`/v1/conversations/${cid}`);
  }

  trace(cid: string): Promise<Trace> {
    return this.call(`/v1/conversations/${cid}/trace`);
  }
}

/** One idempotency key per action: retries and double clicks reuse it. */
export function idempotencyKey(cid: string, actionId: string): string {
  return `${cid}:${actionId}:confirm`;
}

/** Card style after the server answered: executed, declined, or escalated to a human. */
export function cardClass(confirm: boolean, status?: string): string {
  if (!confirm) return "sw-card-declined";
  return status === "escalated" ? "sw-card-escalated" : "sw-card-done";
}

export function summarizeTrace(t: Trace): string {
  const x = t.totals;
  return `${x.llm_calls} LLM calls · ${(x.llm_ms / 1000).toFixed(1)} s model · ${x.tool_calls} tools · ` +
    `${(x.tool_ms).toFixed(0)} ms tools · ${x.input_tokens + x.output_tokens} tokens · $${x.cost_usd.toFixed(4)}` +
    (x.guard_flags ? ` · ${x.guard_flags} guard flags` : "");
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls: string, text?: string): HTMLElementTagNameMap[K] {
  const e = document.createElement(tag);
  e.className = cls;
  if (text !== undefined) e.textContent = text; // textContent, never innerHTML: model output is untrusted
  return e;
}

export class Widget {
  private cid = "";
  private log: HTMLElement;
  private input: HTMLInputElement;
  private status: HTMLElement;
  private busy = false;

  constructor(private root: HTMLElement, private api: Api, debug = false) {
    root.classList.add("sw");
    const head = el("div", "sw-head");
    head.append(el("span", "sw-dot"), el("span", "sw-title", "Support"));
    this.status = el("span", "sw-status", "connecting…");
    head.append(this.status);
    this.log = el("div", "sw-log");
    const form = el("form", "sw-form");
    this.input = el("input", "sw-input");
    this.input.placeholder = "Ask about an order, a return or an exchange";
    const send = el("button", "sw-send", "Send");
    form.append(this.input, send);
    form.addEventListener("submit", (ev) => { ev.preventDefault(); void this.onSend(); });
    if (debug) { // the trace (latency, tokens, cost) is for the operator demo, not for customers
      const traceBtn = el("button", "sw-trace-btn", "Trace");
      traceBtn.type = "button";
      traceBtn.addEventListener("click", () => void this.showTrace());
      head.append(traceBtn);
    }
    root.append(head, this.log, form);
  }

  async open(userId: string | null): Promise<void> {
    if (userId) await this.api.login(userId);
    this.status.textContent = userId ? `signed in as ${userId}` : "guest (read-only)";
    const slot = userId ? `sw-conversation:${userId}` : null; // signed-in chats resume after a reload
    const saved = slot ? sessionStorage.getItem(slot) : null;
    if (saved) {
      try {
        const c = await this.api.get(saved);
        this.cid = c.conversation_id;
        c.messages.forEach((m) => this.render(m));
        restoredCards(c.actions).forEach(({ reply, done }) => this.render(reply, done));
        this.setState(c.state);
        return;
      } catch { /* gone or not ours any more: start a new one */ }
    }
    const c = await this.api.start();
    this.cid = c.conversation_id;
    if (slot) sessionStorage.setItem(slot, this.cid);
    c.messages.forEach((m) => this.render(m));
  }

  private render(m: Reply, done?: string): void {
    if (m.role === "confirmation" && m.action_id) {
      const card = el("div", "sw-card");
      if (done) card.classList.add(done);
      card.append(el("div", "sw-card-label", "Please confirm"), el("div", "sw-card-body", m.summary ?? ""));
      if (m.details?.length) {
        const ul = el("ul", "sw-card-details");
        m.details.forEach((d) => ul.append(el("li", "sw-card-detail", d)));
        card.append(ul);
      }
      const row = el("div", "sw-card-row");
      const yes = el("button", "sw-yes", "Confirm");
      const no = el("button", "sw-no", "Decline");
      const id = m.action_id;
      yes.addEventListener("click", () => void this.onAction(card, id, true));
      no.addEventListener("click", () => void this.onAction(card, id, false));
      row.append(yes, no);
      if (!done) card.append(row); // an outcome already happened: nothing left to click
      this.log.append(card);
    } else if ((m.role === "user" || m.role === "assistant") && m.content) {
      const transfer = m.content.startsWith("YOU ARE BEING TRANSFERRED");
      this.log.append(el("div", `sw-msg sw-${m.role}${transfer ? " sw-transfer" : ""}`,
        transfer ? "You're being connected to a human agent. Please hold on." : m.content));
    }
    this.log.scrollTop = this.log.scrollHeight;
  }

  private async onSend(): Promise<void> {
    const text = this.input.value.trim();
    if (!text || this.busy) return;
    this.input.value = "";
    this.render({ role: "user", content: text });
    await this.withBusy(async () => {
      const r = await this.api.send(this.cid, text);
      r.replies.forEach((m) => this.render(m));
      this.setState(r.state);
    });
  }

  private async onAction(card: HTMLElement, actionId: string, confirm: boolean): Promise<void> {
    const buttons = card.querySelectorAll("button");
    buttons.forEach((b) => (b.disabled = true));
    const ok = await this.withBusy(async () => {
      const r = await this.api.act(this.cid, actionId, confirm, idempotencyKey(this.cid, actionId));
      card.classList.add(cardClass(confirm, r.action?.status));
      r.replies.forEach((m) => this.render(m));
      this.setState(r.state);
    });
    // a failed request changed nothing on the server (or is safe to retry with the same key): let the customer retry
    if (!ok) buttons.forEach((b) => (b.disabled = false));
  }

  private setState(state: string): void {
    if (state === "handed_off") {
      this.status.textContent = "with a human agent";
      this.root.classList.add("sw-handed-off");
    }
  }

  private async withBusy(fn: () => Promise<void>): Promise<boolean> {
    this.busy = true;
    const typing = el("div", "sw-typing", "…");
    this.log.append(typing);
    try {
      await fn();
      return true;
    } catch (e) {
      this.log.append(el("div", "sw-error", errorText(e)));
      return false;
    } finally {
      typing.remove();
      this.busy = false;
    }
  }

  private async showTrace(): Promise<void> {
    if (!this.cid) return;
    let t: Trace;
    try { t = await this.api.trace(this.cid); } catch (e) {
      this.log.append(el("div", "sw-error", errorText(e)));
      return;
    }
    this.log.append(el("div", "sw-trace", summarizeTrace(t)));
    this.log.scrollTop = this.log.scrollHeight;
  }
}

declare global {
  interface Window {
    SupportWidget: { mount: (root: HTMLElement, base: string, userId: string | null, debug?: boolean) => Widget };
  }
}

if (typeof window !== "undefined") {
  window.SupportWidget = {
    mount(root, base, userId, debug = false) {
      const w = new Widget(root, new Api(base), debug);
      void w.open(userId);
      return w;
    },
  };
}
