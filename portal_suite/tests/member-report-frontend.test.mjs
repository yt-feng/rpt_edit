import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const member = await readFile(new URL("../site_src/assets/member-reports.js", import.meta.url), "utf8");
const html = await readFile(new URL("../site_src/report.html", import.meta.url), "utf8");
const media = await readFile(new URL("../site_src/assets/site-runtime.js", import.meta.url), "utf8");

function code(name, src = app) {
  const marker = src.match(new RegExp("^  (?:async )?function " + name + "\\(", "m"));
  assert.ok(marker, name);
  return src.slice(marker.index, src.indexOf("\n  }", marker.index) + 4);
}

test("old member bookmarks and all issuer aliases are discarded without caching a preview", () => {
  const ctx=vm.createContext({URL,URLSearchParams,window:{location:{href:"https://portal.example.invalid/report.html"}},document:{body:{dataset:{}}},
    publicDocItem:(row)=>row,externalItemStorageKey: () => "unused",EXTERNAL_SOURCE:"external",localStorage:{setItem:()=>assert.fail("withdrawn preview cached")}});
  for(const name of ["isMemberReport", "reportPreviewItem", "rememberDocItem", "rememberReportPreview", "reportPageUrl", "externalPageUrl"]) vm.runInContext(code(name),ctx);
  for (const row of [{bank_code:"JEF"},{institution:"Jefferies"},{title:"【富瑞】研究"},{member_only:true}]) {
    const item={id:"retired-test-record",...row};
    assert.equal(ctx.isMemberReport(item),true);
    ctx.rememberDocItem(item);ctx.rememberReportPreview(item);
    assert.equal(ctx.reportPreviewItem(item),null);
    assert.equal(new URL(ctx.reportPageUrl(item.id,{preview:item})).search,"");
    assert.equal(new URL(ctx.externalPageUrl(item,"old-password")).search,"");
  }
  assert.equal(ctx.isMemberReport({bank_name:"Citi", title:"Banks in focus: Jefferies earnings"}),false);
});

test("neither signed-in nor cached applications can request a withdrawn catalog, text or chart list", async () => {
  const {createMemberReports}=await import(new URL("../site_src/assets/member-reports.js",import.meta.url));
  for (const session of [null,{user:{id:"member"},token:"test-only"}]){
    const api=createMemberReports({loadAuthSession:()=>session,fetchRewardRequest:()=>assert.fail("no request allowed")});
    for(const args of [["/api"],["/api","old"],["/api","","words"]]) {
      const result=await api.readMemberReports(...args);
      assert.equal(result.status,404);assert.deepEqual(result.items,[]);assert.equal(result.item,undefined);
    }
    assert.doesNotMatch(api.memberReportGate(403),/button|subscribe|会员|اشتراك/i);
  }
  assert.doesNotMatch([app,member,media].join("\n"),/\/member\/reports|member_only=1|import\([^)]*member-reports|有效订阅会员专享/);
});

test("withdrawn bookmarks stop before any request, for every sign-in state and language", async () => {
  for (const lang of ["zh-Hans","en","ko","ja","ar"]) {
    for (const session of [null,{user:{id:"paid"}},{user:{id:"admin"}}]) {
      const detail={innerHTML:""};
      const ctx=vm.createContext({URLSearchParams,window:{location:{search:"?id=retired-test-record&member=1"}},
        document:{documentElement:{lang},getElementById:()=>detail},loadAuthSession:()=>session,
        loadDetailJson:()=>assert.fail("requested a record after its withdrawal"),fetch:()=>assert.fail("unexpected fetch")});
      vm.runInContext(["reportUnavailableMarkup","initReport"].map(n=>code(n)).join("\n"),ctx);
      await ctx.initReport();
      assert.match(detail.innerHTML,/class="empty-state"/);assert.doesNotMatch(detail.innerHTML,/button|href=|研究购买|Subscribe/i);
    }
  }
});

test("the pre-bundle paint withholds old private title links", () => {
  const script = html.match(/<script id="reportPreviewBootstrap">([\s\S]*?)<\/script>/)[1];
  for (const suffix of ["bank_name=Jefferies", "bank_code=JEF", "title_zh=【富瑞】研究", "member=1"]) {
    const document = { title: "报告详情", getElementById: () => ({}), createElement: () => assert.fail("paint before membership check") };
    vm.runInNewContext(script, { document, URLSearchParams, window: { location: { search: "?id=old&title=old-title&" + suffix } } });
    assert.equal(document.title, "报告详情");
  }
});

test("ordinary chart credentials remain limited to the same-origin chart API", () => {
  const ctx = vm.createContext({URL,window:{location:new URL("https://portal.example.invalid/charts")},
    localStorage:{getItem:()=>JSON.stringify({token:"unit",user:{id:"ok"}})}});
  vm.runInContext(["chartAccount","chartHeaders"].map(name=>code(name,media)).join("\n"),ctx);
  assert.equal(ctx.chartHeaders("https://foreign.invalid/api/charts/image").Authorization,undefined);
  assert.equal(ctx.chartHeaders("/data/chart_search_index.json").Authorization,undefined);
  assert.equal(ctx.chartHeaders("/api/charts").Authorization,"Bearer unit");
});
