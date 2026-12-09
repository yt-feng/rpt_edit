import retiredIds from "../../workers/portal-suite-worker/src/retired-report-ids.json" with {type:"json"};
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import test from "node:test";
import worker from "../../workers/portal-suite-worker/src/index.js";

const signing = "synthetic-test-key";
const report = "b".repeat(24), other = "a".repeat(24), textOnly = "c".repeat(24);
const pic = "1".repeat(64), publicPic = "2".repeat(64);
const accountKey = (...parts) => ["_account", ...parts.map(encodeURIComponent)].join("/");
const expires = (days) => new Date(Date.now() + days * 86400000).toISOString();
function fixture() {
  const rows = new Map(), reads = [];
  const store = (k,v) => rows.set(k, typeof v === "string" ? v : JSON.stringify(v));
  const bucket = {
    async get(k) {
      reads.push(k);
      if (!rows.has(k)) return null;
      const v = rows.get(k), bytes = Buffer.from(v);
      return {size: bytes.length, etag: "test", text: async () => v, json: async () => JSON.parse(v), body: bytes};
    },
    async head(k) { return rows.has(k) ? {size: Buffer.byteLength(rows.get(k)), etag:"test"} : null; },
    async put(k,v) { store(k, v); return {etag:"test"}; },
  };
  const user = {id:"sample",username:"member-example",email:"member@example.invalid"};
  const seedUser = (u) => ["username","email","id"].forEach(field => store(accountKey("users",field,u[field]), u));
  seedUser(user);
  const env = {REPORT_BUCKET: bucket, ACCOUNT_STORE_MODE: "r2", AUTH_SECRET: signing, PASSWORD_SECRET: signing,
    CATALOG_URL: "https://fixture.invalid/catalog.json", PASSWORD_RULES_URL:"https://fixture.invalid/password_rules.json"};
  const auth = u => {
    const body = Buffer.from(JSON.stringify({kind:"user",sub:u.id,username:u.username,email:u.email,iat:Math.floor(Date.now()/1000),exp:Math.floor(Date.now()/1000)+900})).toString("base64url");
    return body+"."+createHmac("sha256", signing).update("portal:account-token:v1:"+body).digest("base64url");
  };
  const call = (path, u, data) => worker.fetch(new Request("https://kcdesk.com/api/"+path,{
    method: data ? "POST" : "GET", headers: {...(u ? {Authorization:"Bearer "+auth(u)} : {}), ...(data?{"Content-Type":"application/json"}:{})},
    ...(data ? {body: JSON.stringify(data)} : {}),
  }), env, {});
  store("edge-static/runtime-data/catalog.json", {items:[
    {id:report, title:"A private title",bank_code:"ＪＥＦ",filename:"private.pdf", available:true, r2_key:"reports/"+report+".pdf", source_hash:"never-expose"},
    {id:textOnly,title:"012-杰富瑞：私有报告",filename:"archive.pdf",available:false,date_folder:"260201"},
    {id:other,title:"Jefferies earnings outlook",bank_name:"UBS",filename:"public.pdf", available:true,r2_key:"reports/"+other+".pdf"},
  ]});
  const body = "Publisher-specific analysis of enterprise earnings. A detailed view of pricing trends, unit sales and margins with sufficient evidence across sectors. ".repeat(4);
  const catalogKey = "edge-static/runtime-data/catalog.json";
  store(catalogKey,{...JSON.parse(rows.get(catalogKey)),member_only_text:{schema_version:1,items:[{id:textOnly,text:body}]}});
  store("edge-static/runtime-data/search_index.json",{items:[{id:other,text:body}]});
  for (const id of [report,other]) store("reports/"+id+".pdf","%PDF-synthetic");
  const chart = id => ({image_id:id,title:"Synthetic figure",description:"Annual sales",analysis_version:"chart-search-v2",quality_score:90,content_kind:"chart"});
  store("_chart-search/v1/index.json",{reports:[
    {report_id:report,title:"A private title",charts:[chart(pic)]},{report_id:other,title:"Jefferies earnings outlook",charts:[chart(publicPic)]}
  ]});
  for (const id of [pic,publicPic]) store("_chart-search/v1/images/"+id+".jpg","synthetic-image");
  const membership = (status="active", days=3, u=user) => store(accountKey("entitlements",u.email),
    {email:u.email,plan:"annual",status,lifetime:false,current_period_end:expires(days)});
  const grant = values => store(accountKey("access",user.email),{
    id:"grant",email:user.email,access_mode:"all",status:"active",current_period_end:expires(30),lifetime:false,
    download_limit:0,download_count:0,download_items:[],institutions:[],industries:[],page_ranges:[],duration_value:"1",...values,
  });
  return {store,call,user,membership,grant,seedUser,reads,rows};
}

async function gone(response,path){
  assert.equal(response.status,410,path);
  assert.equal((await response.json()).error_code,"publisher_retired");
  assert.match(response.headers.get("cache-control"),/no-store/);
  assert.match(response.headers.get("x-robots-tag"),/noindex/);
}

