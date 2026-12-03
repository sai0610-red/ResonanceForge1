/* Sign in / sign up / accept invite. One page; the mode comes from the URL path. */
(function () {
  const $ = (id) => document.getElementById(id);
  const path = window.location.pathname.replace(/\/+$/, "");
  const mode = path === "/signup" ? "signup" : path === "/invite" ? "invite" : "signin";
  const params = new URLSearchParams(window.location.search);
  const inviteToken = new URLSearchParams(window.location.hash.slice(1)).get("token") || "";
  let invite = null;

  function show(id, visible) { $(id).classList.toggle("hidden", !visible); }
  function error(msg) { $("authError").textContent = msg || ""; show("authError", !!msg); }

  function nextUrl() {
    const n = params.get("next") || "/app";
    const plan = params.get("plan");
    if (n.startsWith("/") && !n.startsWith("//")) {
      return plan && mode === "signup" ? "/app?upgrade=" + encodeURIComponent(plan) + "#billing" : n;
    }
    return "/app";
  }

  function setup() {
    if (mode === "signup") {
      document.title = "ResonanceForge: create your workspace";
      $("authTitle").textContent = "Create your workspace";
      $("authSub").textContent = "Free plan: 3 assessments a month, no card needed.";
      show("fullNameField", true);
      show("orgNameField", true);
      show("passwordHint", true);
      $("password").setAttribute("autocomplete", "new-password");
      $("authSubmit").textContent = "Create workspace";
      $("authSwitch").innerHTML = 'Already have an account? <a href="/login">Sign in</a>';
    } else if (mode === "invite") {
      document.title = "ResonanceForge: accept invite";
      $("authTitle").textContent = "Join a workspace";
      $("authSubmit").textContent = "Accept invite";
      show("demoAccess", false);
      loadInvite();
    } else {
      $("authSwitch").innerHTML = 'New here? <a href="/signup">Create a free workspace</a>';
    }
  }

  async function loadInvite() {
    if (!inviteToken) {
      error("This invite link is incomplete. Ask for a new one.");
      $("authSubmit").disabled = true;
      return;
    }
    try {
      invite = await RF.api("/api/invites/preview", { method: "POST", json: { token: inviteToken } });
    } catch (err) {
      error(err.status === 404 ? "This invite was not found or was revoked." : err.message);
      $("authSubmit").disabled = true;
      return;
    }
    $("authSub").textContent = "You've been invited to " + invite.org_name + " as " + invite.role + ".";
    $("email").value = invite.email;
    $("email").readOnly = true;
    if (invite.state !== "pending") {
      error("This invite has " + invite.state + ". Ask an admin for a new one.");
      $("authSubmit").disabled = true;
      return;
    }
    const me = await RF.loadMe();
    if (me && me.kind === "user") {
      show("passwordField", false);
      $("authSub").textContent += " You're signed in as " + me.user.email + ".";
    } else if (invite.account_exists) {
      $("authSub").textContent += " Sign in to accept.";
      $("authSubmit").textContent = "Sign in and accept";
    } else {
      show("fullNameField", true);
      show("passwordHint", true);
      $("password").setAttribute("autocomplete", "new-password");
      $("authSubmit").textContent = "Create account and join";
    }
  }

  async function submit(ev) {
    ev.preventDefault();
    error("");
    const email = $("email").value.trim();
    const password = $("password").value;
    $("authSubmit").disabled = true;
    try {
      let result;
      if (mode === "signup") {
        result = await RF.api("/api/auth/signup", { method: "POST", json: {
          email, password, full_name: $("fullName").value.trim() || null,
          org_name: $("orgName").value.trim() || null,
        } });
      } else if (mode === "invite") {
        if (invite && invite.account_exists && !(RF.me && RF.me.kind === "user")) {
          await RF.api("/api/auth/login", { method: "POST", json: { email, password } });
        }
        result = await RF.api("/api/invites/accept", { method: "POST", json: {
          token: inviteToken, password: password || null, full_name: $("fullName").value.trim() || null,
        } });
        RF.setActiveOrg(result.org_id);
      } else {
        result = await RF.api("/api/auth/login", { method: "POST", json: { email, password } });
      }
      RF.setDemoToken("");
      if (mode === "signup" && result.orgs && result.orgs[0]) RF.setActiveOrg(result.orgs[0].id);
      window.location.href = mode === "invite" ? "/app" : nextUrl();
    } catch (err) {
      error(err.message);
      $("authSubmit").disabled = false;
    }
  }

  $("authForm").addEventListener("submit", submit);
  $("demoGo").addEventListener("click", () => {
    const v = $("demoTokenInput").value.trim();
    if (!v) return;
    RF.setDemoToken(v);
    window.location.href = "/app";
  });
  setup();
})();
