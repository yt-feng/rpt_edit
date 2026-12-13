import fallback from "./disposable-domain-fallback.json" with { type: "json" };
import protectedDomains from "./signup-protected-domains.json" with { type: "json" };

// Keep common providers blocked even if an upstream feed removes a domain.
// The bundled fallback combines disposable-email-domains and FakeFilter. See
// docs/reader-community.md for provenance and the daily refresh procedure.
const pinned = new Set([
  "yopmail.com", "yopmail.net", "yopmail.fr", "yopmail.org", "yopmail.it", "yop.email",
  "nomail.xl.cx", "cool.fr.nf", "hide.biz.st", "mailinator.com", "maildrop.cc",
  "temp-mail.org", "temp-mail.com", "temp-mail.io", "temp-mail.net", "tempmail.com",
  "tempmail.net", "tempmail.org", "tempmail.io", "tempmail.plus", "tempmail.cn",
  "10minutemail.com", "10minutemail.net", "10minutemail.org", "1secmail.com",
  "1secmail.net", "1secmail.org", "1secmail.link", "mail.tm", "mail.gw", "mail.cx",
  "guerrillamail.com", "sharklasers.com", "guerrillamailblock.com", "grr.la",
  "emailondeck.com", "getnada.com", "dropmail.me", "throwawaymail.com", "mohmal.com",
  "linshi-email.com", "linshiyouxiang.net",
]);
const protectedMail = new Set(protectedDomains);
const key = "_account/disposable-domains/v1/domains.txt";
const cache = new WeakMap();
let bundled;

function matches(domain, domains) {
  // Stop at label boundaries. Never treat a top-level suffix as a provider.
  for (let dot = domain.indexOf("."); dot >= 0; dot = domain.indexOf(".")) {
    if (domains.has(domain)) return true;
    domain = domain.slice(dot + 1);
  }
  return false;
}

async function loadDomains(bucket) {
  const previous = bucket && cache.get(bucket);
  if (previous?.expires > Date.now()) return previous.domains;
  if (bucket) {
    try {
      const object = await bucket.get(key);
      if (object && !(object.size > 4 * 1024 * 1024)) {
        const domains = new Set((await object.text()).trim().split("\n"));
        if (domains.size >= 12000 && domains.has("yopmail.com") && domains.has("mailinator.com") && domains.has("temp-mail.org")) {
          cache.set(bucket, { domains, expires: Date.now() + 15 * 60_000 });
          return domains;
        }
      }
    } catch {
      // A failed refresh must not discard a previously verified list.
    }
  }
  const domains = previous?.domains || (bundled ??= new Set(fallback));
  if (bucket) cache.set(bucket, { domains, expires: Date.now() + 60_000 });
  return domains;
}

export async function isDisposableSignupDomain(bucket, domain) {
  if (matches(domain, protectedMail)) return false;
  if (matches(domain, pinned)) return true;
  return matches(domain, await loadDomains(bucket));
}
