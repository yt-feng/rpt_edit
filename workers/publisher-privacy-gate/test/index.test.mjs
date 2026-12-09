import assert from "node:assert/strict";
import test from "node:test";
import {createHash} from "node:crypto";
import gate from "../src/index.js";

const HOST="publisher.test",BASE="https://"+HOST,OLD="1".repeat(32),NEW="2".repeat(32),ID="asset-07";
const P="policy/test/",text="sanitized fixture",hash=createHash("sha256").update(text).digest("hex");
const enc=new TextEncoder(), byteBody=s=>new Response(s).body, digest=s=>createHash("sha256").update(s).digest("hex");
const desc={key:P+"objects/"+hash,content_type:"application/json",sha256:hash,size:enc.encode(text).length};
function payload(){
  return {schema_version:1,release_id:OLD,blocked_report_ids:[ID],blocked_paths:["/reports/"+ID+".html","/blog/old-private.html"],managed_shared_paths:["data/catalog.json","data/report_details/as.json","sitemap-baidu.xml","ja/index.html","data/unprepared.json"],replacements:{"data/catalog.json":desc,"data/report_details/as.json":desc,"sitemap-baidu.xml":desc,"ja/index.html":desc}};
}
function fixture(m=payload()){
  let active=OLD, clean=false, hidden=true;
  const calls=[], originCalls=[], objects=new Map(), originBodies=new Map(),
      privatePrefix="edge-static/runtime-data/releases/"+NEW+"/", privateData=JSON.stringify({items:[{id:ID}],member_only_blog_slugs:[],member_only_text:{items:[{id:ID}]}},null,2)+"\n";
  const put=(k,s,sha=digest(s))=>objects.set(k,{s,sha});
  put(desc.key,text);
  put(privatePrefix+"catalog.json",privateData);
  put(privatePrefix+"manifest.json",JSON.stringify({schema_version:1,release_id:NEW,prefix:privatePrefix,files:{"catalog.json":{sha256:digest(privateData),size:enc.encode(privateData).length}}}));
  const make=(key,get,range)=>{
    const row=objects.get(key);if(!row)return null;
    const obj={size:enc.encode(row.s).length,customMetadata:{sha256:row.sha},json:async()=>JSON.parse(row.s)};
    if(get && range){obj.range=range;obj.body=byteBody(enc.encode(row.s).slice(range.offset,range.offset+range.length));}
    else if(get)obj.body=byteBody(row.s);return obj;
  };
  const env={SITE_HOST:HOST,PRIVACY_PREFIX:P,PRIVACY_MANIFEST:m,PRIVACY_BUCKET:{
    async get(k,options){calls.push(["get",k,options]);return make(k,true,options?.range);},async head(k){calls.push(["head",k]);return make(k,false);}},
    ORIGIN:{async fetch(r){originCalls.push(r);const u=new URL(r.url),path=u.pathname;
      const body=(s,opts={})=>new Response(r.method==="HEAD"?null:s,{headers:{"content-length":String(enc.encode(s).length),"etag":'"origin-fresh"',...opts.headers},status:opts.status||200});
      if(path==="/.well-known/edge-state") return Response.json({schema_version:1,release_id:active});
      const known=path.match(/^\/.well-known\/edge-release\/([a-f0-9]+)\/(.*)$/);
      if(known){
        if(known[1]!==active)return body("",{status:404});
        if(originBodies.has(known[2]))return body(originBodies.get(known[2]));
        if(known[2]==="data/catalog.json")return body(JSON.stringify({schema_version:1,items:clean?[{id:"other",bank:"Other",title:"Coverage of Jefferies"}]:[{id:ID,bank:"JEF"}]},null,2)+"\n");
        if(known[2].includes("reports/institutions/jefferies/")||known[2].includes("/"+ID+".html"))return body("",{status:hidden?410:200});
      }
      return body("ordinary origin");}}};
  return {env,calls,originCalls,objects,put,privatePrefix,originBodies,setActive:v=>active=v,setClean:v=>clean=v,setHidden:v=>hidden=v,
    fetch:(p,options)=>gate.fetch(new Request(BASE+p,options),env)};
}
test("retired locale page, institution, static text and metadata aliases are 410 without consulting origin",async()=>{
  const f=fixture();
  for(const path of ["/reports/"+ID+".html?x=1","/ja/reports/"+ID,"/ko/reports/%61sset-07/index.html","/zh-Hant/reports/institutions/富瑞/","/reports/institutions/JEFFERIES.html","/data/reports/"+ID+"/metadata.json","/fr/data/report_text/"+ID+".txt","/data/i18n/ja/report_details/"+ID+".json","/.well-known/edge-release/"+OLD+"/ar/reports/"+ID+".html","/es/blog/old-private","/blog/old-private.html","/data/i18n/cache-v1.json.gz"]) {
    for(const method of ["GET","HEAD"]){
      const resp=await f.fetch(path,{method,headers:{range:"bytes=1-2","if-none-match":'"legacy"'}});
      assert.equal(resp.status,410,path);assert.equal(resp.headers.get("x-publisher-privacy"),"blocked");assert.match(resp.headers.get("x-robots-tag"),/noindex/);assert.equal(resp.headers.get("cache-control"),"no-store");assert.equal(await resp.text(),"");
    }
  }
  assert.equal(f.originCalls.length,0);assert.equal(f.calls.length,0);
});
test("unrelated reports, subject mentions, other data and membership pass through without modification",async()=>{
  const f=fixture();
  for(const p of ["/reports/control.html","/reports/institutions/other/","/data/report_details/zz.json","/reports/jefferies-industry-subject.html","/report.html?id="+ID,"/ja/report.html?id="+ID,"/api/member/reports","/api/download?id="+ID,"/en/blog/control.html","/data/other.json"]){
    const r=await f.fetch(p,{headers:{authorization:"Bearer fictional"}});assert.equal(await r.text(),"ordinary origin");assert.equal(r.headers.get("x-publisher-privacy"),null);assert.equal(f.originCalls.at(-1).headers.get("authorization"),"Bearer fictional");
  }
  assert.equal(f.calls.length,0);
});
test("decoded path validation, dedicated host and untouched method behavior",async()=>{
  const f=fixture();
  for(const p of ["/reports/%FF","/reports/a%2fb%2f%2f","/reports/%5Ctest","/reports/%00x"])assert.equal((await f.fetch(p)).status,400);
  assert.equal((await gate.fetch(new Request("https://gate.workers.dev/reports/control.html"),f.env)).status,404);assert.equal(f.originCalls.length,0);
  assert.equal(await(await f.fetch("/api/member/reports",{method:"POST"})).text(),"ordinary origin");
});
test("only the exact www pinned release endpoint redirects to canonical HTTPS",async()=>{
  const f=fixture(),path="/.well-known/edge-release/"+OLD+"/data/catalog.json?x=1&x=%2F";
  for(const method of ["GET","HEAD"]){
    const r=await gate.fetch(new Request("http://www."+HOST+":8080"+path,{method}),f.env);
    assert.equal(r.status,301);assert.equal(r.headers.get("location"),BASE+path);
    assert.equal(r.headers.get("cache-control"),"no-store");assert.equal(await r.text(),"");
  }
  for(const [url,method] of [["https://www."+HOST+path,"POST"],["https://www."+HOST+"/reports/","GET"],
       ["https://deep.www."+HOST+path,"GET"],["https://www."+HOST+".invalid"+path,"GET"]]){
    const r=await gate.fetch(new Request(url,{method}),f.env);assert.equal(r.status,404);assert.equal(r.headers.get("location"),null);
  }
  assert.equal(f.originCalls.length,0);assert.equal(f.calls.length,0);
  assert.equal((await f.fetch("/.well-known/edge-release/"+OLD+"/data/catalog.json")).status,200);
});
test("shared replacements ignore all old conditional/range validators, preserve HEAD parity and pin protection",async()=>{
  const f=fixture();
  for(const p of ["/data/catalog.json?old", "/data/report_details/as.json","/.well-known/edge-release/"+OLD+"/data/catalog.json","/ja/", "/ja/index.html"]){
    for(const method of ["HEAD","GET"]){
      const r=await f.fetch(p,{method,headers:{range:"bytes=0-2","if-none-match":'"old"',"if-modified-since":"Thu, 01 Jan 2099 00:00:00 GMT"}});
      assert.equal(r.status,200,p);assert.equal(r.headers.get("x-publisher-privacy"),"filtered");assert.equal(r.headers.get("etag"),null);assert.equal(r.headers.get("content-length"),String(desc.size));assert.equal(r.headers.get("accept-ranges"),"bytes");assert.equal(await r.text(),method==="HEAD"?"":text);
      if(p.startsWith("/ja"))assert.equal(r.headers.get("content-language"),"ja");
    }
  }
  assert.equal((await f.fetch("/.well-known/edge-release/"+NEW+"/data/catalog.json")).status,404);
  assert.equal(f.originCalls.filter(r=>!r.url.endsWith("/.well-known/edge-state")).length,0);
});
test("only checked sanitized bytes satisfy single fixed ranges on the public and pinned search index",async()=>{
  const s='A界B'.repeat(600),raw=enc.encode(s),h=digest(s),path='data/search_index.json';
  const d={...desc,sha256:h,key:P+'objects/'+h,size:raw.length};
  const m=payload();m.replacements[path]=d;
  const f=fixture(m);f.put(d.key,s);
  for(const prefix of ['/', '/.well-known/edge-release/'+OLD+'/']){
    const r=await f.fetch(prefix+path,{headers:{range:"bytes=0-1023"}});
    assert.equal(r.status,206);assert.equal(r.headers.get("content-range"),'bytes 0-1023/'+raw.length);
    assert.equal(r.headers.get("content-length"),'1024');assert.equal(r.headers.get("x-origin-class"),'edge-static');
    assert.equal(r.headers.get("cache-control"),'no-store');assert.equal(r.headers.get("x-publisher-privacy"),'filtered');
    assert.deepEqual(new Uint8Array(await r.arrayBuffer()),raw.slice(0,1024));
    assert.deepEqual(f.calls.at(-1),['get',d.key,{range:{offset:0,length:1024}}]);
  }
  const last=await f.fetch('/'+path,{headers:{range:'bytes='+(raw.length-1)+'-999999'}});
  assert.equal(last.status,206);assert.deepEqual(new Uint8Array(await last.arrayBuffer()),raw.slice(-1));
  for(const value of ['bytes='+raw.length+'-99999','bytes=7-2']){
    const r=await f.fetch('/'+path,{headers:{range:value}});
    assert.equal(r.status,416);assert.equal(r.headers.get("content-range"),'bytes */'+raw.length);assert.equal(await r.text(),'');
  }
  for(const value of ['bytes=-5','bytes=0-','bytes=0-3,7-9','bytes=999999999999999999999-123']){
    assert.equal((await f.fetch('/'+path,{headers:{range:value}})).status,200);
  }
  for(const key of ['If-Range','If-Match','If-None-Match','If-Modified-Since','If-Unmodified-Since']){
    const r=await f.fetch('/'+path,{headers:{range:'bytes=0-3',[key]:'stale'}});
    assert.equal(r.status,200);assert.equal(r.headers.get('content-range'),null);assert.equal(await r.text(),s);
  }
  const head=await f.fetch('/'+path,{method:'HEAD',headers:{range:'bytes=0-1'}});
  assert.equal(head.status,200);assert.equal(head.headers.get('content-length'),String(raw.length));assert.equal(await head.text(),'');
  f.put(d.key,s,'f'.repeat(64));
  for(const range of ['bytes=0-3','bytes=99999-99999'])assert.equal((await f.fetch('/'+path,{headers:{range}})).status,503);
  assert.equal(f.originCalls.filter(r=>!r.url.endsWith('/.well-known/edge-state')).length,0);
});
test("encoded replacements ignore ranges, and wrong R2 range metadata is never served",async()=>{
  const a=payload(),key='data/catalog.json';a.replacements[key]={...desc,content_encoding:'gzip'};
  const compressed=fixture(a);const r=await compressed.fetch('/'+key,{headers:{range:'bytes=0-2'}});
  assert.equal(r.status,200);assert.equal(r.headers.get('accept-ranges'),'none');assert.equal(r.headers.get('content-range'),null);
  const f=fixture(),get=f.env.PRIVACY_BUCKET.get.bind(f.env.PRIVACY_BUCKET);
  f.env.PRIVACY_BUCKET.get=(k)=>get(k); // Storage returned the full object for a requested slice.
  assert.equal((await f.fetch('/'+key,{headers:{range:'bytes=0-2'}})).status,503);
});
test("valid ranges and 416 use only the verified immutable successor's offsets",async()=>{
  const f=fixture(),path='data/search_index.json',s='safe-new!'.repeat(250);
  f.env.PRIVACY_MANIFEST.replacements[path]=desc;f.setActive(NEW);f.setClean(true);
  const original=f.env.ORIGIN.fetch.bind(f.env.ORIGIN);const calls=[];
  f.env.ORIGIN.fetch=async r=>{
    if(new URL(r.url).pathname!==('/.well-known/edge-release/'+NEW+'/'+path))return original(r);
    calls.push(r);const range=r.headers.get('range');
    if(range==='bytes=0-1023')return new Response(s.slice(0,1024),{status:206,headers:{'content-range':'bytes 0-1023/'+s.length,'content-length':'1024','x-origin-class':'edge-static'}});
    if(range==='bytes=99999-100000')return new Response(null,{status:416,headers:{'content-range':'bytes */'+s.length}});
    return new Response(s);
  };
  const query={headers:{range:'bytes=0-1023',authorization:'Bearer fixture',cookie:'fixture=1'}};
  const r=await f.fetch('/'+path,query);assert.equal(r.status,206);assert.equal(await r.text(),s.slice(0,1024));
  assert.equal(calls[0].headers.get('accept-encoding'),'identity');
  assert.equal(calls[0].headers.get('authorization'),null);assert.equal(calls[0].headers.get('cookie'),null);
  const past=await f.fetch('/'+path,{headers:{range:'bytes=99999-100000'}});
  assert.equal(past.status,416);assert.equal(past.headers.get('content-range'),'bytes */'+s.length);
  const stale=await f.fetch('/'+path,{headers:{range:'bytes=0-1023','if-range':'"old"'}});
  assert.equal(stale.status,200);assert.equal(await stale.text(),s);assert.equal(calls.at(-1).headers.get('range'),null);
  f.setActive(OLD);
  assert.equal((await f.fetch('/'+path,{headers:{range:'bytes=0-2'}})).headers.get('x-publisher-privacy'),'filtered');
});
test("missing descriptor, escaped key, missing object or mismatched checksum fails only the declared asset",async()=>{
  for(const mode of ["absent","bad key","bad metadata","bad length"]){
    const m=payload();if(mode==="bad key")m.replacements["data/catalog.json"]={...desc,key:"elsewhere/objects/"+hash};
    const f=fixture(m);
    if(mode==="absent")f.objects.delete(desc.key);
    if(mode==="bad metadata")f.put(desc.key,text,"0".repeat(64));
    if(mode==="bad length")f.put(desc.key,text+"new",hash);
    assert.equal((await f.fetch("/data/catalog.json")).status,503,mode);
    assert.equal((await f.fetch("/data/unprepared.json")).status,503);
    assert.equal((await f.fetch("/reports/control.html")).status,200);
  }
});
test("a clean successor passes exact release bytes, stale conditions are discarded and rollback returns the overlay",async()=>{
  const f=fixture();f.setClean(true);f.setActive(NEW);
  const p="/sitemap-baidu.xml";f.originBodies.set("sitemap-baidu.xml","new clean sitemap");
  const r=await f.fetch(p,{headers:{"if-none-match":'"pre-policy"',range:"bytes=0-2"}});assert.equal(await r.text(),"new clean sitemap");assert.equal(r.headers.get("etag"),'"origin-fresh"');assert.equal(f.originCalls.at(-1).headers.get("range"),null);assert.equal(f.originCalls.at(-1).headers.get("if-none-match"),null);
  const privateReads=f.calls.length;assert.equal(await(await f.fetch("/.well-known/edge-release/"+NEW+"/sitemap-baidu.xml")).text(),"new clean sitemap");assert.equal(f.calls.length,privateReads);
  f.setActive(OLD);assert.equal(await(await f.fetch(p)).text(),text);assert.equal((await f.fetch("/reports/"+ID+".html")).status,410);
});
test("a new slot without the privacy build, a dirty public catalog or a surviving detail stays sanitized",async()=>{
  for(const mode of ["old writer","dirty","retained page"]){
    const f=fixture();f.setActive(NEW);f.setClean(mode!=="dirty");f.setHidden(mode!=="retained page");
    if(mode==="old writer")f.objects.delete(f.privatePrefix+"catalog.json");
    assert.equal(await(await f.fetch("/sitemap-baidu.xml")).text(),text,mode);
  }
});
test("R2-only manifest, route-only embedded manifest and failure do not allow raw protected content",async()=>{
  const f=fixture();f.put(P+"manifest.json",JSON.stringify(payload()));delete f.env.PRIVACY_MANIFEST;
  assert.equal((await f.fetch("/reports/"+ID+".html")).status,410);
  const phase1=fixture({...payload(),managed_shared_paths:[],replacements:{}});delete phase1.env.PRIVACY_BUCKET;
  assert.equal((await phase1.fetch("/reports/"+ID+".html")).status,410);assert.equal((await phase1.fetch("/data/catalog.json")).headers.get("x-publisher-privacy"),null);
  const broken=fixture({});assert.equal((await broken.fetch("/reports/"+ID+".html")).status,503);assert.equal((await broken.fetch("/api/member/reports")).status,200);
});
test("successor rejects new issuer IDs, unknown catalogs, embedded private fields and retained localized pages",async()=>{
  for(const candidate of [
    {items:[{id:"unseen",bank:"Other",filename:"０１ 【ＪＥＦ】 provider.pdf"}]},
    {items:[{id:"unseen",institution_name:"富瑞证券"}]},
    {items:[{id:"other"}],member_only_text:{items:[]}},
    {unexpected:[]}
  ]){
    const f=fixture();f.setActive(NEW);f.setClean(true);f.originBodies.set("data/catalog.json",JSON.stringify(candidate,null,2)+"\n");
    assert.equal(await(await f.fetch("/sitemap-baidu.xml")).text(),text);
  }
  const retained=fixture();retained.setActive(NEW);retained.setClean(true);retained.originBodies.set("ja/reports/"+ID+".html","old");
  assert.equal(await(await retained.fetch("/sitemap-baidu.xml")).text(),text);
});
