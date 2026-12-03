/* If already signed in, point the nav at the workspace. */
(function () {
  fetch("/api/auth/me", { credentials: "same-origin" })
    .then((r) => (r.ok ? r.json() : null))
    .then((me) => {
      if (!me || me.kind !== "user") return;
      const signIn = document.getElementById("navSignIn");
      const cta = document.getElementById("navCta");
      if (signIn) signIn.classList.add("hidden");
      if (cta) { cta.textContent = "Open workspace"; cta.href = "/app"; }
    })
    .catch(() => {});
})();
