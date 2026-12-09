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
    {id:other,title:"UBS research about Jefferies stock",bank_name:"UBS",filename:"public.pdf", available:true,r2_key:"reports/"+other+".pdf"},
  ]});
  const body = "Publisher-specific analysis of enterprise earnings. A detailed view of pricing trends, unit sales and margins with sufficient evidence across sectors. ".repeat(4);
  const catalogKey = "edge-static/runtime-data/catalog.json";
  store(catalogKey,{...JSON.parse(rows.get(catalogKey)),member_only_text:{schema_version:1,items:[{id:textOnly,text:body}]}});
  store("edge-static/runtime-data/search_index.json",{items:[{id:other,text:body}]});
  for (const id of [report,other]) store("reports/"+id+".pdf","%PDF-synthetic");
  const chart = id => ({image_id:id,title:"Synthetic figure",description:"Annual sales",analysis_version:"chart-search-v2",quality_score:90,content_kind:"chart"});
  store("_chart-search/v1/index.json",{reports:[
    {report_id:report,title:"A private title",charts:[chart(pic)]},{report_id:other,title:"UBS research about Jefferies stock",charts:[chart(publicPic)]}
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

test("member catalog, full text, PDF, chart metadata and chart bytes enforce the same subscription even after a successful access", async () => {
  const f = fixture(), u=f.user;
  for (const identity of [null,u]) {
    for (const path of ["member/reports","member/reports?id="+report,"charts/image?id="+pic,"charts?member_only=1"]) {
      const res = await f.call(path,identity);
      assert.equal(res.status,identity?403:401,path);
      assert.match(res.headers.get("cache-control"),/no-store/);
    }
    const gallery = await (await f.call("charts",identity)).json();
    assert.deepEqual(gallery.items.map(x=>x.image_id),[publicPic]);
  }
  f.membership();
  const catalog = await (await f.call("member/reports",u)).json();
  assert.deepEqual(catalog.items.map(x=>x.id),[report,textOnly]);
  assert.doesNotMatch(JSON.stringify(catalog),/never-expose|r2_key|source_hash/);
  assert.deepEqual((await (await f.call("member/reports?scope=text&q=enterprise",u)).json()).items,[{id:textOnly}]);
  assert.equal((await f.call("member/reports?id="+other,u)).status,404);
  assert.equal((await f.call("download",u,{id:report})).status,200);
  const text = await f.call("report-text?report_id="+textOnly,u);
  assert.match((await text.json()).text,/enterprise earnings/);
  const filtered = await (await f.call("charts?member_only=1&page=1&page_size=1",u)).json();
  assert.deepEqual(filtered.items.map(x=>x.image_id),[pic]);
  assert.equal(filtered.total,1);
  const image = await f.call("charts/image?id="+pic,u);
  assert.equal(image.status,200); assert.match(image.headers.get("cache-control"),/private, no-store/);
  f.membership("active",-1);
  assert.equal((await f.call("member/reports",u)).status,403);
  assert.equal((await f.call("charts/image?id="+pic,u)).status,403);
  assert.equal((await f.call("charts/image?id="+publicPic)).status,200);
  assert.equal(f.reads.includes("edge-static/runtime-data/search_index.json"),false);
});

test("roles, passwords, one-report ownership, trials and revoked subscriptions cannot grant Jefferies access", async () => {
  const f = fixture(), u = f.user;
  const reportPassword = id => {
    const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
    const bits = [...createHmac("sha256", signing).update("portal-suite:" + id).digest()].map(n=>n.toString(2).padStart(8,"0")).join("");
    const code = bits.slice(0,60).match(/.{5}/g).map(b=>alphabet[parseInt(b,2)]).join("");
    return "PORTAL-"+code.match(/.{4}/g).join("-");
  };
  assert.equal((await f.call("download",null,{id:other,password:reportPassword(other)})).status,200);
  for (const status of ["trialing","past_due","paused","canceled"]) {
    f.membership(status);
    assert.equal((await f.call("member/reports",u)).status,403,status);
  }
  f.grant({duration_value:"trial_3d",download_limit:10});
  assert.equal((await f.call("member/reports",u)).status,403);
  f.grant({access_mode:"filters",institutions:["Jefferies"]});
  assert.equal((await f.call("member/reports",u)).status,403);
  const admin = {id:"super",username:"admin-a",email:"admin-a@users.portal.example.invalid"};
  f.seedUser(admin);
  assert.equal((await f.call("member/reports",admin)).status,403);
  f.store(accountKey("purchases","catalog",report,u.email),{email:u.email,report_id:report,source:"catalog",status:"active"});
  assert.equal((await f.call("download",u,{id:report,password:reportPassword(report)})).status,403);
  assert.equal((await f.call("download",null,{id:report,password:reportPassword(report)})).status,401);
  assert.equal((await f.call("download",u,{id:report})).status,403);
  assert.equal(f.reads.includes("reports/"+report+".pdf"),false);
  f.grant({});
  assert.equal((await f.call("member/reports",u)).status,200);
  f.grant({access_mode:"none",status:"inactive",updated_at:new Date().toISOString()}); f.membership();
  assert.equal((await f.call("member/reports",u)).status,403);
});

test("external discovery, direct detail and single-page previews exclude nonmembers without fetching their preview asset", async t => {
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
  assert.equal((await f.call("external/item?id="+id,f.user)).status,403);
  assert.equal((await f.call("external/preview?id="+id,f.user)).status,403);
  assert.equal(attempts.some(x=>x.includes("fixture.jpeg")),false);
  f.membership();
  const member=await (await f.call("external/search?q=research",f.user)).json();
  assert.equal(member.items.some(x=>x.id===id),true);
  assert.equal((await f.call("external/item?id="+id,f.user)).status,200);
  const again=await (await f.call("external/search?q=research",null)).json();
  assert.equal(again.items.some(x=>x.id===id),false);
});


test("older releases do not fall back to the full index for protected text", async () => {
  const f=fixture(), key="edge-static/runtime-data/catalog.json";
  const catalog=JSON.parse(f.rows.get(key)); delete catalog.member_only_text; f.store(key,catalog); f.membership();
  assert.equal((await f.call("member/reports?scope=text&q=private",f.user)).status,503);
  assert.equal((await f.call("report-text?report_id="+textOnly,f.user)).status,503);
  assert.equal(f.reads.includes("edge-static/runtime-data/search_index.json"),false);
});