test("anonymous, ordinary, subscribed, lifetime, admin, password and purchase cannot access retired content", async () => {
  const f=fixture(), u=f.user, admin={id:"super",username:"admin-a",email:"admin-a@users.portal.example.invalid"};
  f.seedUser(admin);
  const protectedPaths=["member/reports","member/reports?scope=text&q=enterprise","member/reports?id="+other,
    "charts/image?id="+pic,"charts?image="+pic,"charts?member_only=1","report-text?report_id="+textOnly,"report-text?report_id="+report,
    "entitlement?report_id="+report];
  for (const [identity,prepare] of [[null,()=>{}],[u,()=>{}],[u,()=>f.membership()],[u,()=>f.grant({lifetime:true})],
       [admin,()=>f.membership("active",30,admin)],[u,()=>f.store(accountKey("purchases","catalog",report,u.email),{email:u.email,report_id:report,source:"catalog",status:"active"})]]) {
    prepare();
    for(const path of protectedPaths) await gone(await f.call(path,identity),path);
    await gone(await f.call("download",identity,{id:report,password:"some-password"}));
    await gone(await f.call("download",identity,{id:report}));
    const gallery=await (await f.call("charts",identity)).json();
    assert.deepEqual(gallery.items.map(x=>x.image_id),[publicPic]);
  }
  assert.equal((await f.call("charts/image?id="+publicPic)).status,200);
  assert.equal((await f.call("download",admin,{id:other})).status,200);
  assert.equal(f.reads.includes("reports/"+report+".pdf"),false);
  assert.equal(f.reads.includes("_chart-search/v1/images/"+pic+".jpg"),false);
  assert.equal(f.reads.includes("edge-static/runtime-data/search_index.json"),false);
});

test("retired IDs remain gone after full publishing removes their metadata and texts",async()=>{
  const f=fixture(), key="edge-static/runtime-data/catalog.json";
  const catalog=JSON.parse(f.rows.get(key));
  catalog.items=catalog.items.filter(row=>row.id===other);catalog.retired_report_ids=[report,textOnly];
  delete catalog.member_only_text;f.store(key,catalog);f.membership();
  await gone(await f.call("download",f.user,{id:report}));
  await gone(await f.call("report-text?report_id="+textOnly,f.user));
  await gone(await f.call("charts/image?id="+pic,f.user));
});

test("every historical URL is permanently unavailable without reading catalog, account or PDF",async()=>{
  const f=fixture();f.membership();
  assert.equal(retiredIds.length,68);
  for(const id of retiredIds){
    await gone(await f.call("download",f.user,{id}));
    await gone(await f.call("report-text?report_id="+id));
    await gone(await f.call("entitlement?report_id="+id));
  }
  assert.deepEqual(f.reads,[]);
});

test("old AI responses with a retired source ID or restricted evidence are unavailable, even to subscribers",async()=>{
  const f=fixture(), id="a".repeat(32); f.membership();
  const key="_report-chat-public/v1/items/"+id+".json";
  const record={id,published:true,question:"Historical answer",response:{sources:[{id:report,title:"Unattributed evidence"}],answer:"private derived answer"}};
  f.store(key,record);
  await gone(await f.call("report-chat/popular?id="+id,f.user));
});

test("external discovery, direct detail, preparation status and previews exclude every account without fetching their preview asset", async t => {
  const f = fixture(); const id="1256239582803005440"; const attempts=[];
  t.mock.method(globalThis,"fetch",async url=>{
    attempts.push(String(url));
    const result=String(url).includes("/reports/"+id)
      ? {main:{id,title:"A private title",institution_name:"Jefferies Research",preview_image:"https://files.reportify.cn/fixture.jpeg"}}
      : {items:[{report_id:id,title:"A private title",institution_name:"Jefferies Research"},{report_id:"1256239582803005441",title:"Other publisher",institution_name:"Example Research"}],total_page:1};
    return Response.json(result);
  });
  const guest=await (await f.call("external/search?q=research",null)).json();
  assert.deepEqual(guest.items.map(x=>x.title),["Other publisher"]);
  await gone(await f.call("external/item?id="+id,f.user));
  await gone(await f.call("external/preview?id="+id,f.user));
  await gone(await f.call("external/preview?id="+id));
  await gone(await f.call("external/pdf?id="+id));
  await gone(await f.call("external/status?id="+id));
  assert.equal(attempts.some(x=>x.includes("fixture.jpeg")),false);
  f.membership();
  const member=await (await f.call("external/search?q=research",f.user)).json();
  assert.equal(member.items.some(x=>x.id===id),false);
  await gone(await f.call("external/item?id="+id,f.user));
  const again=await (await f.call("external/search?q=research",null)).json();
  assert.equal(again.items.some(x=>x.id===id),false);
});


test("older releases do not fall back to the full index for protected text", async () => {
  const f=fixture(), key="edge-static/runtime-data/catalog.json";
  const catalog=JSON.parse(f.rows.get(key)); delete catalog.member_only_text; f.store(key,catalog); f.membership();
  await gone(await f.call("member/reports?scope=text&q=private",f.user));
  await gone(await f.call("report-text?report_id="+textOnly,f.user));
  assert.equal(f.reads.includes("edge-static/runtime-data/search_index.json"),false);
});


test("news published by Jefferies is gone, while independent coverage of its shares remains available", async()=>{
  const f=fixture();
  const article={title:"Jefferies earnings outlook",summary:"Analysts discuss an earnings release."};
  await gone(await f.call("newsfeed/article",null,{article:{...article,source:"Jefferies Research"}}));
  await gone(await f.call("newsfeed/article",null,{article:{...article,source:"Finance",url:"https://research.jefferies.com/story"}}));
  const allowed=await f.call("newsfeed/article",null,{article:{...article,source:"Independent Press",url:"https://news.example.invalid/story"}});
  assert.equal(allowed.status,200);
  assert.match(await allowed.text(),/"type":"done"/);
});
