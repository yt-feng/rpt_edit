// A document navigation has no Authorization header. Retry once from the
// existing session. Local state can skip a request but can never grant access.
(async () => {
  "use strict";
  if (!["/activity.html", "/activity"].includes(location.pathname)) return;
  function session() {
    try {
      const saved = JSON.parse(localStorage.getItem("portal_auth_session"));
      if (saved?.user?.id && saved.token && (saved.user.role === "super" || saved.user.is_super === true)) return saved;
    } catch { /* No usable session. */ }
    return null;
  }
  let closed = false;
  function leave() {
    if (closed) return;
    closed = true;
    document.documentElement.replaceChildren();
    location.replace("/");
  }
  try {
    const owner = session();
    if (!owner) return leave();
    const response = await fetch(location.pathname, {
      headers: { Authorization: "Bearer " + owner.token },
      mode: "same-origin", redirect: "error", credentials: "omit", cache: "no-store",
    });
    if (response.status !== 200 || response.headers.get("x-private-view") !== "verified") return leave();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    if (session()?.token !== owner.token || page.body.dataset.page !== "activity" || page.querySelector("base")) return leave();
    const sources = [];
    for (const node of page.querySelectorAll("script")) {
      const url = new URL(node.getAttribute("src"), location.href);
      if (url.origin !== location.origin || !/^\/assets\/(?:site-runtime|contact|analytics|app)\.js$/.test(url.pathname)) return leave();
      sources.push(url.href);
      node.remove();
    }
    if (!sources.some((src) => new URL(src).pathname === "/assets/app.js")) return leave();
    const checkOwner = () => { if (session()?.user.id !== owner.user.id) leave(); };
    document.addEventListener("portal-auth-change", checkOwner);
    window.addEventListener("storage", checkOwner);
    window.addEventListener("pagehide", () => { document.documentElement.hidden = true; });
    window.addEventListener("pageshow", (event) => { if (event.persisted) location.reload(); });
    document.replaceChild(document.importNode(page.documentElement, true), document.documentElement);
    for (const src of sources) {
      const script = document.createElement("script");
      script.src = src;
      script.async = false;
      if (new URL(src).pathname === "/assets/app.js") script.onerror = leave;
      document.body.append(script);
    }
  } catch {
    leave();
  }
})();
