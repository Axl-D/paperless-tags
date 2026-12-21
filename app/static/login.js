(() => {
  "use strict";
  const form = document.getElementById("loginForm");
  const user = document.getElementById("username");
  const pass = document.getElementById("password");
  const btn = document.getElementById("loginBtn");
  const err = document.getElementById("loginError");

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.hidden = true;
    btn.disabled = true;
    btn.textContent = "Signing in…";
    try {
      const res = await fetch("/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: user.value.trim(), password: pass.value }),
      });
      if (res.ok) {
        location.replace("/");
        return;
      }
      let msg = "Invalid Paperless username or password";
      try {
        const data = await res.json();
        if (data && data.error) msg = data.error;
      } catch (_) {}
      showError(msg);
    } catch (_) {
      showError("Could not reach the server");
    }
    btn.disabled = false;
    btn.textContent = "Sign in";
    pass.focus();
    pass.select();
  });

  function showError(msg) {
    err.textContent = msg;
    err.hidden = false;
  }
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
})();
