import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { readDiscoveryReview, projectDiscovery, projectGrants } from "../../workers/portal-suite-worker/src/discovery-review.js";
import { renderDiscoveryReview } from "../site_src/assets/admin-discovery.js";

const base = "_analytics/reviews/weekly/";
const members = "_analytics/formal-members/v1/";
const before = "2025-01-01", after = "2025-01-14";
const row = { channel: "ai_referral", dimension: "provider", label: "chatgpt", sessions: 10,
  detail_ready: 6, registration_start: 4, registration_sessions: 3, ready_before_registration: 2,
  registration_before_download: 1, registration_or_membership: 4, other: "private-marker" };
const sample = () => ({schema: "portal-growth-review-v1", start_date: before, end_date: after,
  privacy: {visitor_ids_included: false, session_ids_included: false, email_addresses_included: false},
  discovery_outcomes: [{start: before, end: "2025-01-07", rows:[row]},
    {start: "2025-01-08", end: after, rows:[row, {...row, label: "private-marker"},
      {...row, dimension:"provider_signal", label: "chatgpt/tag_only"},
      {...row, channel: "buffer_social", dimension: "total", label:"all", sessions: 1}]}],
  complete_intake_week: [{observation_dates: {"7":[before,"2025-01-07"]}, complete_intakes: {"7": 50},
    provider_rows: [{provider:"chatgpt", evidence:"all", scope:"cohort", bucket:"7", sessions: 3, records_reached: 2,
      ready_same_record: 2, ready_then_registration: 1, ignored:"private-marker"}]}]});
const granted = () => ({schema:"portal-formal-members-v1", through: after, registrations_28d: 12,
  privacy:{account_identifiers:false, private_paths:false, raw_events:false},
  first_grants_28d: {n:4, registration_sources: {chatgpt:3},
    entry_signals: {"chatgpt/both":1, "chatgpt/tag_only":1, "chatgpt/tag_self":1, unknown:1}}});

test("only allowlisted nonidentifying counters from matching closed date ranges are projected", () => {
  const result = projectDiscovery(sample(),before,after);
  assert.equal(result.periods[1].sources.chatgpt.registration_sessions,3);
  assert.equal(result.periods[1].sources.chatgptTag.sessions,10);
  assert.ok(!result.periods[1].sources.buffer);
  assert.deepEqual(result.weeks, [{start:before, end:"2025-01-07", eligible:50, reached:2, sessions:3, ready:2, converted:1}]);
  assert.ok(!JSON.stringify(result).includes("private-marker"));
  for (const edit of [
    o => { o.privacy.session_ids_included = true; },
    o => { delete o.privacy; },
    o => { o.discovery_outcomes[0].end = "2025-01-08"; },
    o => { o.discovery_outcomes[0].rows.push({...row,label:"tagged"}); },
    o => { o.discovery_outcomes[1].end = "2025-01-16"; },
  ]) {
    const data=sample();
    edit(data);
    assert.equal(projectDiscovery(data,before,after),null);
  }
  const data=sample();
  data.discovery_outcomes[0].rows.push(row);
  data.discovery_outcomes[1].rows[0] = {...row,registration_sessions:-1};
  for (const part of projectDiscovery(data,before,after).periods) assert.equal(part.sources.chatgpt,undefined);
});

test("shares use counted denominators and later events stay separate from attribution", () => {
  const data = sample();
  const rows = data.discovery_outcomes[1].rows;
  const tag = (label, sessions) => ({channel:"ai_referral", dimension:"tagged_ai", label, sessions});
  const nav = {channel:"observed_entry", dimension:"navigation_phase", label:"return/chatgpt", sessions:3,
    later_detail_ready:2, later_registration:1, later_download:0, misc:"private-marker"};
  rows.push({...row,dimension:"total",label:"all",sessions:20}, tag("all",12), tag("chatgpt",8), nav,
    {...nav,label:"first/chatgpt",sessions:1,later_detail_ready:0}, {...nav,label:"return/private-marker"});
  const review = projectDiscovery(data,before,after);
  assert.equal(review.periods[0].tagged,undefined);
  assert.deepEqual(review.periods[1].tagged,{total:12,chatgpt:8});
  assert.deepEqual(review.periods[1].navigation,{return:{sessions:3,later_detail_ready:2,later_registration:1,later_download:0}});
  assert.equal(review.periods[1].sources.chatgpt.sessions,10);
  assert.ok(!JSON.stringify(review).includes("private-marker"));
  const values=[];
  const doc={createElement:() => ({set textContent(text){values.push(text);}, setAttribute(){}, append(){}})};
  renderDiscoveryReview({ownerDocument:doc, replaceChildren(){}},{review});
  assert.ok(values.includes("10 / 20 · 50.00%") && values.includes("8 / 12 · 66.67%"));
  assert.ok(values.includes("同次会话再次进入") && values.includes("0"));
  for (const extra of [tag("all",5),tag("chatgpt",1)]) {
    rows.push(extra);
    assert.equal(projectDiscovery(data,before,after).periods[1].tagged,undefined);
    rows.pop();
  }
  rows.find(r => r.dimension==="tagged_ai" && r.label==="all").sessions=21;
  nav.later_download=4;
  const invalid=projectDiscovery(data,before,after).periods[1];
  assert.equal(invalid.tagged,undefined);
  assert.equal(invalid.navigation,undefined);
});

test("grant counts keep an independent time window and external corroboration", () => {
  const data = granted();
  assert.deepEqual(projectGrants(data,after), {through:after, registrations:12, grants:4, chatgpt:3, external:1});
  data.first_grants_28d.registration_sources.chatgpt = 1;
  assert.equal(projectGrants(data,after).chatgpt, null);
  delete data.first_grants_28d.entry_signals;
  assert.equal(projectGrants(data,after).external, null);
  assert.equal(projectGrants(data,before),null);
  data.privacy.private_paths=true;
  assert.equal(projectGrants(data,after),null);
});

