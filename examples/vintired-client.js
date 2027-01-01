/*
 * Small zero-dependency client for the Vintired local API.
 *
 * Load it as a classic script in the Electron renderer, then:
 *   const api = new VintiredClient({ token: '<workspace token>' });
 *   const account = await api.account();
 *
 * The token is the Vintired workspace token, never the Vinted session.
 * This client deliberately does not retry writes automatically: a lost write
 * may have reached Vinted. Reuse an explicit idempotencyKey for a safe retry.
 */
(function (root) {
  class VintiredError extends Error {
    constructor(status, problem) {
      super((problem && problem.message) || "Vintired request failed");
      this.name = "VintiredError";
      this.status = status;
      this.problem = problem;
    }
  }

  function uuid() {
    if (globalThis.crypto && globalThis.crypto.randomUUID) return globalThis.crypto.randomUUID();
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
      const r = (Math.random() * 16) | 0;
      return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
    });
  }

  class VintiredClient {
    constructor(options) {
      const opts = options || {};
      this.baseUrl = (opts.baseUrl || "http://127.0.0.1:8787/v1").replace(/\/$/, "");
      this.token = opts.token;
      this.fetchImpl = opts.fetchImpl || globalThis.fetch.bind(globalThis);
    }

    headers(extra, hasBody) {
      const out = { ...(extra || {}) };
      if (this.token) out.Authorization = `Bearer ${this.token}`;
      if (hasBody && !(extra && extra["Content-Type"])) out["Content-Type"] = "application/json";
      return out;
    }

    async request(method, path, options) {
      const opts = options || {};
      const isWrite = method === "POST" || method === "DELETE";
      const headers = this.headers(opts.headers, opts.body !== undefined);
      if (isWrite) headers["Idempotency-Key"] = opts.idempotencyKey || uuid();
      const response = await this.fetchImpl(this.baseUrl + path, {
        method,
        headers,
        body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      });
      const contentType = response.headers.get("content-type") || "";
      let payload = null;
      if (response.status !== 204) {
        payload = contentType.includes("json") ? await response.json().catch(() => null) : await response.text();
      }
      if (!response.ok) throw new VintiredError(response.status, payload);
      return payload;
    }

    get(path) { return this.request("GET", path); }
    post(path, body, options) { return this.request("POST", path, { ...(options || {}), body: body || {} }); }
    del(path, options) { return this.request("DELETE", path, options); }

    account() { return this.get("/account"); }
    startSync(mode, resources) { return this.post("/sync", { mode: mode || "full", ...(resources ? { resources } : {}) }); }
    job(jobId) { return this.get(`/jobs/${jobId}`); }

    async waitForJob(jobId, options) {
      const opts = options || {};
      const interval = opts.intervalMs || 1000;
      const until = Date.now() + (opts.timeoutMs || 120000);
      for (;;) {
        const job = await this.job(jobId);
        if (!["queued", "scheduled", "running"].includes(job.state)) return job;
        if (Date.now() > until) throw new Error(`Timed out waiting for ${jobId}`);
        await new Promise((resolve) => setTimeout(resolve, interval));
      }
    }

    listings(params) {
      const query = new URLSearchParams();
      Object.entries(params || {}).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") query.set(k, v); });
      const suffix = query.toString() ? `?${query}` : "";
      return this.get(`/listings${suffix}`);
    }
    listing(id) { return this.get(`/listings/${id}`); }
    drafts(params) {
      const query = new URLSearchParams();
      Object.entries(params || {}).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") query.set(k, v); });
      return this.get(`/drafts${query.toString() ? `?${query}` : ""}`);
    }
    createDraft(draft) { return this.post("/drafts", draft); }
    validateDraft(id, expectedRevision) { return this.post(`/drafts/${id}/validate`, { expectedRevision }); }
    publishDraft(id, expectedRevision, publishAt) {
      return this.post(`/drafts/${id}/publish`, { expectedRevision, ...(publishAt ? { publishAt } : {}) });
    }

    async uploadPhoto(file) {
      const form = new FormData();
      form.append("file", file, file.name || "photo.jpg");
      const response = await this.fetchImpl(`${this.baseUrl}/media`, {
        method: "POST",
        headers: { Authorization: `Bearer ${this.token}`, "Idempotency-Key": uuid() },
        body: form,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) throw new VintiredError(response.status, payload);
      return payload;
    }

    conversations(params) {
      const query = new URLSearchParams();
      Object.entries(params || {}).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") query.set(k, v); });
      return this.get(`/conversations${query.toString() ? `?${query}` : ""}`);
    }
    conversation(id) { return this.get(`/conversations/${id}`); }
    messages(id) { return this.get(`/conversations/${id}/messages`); }
    sendMessage(id, text, options) { return this.post(`/conversations/${id}/messages`, { text, ...(options || {}) }); }

    orders(params) {
      const query = new URLSearchParams();
      Object.entries(params || {}).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") query.set(k, v); });
      return this.get(`/orders${query.toString() ? `?${query}` : ""}`);
    }
    order(id) { return this.get(`/orders/${id}`); }
    requestLabel(id, expectedRevision, format) {
      return this.post(`/orders/${id}/labels`, { expectedRevision, format: format || "pdf" });
    }
  }

  VintiredClient.VintiredError = VintiredError;
  root.VintiredClient = VintiredClient;
  if (typeof module !== "undefined" && module.exports) module.exports = VintiredClient;
})(typeof window !== "undefined" ? window : globalThis);
