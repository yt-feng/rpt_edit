import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const appPath = new URL("../site_src/assets/app.js", import.meta.url);
const stylesPath = new URL("../site_src/assets/styles.css", import.meta.url);
const analyticsPath = new URL("../site_src/assets/analytics.js", import.meta.url);

function extractNamedFunction(source, name) {
  const marker = `async function ${name}`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} is missing`);
  const signatureEnd = source.indexOf(") {", start);
  assert.notEqual(signatureEnd, -1, `${name} has no function body`);
  const bodyStart = signatureEnd + 2;
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    if (source[index] !== "}") continue;
    depth -= 1;
    if (depth === 0) return source.slice(start, index + 1);
  }
  throw new Error(`${name} has no closing brace`);
}

async function accessFetchHelper(fakeFetch) {
  const source = await readFile(appPath, "utf8");
  const declaration = extractNamedFunction(source, "fetchAccessRequest");
  return Function("fetch", "window", "AbortController", `${declaration}; return fetchAccessRequest;`)(
    fakeFetch,
    { setTimeout, clearTimeout },
    AbortController
  );
}

test("account and report pages contain no check-in controls, requests or tracking", async () => {
  const [source, styles, analytics] = await Promise.all(
    [appPath, stylesPath, analyticsPath].map((file) => readFile(file, "utf8"))
  );
  assert.match(source, /openAccount.textContent = session \? "查看账号"/);
  assert.match(source, /id="accountAiCreditsRefresh"[\s\S]*?data-research-entry="account_goal"/u);
  assert.doesNotMatch(source, /签到|可用积分|报告券|check[-_ ]?in\b|accountReward|rewardReportActions|credits_available|points_report_cost|claimReward|portal-reward-change|\/rewards|current_streak|checked_in_today/iu);
  assert.doesNotMatch(styles, /account-rewards|daily-goal|reward-journey|reward-success-pop|portal-reward-pop/u);
  assert.doesNotMatch(analytics, /reward_checkin|reward_claim/u);
});

test("report access request rejects a fetch that never resolves and exposes a retryable timeout", async () => {
  const fetchAccessRequest = await accessFetchHelper(() => new Promise(() => {}));
  await assert.rejects(
    fetchAccessRequest("/entitlement", {}, "下载权限核验超时，请重试。", 10),
    (error) => error.name === "AccessTimeoutError" && error.message === "下载权限核验超时，请重试。"
  );
});

test("report access request normalizes AbortError into the same retryable timeout message", async () => {
  const fetchAccessRequest = await accessFetchHelper(() => Promise.reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
  await assert.rejects(
    fetchAccessRequest("/entitlement", {}, "下载权限核验超时，请重试。", 10),
    (error) => error.name === "AccessTimeoutError" && error.message === "下载权限核验超时，请重试。"
  );
});