test("only complete, eligible snapshots are listed and fetched", async () => {
  const key = base + before + "_" + after + "/growth-review.json";
  const recent = base + "2025-01-02_2025-01-15/growth-review.json";
  const today = base + "2025-01-03_2025-01-16/growth-review.json";
  const reads = [];
  const store = {
    async list({prefix,cursor}) {
      if (prefix === members) return {objects:[{key:members + after + ".json"}]};
      assert.equal(prefix, base);
      return cursor ? {objects:[{key},{key:recent}]} :
        {truncated:true,cursor:"next",objects:[{key:today},{key:base+"2025-01-09_2025-01-15/growth-review.json"},
          {key:base+"other/growth-review.json"},{key:key+"?query"},{key:base+"2025-01-02_2025-01-15/extra.json"}]};
    },
    async get(k) {
      reads.push(k);
      return {json: async () => {
        if (k === recent) throw new Error("unreadable record");
        return k === key ? sample() : granted();
      }};
    }
  };
  const result = await readDiscoveryReview(store,Date.parse("2025-01-15T16:01:00Z"));
  assert.deepEqual(reads.sort(), [recent,key,members+after+".json"].sort());
  assert.equal(result.review.periods.length,2);
  assert.equal(result.formal.grants,4);
  store.list = async () => ({objects:[],truncated:true});
  await assert.rejects(() => readDiscoveryReview(store));
});

test("the history page does not load the report on ordinary visits or display it after logout", async () => {
  const app = await readFile(new URL("../site_src/assets/app.js",import.meta.url),"utf8");
  const source = app.slice(app.indexOf("  function bindDiscoveryReview("),app.indexOf("  async function initAnalyticsHistory("));
  const actions = {};
  const el = {hidden:true, addEventListener:(key,f)=>{actions[key]=f;}, replaceChildren(){}};
  let superUser=false, requested=0, displayed=0;
  const context = vm.createContext({
    document: {...el, getElementById:()=>el}, window: el,
    isSuperSession:()=>superUser, authHeaders:()=>({}), AUTH_SESSION_KEY:"session",
    fetch:async () => {requested++;return {ok:true,json:async () => ({})};},
    loadView:()=>({renderDiscoveryReview:()=>displayed++})
  });
  vm.runInContext(source.replace(/import\("[^"]+"\)/,"loadView()"),context);
  context.bindDiscoveryReview("");
  assert.equal(actions.click,undefined);
  superUser=true;
  context.bindDiscoveryReview("");
  assert.equal(requested,0);
  await actions.click();
  assert.equal(displayed,1);
  const pending=actions.click();
  superUser=false;
  actions["portal-auth-change"]();
  await pending;
  assert.equal(displayed,1);
  assert.ok(el.hidden);
  assert.equal(requested,2);
});

test("edition and first-visit outcomes need matching denominators, valid unions and stable labels", () => {
  const data = sample();
  for (const p of data.discovery_outcomes) p.rows.push({...row, dimension:"provider_family",label:"chatgpt/public_report"});
  const stage = {sessions:10, ready_same_record:5, ready_then_registration:2, registered:3,
    new_application:2, registered_or_applied:4, requested_same_record:6, inline_click:2, no_observed_next:3,
    ignored:"private-marker"};
  data.report_decisions = data.discovery_outcomes.map(({start,end}) => ({
    start,end,segments:{all:stage,first:{...stage,sessions:8}, mobile:{...stage,ready_same_record:8}, unknown:stage},
    days:{"private-marker":stage}}));
  const trial = {...stage,scope:"chatgpt",arm:"choice",rendered:10,choice_visible:8,original_visible:2,detail_click:7};
  data.reader_choice = [trial,{...trial,arm:"current",choice_visible:0},{...trial,scope:"private-marker"}];
  const view = () => projectDiscovery(data,before,after);
  const result = view();
  assert.deepEqual(Object.keys(result.periods[0].editions),["all","first"]);
  assert.equal(result.trials.length,2);
  assert.ok(!JSON.stringify(result).includes("private-marker"));
  const values=[];
  const doc={createElement:() => ({set textContent(text){values.push(text);}, setAttribute(){}, append(){}})};
  renderDiscoveryReview({ownerDocument:doc,replaceChildren(){}},{review:result});
  assert.ok(values.includes("ChatGPT 从原页到同一份研报") && values.includes("50.0% → 50.0%"));
  assert.ok(values.includes("首次访问研报的入口对照") && values.includes("注册或新申请"));
  data.report_decisions[0].start=after;
  data.report_decisions[1].segments.all={...stage,sessions:11};
  data.reader_choice.push(trial);
  data.reader_choice[1].registered_or_applied=6;
  const rejected=view();
  assert.ok(rejected.periods.every(p=>!p.editions));
  assert.ok(!rejected.trials);
  data.reader_choice=[{...trial,rendered:1},{...trial,arm:"current",choice_visible:1}];
  assert.ok(!view().trials);
});

test("render named totals and a visible distinction between zero and missing counts", () => {
  const values=[];
  const doc={createElement:() => ({set textContent(text){values.push(text);}, setAttribute(){}, append(){}})};
  const target={ownerDocument:doc, replaceChildren(){}};
  renderDiscoveryReview(target,{review:projectDiscovery(sample(),before,after),formal:projectGrants(granted(),after)});
  assert.ok(values.includes("10 → 10") && values.includes("30.0% → 30.0%") && values.includes("— → —"));
  assert.ok(values.some(t => t.includes("ChatGPT")));
  assert.ok(!JSON.stringify(values).includes("private-marker"));
});
