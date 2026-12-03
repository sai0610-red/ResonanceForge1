/* Workspace chrome: session check, org switcher, plan + usage, settings (team, API keys,
 * billing). app.js (the assessment runner) waits on RFWorkspace.ready before loading. */
(function () {
  const $ = (id) => document.getElementById(id);
  const el = (...a) => RF.el(...a);
  const RANK = { viewer: 0, member: 1, admin: 2, owner: 3 };
  let billing = null;
  let resolveReady;
  const ready = new Promise((r) => { resolveReady = r; });
  window.RFWorkspace = { ready, refreshUsage, role: () => (RF.me ? RF.me.role : null) };

  function show(id, visible) { const n = $(id); if (n) n.classList.toggle("hidden", !visible); }
  function can(min) { return RF.me && RANK[RF.me.role] >= RANK[min]; }
  function fmtDate(iso) {
    if (!iso) return "—";
    try { return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }); }
    catch (_) { return iso; }
  }
  function settingsError(msg) { $("settingsError").textContent = msg || ""; show("settingsError", !!msg); }

  // --- boot ---------------------------------------------------------------------

  async function boot() {
    let me;
    try { me = await RF.loadMe(); } catch (_) { me = null; }
    if (!me && RF.getDemoToken()) { RF.setDemoToken(""); me = await RF.loadMe().catch(() => null); }
    if (!me) {
      window.location.href = "/login?next=" + encodeURIComponent("/app" + window.location.search + window.location.hash);
      return;
    }
    renderBar();
    await refreshUsage();
    handleReturnParams();
    resolveReady(me);
  }

  function renderBar() {
    const me = RF.me;
    const sel = $("orgSwitcher");
    sel.innerHTML = "";
    me.orgs.forEach((o) => {
      sel.appendChild(el("option", { value: o.id, text: o.is_demo ? "Demo workspace" : o.name, selected: o.id === me.active_org_id }));
    });
    if (me.kind === "user") sel.appendChild(el("option", { value: "__new__", text: "+ New workspace…" }));
    sel.disabled = me.kind !== "user";
    const org = RF.activeOrg();
    $("planBadge").textContent = org.is_demo ? "Demo" : (org.plan_tier || "free").toUpperCase();
    show("demoBanner", me.kind === "demo");
    show("demoTokenField", me.kind === "demo");
    if (me.kind === "demo") $("demoToken").value = RF.getDemoToken();
    show("settingsBtn", me.kind === "user");
    show("signOutBtn", me.kind === "user");
    show("signInLink", me.kind !== "user");
    $("userEmail").textContent = me.kind === "user" ? me.user.email + " · " + me.role
      : me.kind === "api_key" ? "API key" : "";
  }

  async function refreshUsage() {
    const org = RF.activeOrg();
    if (!org) return;
    try {
      billing = await RF.api("/api/orgs/" + encodeURIComponent(org.id) + "/billing");
    } catch (_) { billing = null; return; }
    const u = billing.usage;
    if (billing.is_demo) {
      $("usageText").textContent = u.assessments_used + " assessments this month (demo: no plan limit)";
      $("usageFill").style.width = "0%";
    } else {
      $("usageText").textContent = u.assessments_used + " / " + u.assessments_limit + " assessments this month";
      const pct = Math.min(100, Math.round((100 * u.assessments_used) / Math.max(1, u.assessments_limit)));
      $("usageFill").style.width = pct + "%";
      $("usageFill").classList.toggle("full", pct >= 100);
    }
    const docLimit = $("docLimit");
    if (docLimit) docLimit.textContent = String(billing.docs_per_assessment);
    const alert = $("billingAlert");
    if (billing.subscription_status === "past_due") {
      alert.textContent = "Your last payment failed. Update your card in Settings → Billing to keep your plan.";
      show("billingAlert", true);
    } else if (!alert.dataset.sticky) {
      show("billingAlert", false);
    }
  }

  function handleReturnParams() {
    const params = new URLSearchParams(window.location.search);
    const alert = $("billingAlert");
    if (params.get("billing") === "success") {
      alert.textContent = "Payment received. Your plan updates as soon as Stripe confirms it, usually within a few seconds.";
      alert.dataset.sticky = "1";
      show("billingAlert", true);
      setTimeout(async () => { await RF.loadMe(); renderBar(); refreshUsage(); }, 4000);
    } else if (params.get("billing") === "cancelled") {
      alert.textContent = "Checkout cancelled. You have not been charged.";
      alert.dataset.sticky = "1";
      show("billingAlert", true);
    }
    if (RF.me.kind === "user" && (window.location.hash === "#billing" || params.get("upgrade"))) {
      openSettings("billing");
    }
  }

  // --- org switcher -----------------------------------------------------------------

  $("orgSwitcher").addEventListener("change", async (ev) => {
    const value = ev.target.value;
    if (value === "__new__") {
      const name = (window.prompt("Name for the new workspace") || "").trim();
      if (!name) { ev.target.value = RF.me.active_org_id; return; }
      try {
        const org = await RF.api("/api/orgs", { method: "POST", json: { name } });
        RF.setActiveOrg(org.id);
      } catch (err) { window.alert(err.message); ev.target.value = RF.me.active_org_id; return; }
    } else {
      RF.setActiveOrg(value);
    }
    await RF.loadMe();
    renderBar();
    await refreshUsage();
    window.dispatchEvent(new Event("rf:org-changed"));
  });

  $("signOutBtn").addEventListener("click", () => RF.signOut());
  $("demoToken").addEventListener("change", () => {
    RF.setDemoToken($("demoToken").value);
    window.location.reload();
  });
  window.addEventListener("rf:usage-changed", refreshUsage);

  // --- settings modal -----------------------------------------------------------------

  function openSettings(tab) {
    show("settingsModal", true);
    selectTab(tab || "team");
  }
  function closeSettings() {
    show("settingsModal", false);
    if (window.location.hash === "#billing") history.replaceState(null, "", window.location.pathname);
  }
  function selectTab(tab) {
    settingsError("");
    document.querySelectorAll("#settingsModal .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll("#settingsModal .tab-panel").forEach((p) => p.classList.toggle("hidden", p.dataset.panel !== tab));
    if (tab === "team") loadTeam();
    if (tab === "keys") loadKeys();
    if (tab === "billing") loadBilling();
  }
  $("settingsBtn").addEventListener("click", () => openSettings("team"));
  $("settingsClose").addEventListener("click", closeSettings);
  $("settingsModal").addEventListener("click", (ev) => { if (ev.target.id === "settingsModal") closeSettings(); });
  document.querySelectorAll("#settingsModal .tab").forEach((b) => b.addEventListener("click", () => selectTab(b.dataset.tab)));
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") { closeSettings(); show("keyModal", false); } });

  const orgPath = (suffix) => "/api/orgs/" + encodeURIComponent(RF.me.active_org_id) + suffix;

  // Team & invites
  async function loadTeam() {
    show("inviteForm", can("admin"));
    $("inviteRole").querySelector('option[value="owner"]').disabled = !can("owner");
    try {
      const members = await RF.api(orgPath("/members"));
      const body = $("membersBody");
      body.innerHTML = "";
      members.forEach((m) => {
        const self = RF.me.user && m.user_id === RF.me.user.id;
        let roleCell;
        if (can("owner")) {
          roleCell = el("select", { "aria-label": "Role for " + m.email, onchange: (ev) => changeRole(m.user_id, ev.target.value) },
            ["viewer", "member", "admin", "owner"].map((r) => el("option", { value: r, text: r, selected: r === m.role })));
        } else {
          roleCell = el("span", { class: "badge badge-muted", text: m.role });
        }
        const canRemove = self || (can("admin") && !["owner", "admin"].includes(m.role)) || can("owner");
        body.appendChild(el("tr", {}, [
          el("td", {}, [el("strong", { text: m.full_name || m.email }), el("div", { class: "muted small", text: m.email })]),
          el("td", {}, [roleCell]),
          el("td", { class: "right" }, canRemove ? [el("button", {
            class: "btn btn-ghost btn-sm", type: "button", text: self ? "Leave" : "Remove",
            onclick: () => removeMember(m.user_id, self),
          })] : []),
        ]));
      });
      const invites = can("admin") ? await RF.api(orgPath("/invites")) : [];
      const ib = $("invitesBody");
      ib.innerHTML = "";
      if (!invites.length) ib.appendChild(el("tr", {}, [el("td", { class: "muted small", text: "No pending invites." })]));
      invites.forEach((i) => ib.appendChild(el("tr", {}, [
        el("td", { text: i.email }), el("td", { text: i.role }),
        el("td", { class: "muted small", text: "expires " + fmtDate(i.expires_at) }),
        el("td", { class: "right" }, [el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Revoke", onclick: () => revokeInvite(i.id) })]),
      ])));
      if (billing) $("seatText").textContent = "Seats: " + billing.seats.used + " of " + billing.seats.limit + " used (members plus pending invites).";
    } catch (err) { settingsError(err.message); }
  }
  async function changeRole(userId, role) {
    try { await RF.api(orgPath("/members/" + encodeURIComponent(userId)), { method: "PATCH", json: { role } }); }
    catch (err) { settingsError(err.message); }
    loadTeam();
  }
  async function removeMember(userId, self) {
    if (!window.confirm(self ? "Leave this workspace?" : "Remove this member?")) return;
    try {
      await RF.api(orgPath("/members/" + encodeURIComponent(userId)), { method: "DELETE" });
      if (self) { RF.setActiveOrg(""); window.location.reload(); return; }
      await refreshUsage();
      loadTeam();
    } catch (err) { settingsError(err.message); }
  }
  async function revokeInvite(id) {
    try { await RF.api(orgPath("/invites/" + encodeURIComponent(id)), { method: "DELETE" }); await refreshUsage(); loadTeam(); }
    catch (err) { settingsError(err.message); }
  }
  $("inviteForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    settingsError("");
    try {
      const inv = await RF.api(orgPath("/invites"), { method: "POST", json: { email: $("inviteEmail").value.trim(), role: $("inviteRole").value } });
      $("inviteLink").value = inv.accept_url;
      show("inviteLinkBox", true);
      $("inviteEmail").value = "";
      await refreshUsage();
      loadTeam();
    } catch (err) {
      settingsError(err.status === 402 ? err.message + " (Billing tab)" : err.message);
    }
  });
  $("copyInvite").addEventListener("click", () => navigator.clipboard.writeText($("inviteLink").value).catch(() => {}));

  // API keys
  async function loadKeys() {
    const body = $("keysBody");
    body.innerHTML = "";
    show("keyForm", can("admin"));
    if (!can("admin")) { body.appendChild(el("tr", {}, [el("td", { class: "muted small", text: "Only admins and owners manage API keys." })])); return; }
    if (billing && !billing.api_keys_enabled) {
      body.appendChild(el("tr", {}, [el("td", { class: "muted small", text: "API keys are included in Pro and Team. Upgrade in the Billing tab." })]));
      show("keyForm", false);
      return;
    }
    try {
      const keys = await RF.api(orgPath("/api-keys"));
      if (!keys.length) body.appendChild(el("tr", {}, [el("td", { class: "muted small", text: "No keys yet." })]));
      keys.forEach((k) => body.appendChild(el("tr", { class: k.active ? "" : "revoked" }, [
        el("td", {}, [el("strong", { text: k.name }), el("div", { class: "muted small mono", text: k.prefix + "…" })]),
        el("td", { class: "muted small", text: "created " + fmtDate(k.created_at) }),
        el("td", { class: "muted small", text: k.last_used_at ? "last used " + fmtDate(k.last_used_at) : "never used" }),
        el("td", { class: "right" }, k.active ? [el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Revoke", onclick: () => revokeKey(k.id) })]
          : [el("span", { class: "badge badge-muted", text: "revoked" })]),
      ])));
    } catch (err) { settingsError(err.message); }
  }
  async function revokeKey(id) {
    if (!window.confirm("Revoke this key? Anything using it stops working immediately.")) return;
    try { await RF.api(orgPath("/api-keys/" + encodeURIComponent(id)), { method: "DELETE" }); loadKeys(); }
    catch (err) { settingsError(err.message); }
  }
  $("keyForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    settingsError("");
    try {
      const k = await RF.api(orgPath("/api-keys"), { method: "POST", json: { name: $("keyName").value.trim() || "API key" } });
      $("newKeyValue").value = k.key;
      $("keyName").value = "";
      show("keyModal", true);
      loadKeys();
    } catch (err) { settingsError(err.message); }
  });
  $("copyKey").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText($("newKeyValue").value); $("copyKey").textContent = "Copied"; }
    catch (_) { $("newKeyValue").select(); }
  });
  $("keyModalDone").addEventListener("click", () => {
    $("newKeyValue").value = "";
    $("copyKey").textContent = "Copy";
    show("keyModal", false);
  });

  // Billing
  async function loadBilling() {
    await refreshUsage();
    if (!billing) return;
    const s = $("billingSummary");
    s.innerHTML = "";
    const u = billing.usage;
    s.appendChild(el("div", { class: "stat" }, [el("span", { class: "muted small", text: "Plan" }), el("strong", { text: billing.plan.name })]));
    s.appendChild(el("div", { class: "stat" }, [el("span", { class: "muted small", text: "Status" }), el("strong", { text: billing.subscription_status })]));
    s.appendChild(el("div", { class: "stat" }, [el("span", { class: "muted small", text: "Assessments this month" }), el("strong", { text: u.assessments_used + " / " + u.assessments_limit })]));
    s.appendChild(el("div", { class: "stat" }, [el("span", { class: "muted small", text: "Seats" }), el("strong", { text: billing.seats.used + " / " + billing.seats.limit })]));
    s.appendChild(el("div", { class: "stat" }, [el("span", { class: "muted small", text: "Resets" }), el("strong", { text: fmtDate(u.period_end) })]));

    const catalog = await RF.api("/api/billing/plans");
    const wanted = new URLSearchParams(window.location.search).get("upgrade");
    const cards = $("planCards");
    cards.innerHTML = "";
    catalog.plans.forEach((p) => {
      const current = p.tier === billing.plan.tier;
      let action;
      if (current) action = el("span", { class: "badge", text: "Current plan" });
      else if (p.tier === "free") action = el("span", { class: "muted small", text: billing.has_subscription ? "Cancel from Manage billing" : "" });
      else if (!billing.can_manage) action = el("span", { class: "muted small", text: "Owners manage billing" });
      else if (!catalog.billing_configured || !p.available) action = el("span", { class: "muted small", text: "Billing not connected on this server yet" });
      else if (billing.has_subscription) action = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Change in portal", onclick: openPortal });
      else action = el("button", { class: "btn btn-primary btn-sm", type: "button", text: "Upgrade to " + p.name, onclick: () => checkout(p.tier) });
      cards.appendChild(el("article", { class: "price-card" + (current ? " featured" : "") + (wanted === p.tier ? " wanted" : "") }, [
        el("h3", { text: p.name }),
        el("p", { class: "price" }, [el("span", { text: "$" + p.price_usd_month }), "/mo"]),
        el("ul", {}, [
          el("li", { text: p.monthly_assessments + " assessments / month" }),
          el("li", { text: p.seats + (p.seats === 1 ? " seat" : " seats") }),
          el("li", { text: p.docs_per_assessment + " docs per assessment" }),
          el("li", { text: p.api_keys ? "API keys" : "No API keys" }),
        ]),
        action,
      ]));
    });
    show("portalBtn", billing.can_manage && billing.has_stripe_customer && catalog.billing_configured);
    $("billingNote").textContent = catalog.billing_configured
      ? "Payments are handled by Stripe Checkout; card details never touch this server."
      : "Stripe isn't connected on this server yet, so upgrades are unavailable.";
  }
  async function checkout(plan) {
    settingsError("");
    try {
      const r = await RF.api(orgPath("/billing/checkout"), { method: "POST", json: { plan } });
      window.location.href = r.url;
    } catch (err) { settingsError(err.message); }
  }
  async function openPortal() {
    settingsError("");
    try {
      const r = await RF.api(orgPath("/billing/portal"), { method: "POST" });
      window.location.href = r.url;
    } catch (err) { settingsError(err.message); }
  }
  $("portalBtn").addEventListener("click", openPortal);

  boot();
})();
