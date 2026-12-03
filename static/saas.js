/* Shared client state for the SaaS pages: session, active workspace, request headers.
 * Sessions use the HttpOnly rf_session cookie set by /api/auth/*; this file never
 * sees or stores the session token. The active workspace id and an optional demo
 * token live in localStorage. */
(function () {
  const ORG_KEY = "rf_active_org";
  const DEMO_KEY = "rf_demo_token";

  function read(key) {
    try { return localStorage.getItem(key) || ""; } catch (_) { return ""; }
  }
  function write(key, value) {
    try {
      if (value) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch (_) { /* storage unavailable */ }
  }

  const RF = {
    me: null,
    getDemoToken() { return read(DEMO_KEY).trim(); },
    setDemoToken(v) { write(DEMO_KEY, (v || "").trim()); },
    getActiveOrg() { return read(ORG_KEY); },
    setActiveOrg(id) { write(ORG_KEY, id || ""); },

    headers(extra) {
      const h = Object.assign({}, extra || {});
      const demo = RF.getDemoToken();
      if (demo && (!RF.me || RF.me.kind === "demo")) h["X-Demo-Token"] = demo;
      const org = RF.getActiveOrg();
      if (org && RF.me && RF.me.kind === "user") h["X-Org-Id"] = org;
      return h;
    },

    async api(path, opts) {
      const o = Object.assign({ method: "GET" }, opts || {});
      const headers = RF.headers(o.headers);
      if (o.json !== undefined) {
        headers["Content-Type"] = "application/json";
        o.body = JSON.stringify(o.json);
      }
      const res = await fetch(path, { method: o.method, headers, body: o.body, credentials: "same-origin" });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok) {
        const d = data && data.detail;
        const msg = !d ? "Request failed (" + res.status + ")"
          : typeof d === "string" ? d
          : d.message || JSON.stringify(d);
        const err = new Error(msg);
        err.status = res.status;
        err.detail = d;
        throw err;
      }
      return data;
    },

    /* Resolve the session. Returns null when signed out. */
    async loadMe() {
      try {
        let me = await RF.api("/api/auth/me");
        if (me.kind === "user") {
          const ids = me.orgs.map((o) => o.id);
          if (!ids.includes(RF.getActiveOrg())) RF.setActiveOrg(me.active_org_id);
          if (RF.getActiveOrg() !== me.active_org_id) {
            RF.me = me;
            me = await RF.api("/api/auth/me");
          }
        }
        RF.me = me;
        return me;
      } catch (err) {
        RF.me = null;
        if (err.status === 401 || err.status === 403) return null;
        throw err;
      }
    },

    activeOrg() {
      if (!RF.me) return null;
      return RF.me.orgs.find((o) => o.id === RF.me.active_org_id) || RF.me.orgs[0] || null;
    },

    async signOut() {
      try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch (_) { /* ignore */ }
      RF.setActiveOrg("");
      RF.setDemoToken("");
      window.location.href = "/login";
    },

    el(tag, attrs, children) {
      const node = document.createElement(tag);
      Object.entries(attrs || {}).forEach(([k, v]) => {
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
        else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
      });
      (children || []).forEach((c) => node.appendChild(typeof c === "string" ? document.createTextNode(c) : c));
      return node;
    },
  };

  window.RF = RF;
})();
