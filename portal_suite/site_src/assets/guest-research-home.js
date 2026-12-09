// Loaded only after the root homepage selects the research view.
let chatReady;

// The service publishes only curated questions backed by an indexable report or
// topic. Static prompts keep the form usable before weekly data is available.
async function refreshExamples(home) {
  try {
    const res = await fetch("/api/research-examples", { credentials: "omit" });
    if (!res.ok) return;
    const { examples } = await res.json();
    const input = home.querySelector("#homeChatInput");
    if (!Array.isArray(examples) || input.value || home.contains(document.activeElement)) return;
    const slots = home.querySelectorAll("[data-weekly-prompt]");
    const sources = home.querySelectorAll("[data-weekly-source]");
    const publicPath = /^\/reports\/(?:[a-f0-9]{24}\.html|(?:topics|institutions)\/[a-z0-9-]+\/)$/;
    for (const [i, item] of examples.slice(0, Math.min(slots.length, sources.length)).entries()) {
      if (typeof item?.label !== "string" || item.label.length > 40 || !item.label ||
          typeof item.question !== "string" || !item.question || item.question.length > 600 || !publicPath.test(item.path)) continue;
      slots[i].textContent = item.label;
      slots[i].setAttribute("data-research-prompt", item.question);
      sources[i].setAttribute("href", item.path);
      sources[i].textContent = item.label + " · 研究资料";
    }
  } catch { /* The published HTML already contains working prompts and links. */ }
}

export function startGuestResearch() {
  const home = document.getElementById("guestResearchHome");
  if (!home || document.documentElement.dataset.homeMode !== "research") return;
  const drawer = home.querySelector("#guestHomeDrawer");
  if (!drawer.dataset.bound) {
    drawer.dataset.bound = "1";
    void refreshExamples(home);
    const summary = drawer.querySelector("summary");
    drawer.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !drawer.open) return;
      drawer.open = false;
      summary.focus();
    });
    document.addEventListener("click", (event) => {
      if (drawer.open && !drawer.contains(event.target)) drawer.open = false;
    });
    const discovery = home.querySelector("#guestDiscovery");
    const published = document.querySelector("main.shell .home-discovery");
    if (published) {
      const parent = published.parentNode;
      const next = published.nextSibling;
      const syncDiscovery = () => {
        if (drawer.open && discovery.open) {
          if (published.parentNode !== discovery) discovery.append(published);
        } else if (published.parentNode === discovery) {
          parent.insertBefore(published, next?.parentNode === parent ? next : null);
        }
      };
      // Move the existing, server-rendered section only while both disclosures
      // are open. Keep every report and article link and its original grouping.
      drawer.addEventListener("toggle", syncDiscovery);
      discovery.addEventListener("toggle", syncDiscovery);
      syncDiscovery();
    }
  }
  // The standard modules implement the existing account quotas, research API,
  // citations, export and membership requests. Importing them submits nothing.
  if (!chatReady) {
    chatReady = Promise.all([
      import("./report-research-export.js"),
      import("./report-chat.js"),
    ]).catch(() => {
      chatReady = null;
      const status = home.querySelector("#homeChatStatus");
      status.textContent = "如需继续，可打开独立研究页。";
      const link = document.createElement("a");
      link.href = "/research.html";
      link.textContent = "打开 AI 研究";
      status.append(" ", link);
    });
  }
  return chatReady;
}
