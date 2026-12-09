// This module is bundled in the trusted deployment job. Its generated manifest is private.
const EMBEDDED_MANIFEST = /*__PUBLISHER_MANIFEST__*/ null;
const REL = /^[0-9a-f]{32}$/;
const SHA = /^[0-9a-f]{64}$/;
const LOCALE = /^(?:[a-z]{2,3}(?:-[a-z]{2,4})?)\//i;
const RELEASE_PATH = /^\/\.well-known\/edge-release\/([0-9a-f]{32})(?:\/(.*))?$/;
const checked = new WeakMap();
const manifests = new WeakMap();
const restrictive = {"cache-control":"no-store","cloudflare-cdn-cache-control":"no-store",
  "cdn-cache-control":"no-store","x-origin-class":"edge-static","x-content-type-options":"nosniff"};
function closed(status, marker) {
  return new Response(null,{status,headers:{...restrictive,"x-robots-tag":"noindex, nofollow, noarchive","x-publisher-privacy":marker}});
}
function relative(value) {
  if (typeof value !== "string" || /[\\\u0000-\u001f\u007f]/u.test(value) || value.includes("//")) throw Error("path");
  const key=value.replace(/^\//,"");
  if (key.split("/").some(p=>p==="."||p==="..")) throw Error("path");
  return key;
}
function variants(path) {
  if (!path || path.endsWith("/")) return [path+"index.html",path];
  const end=path.split("/").pop();
  return end.includes(".") ? [path] : [path,path+".html",path+"/index.html",path+"/"];
}
function local(path) { return path.replace(LOCALE,""); }
function institution(path) {
  return /^reports\/institutions\/(?:jefferies|jef|杰富瑞|傑富瑞|富瑞)(?:\/|(?:\.html)?$)/iu.test(path.normalize("NFKC"));
}
function isDirect(path,ids) {
  const parts=path.split("/").filter(Boolean);
  if (parts[0]==="reports" && parts.length>=2 && parts.length<=3) {
    const id=parts[1].replace(/\.(?:html?|json|txt|pdf)(?:\.gz)?$/i,"");
    if(ids.has(id) && (parts.length===2 || /^(?:index(?:\.html)?|metadata(?:\.json)?|(?:full)?text(?:\.(?:txt|json))?)$/i.test(parts[2]))) return true;
  }
  const data=path.replace(/^data\/i18n\/[a-z]{2,3}(?:-[a-z]{2,4})?\//i,"data/");
  const m=/^data\/(?:reports?|report[_-](?:details?|metadata|texts?|fulltexts?|files?)|metadata|fulltexts?)\/([^/]+)(?:\/(index\.html|metadata(?:\.json)?|(?:full)?text(?:\.(?:txt|json))?))?\/?$/i.exec(data);
  return Boolean(m && ids.has(m[1].replace(/(?:[._-](?:metadata|fulltext|text))?\.(?:html?|json|txt|pdf)(?:\.gz)?$/i,"")));
}
function readManifest(raw) {
  if (!raw || raw.schema_version!==1 || !REL.test(raw.release_id) || !Array.isArray(raw.blocked_paths) ||
      !Array.isArray(raw.blocked_report_ids) || !raw.blocked_report_ids.length ||
      !Array.isArray(raw.managed_shared_paths) || !raw.replacements || typeof raw.replacements!=="object" || Array.isArray(raw.replacements)) throw Error("manifest");
  const ids=new Set(raw.blocked_report_ids),blocked=new Set(),shared=new Set(),values=new Map();
  for(const id of ids) if(typeof id!=="string"||!id||id.includes("/")||id.length>256) throw Error("id");
  for(const path of raw.blocked_paths) for(const key of variants(relative(path))) blocked.add(key);
  for(const key of raw.managed_shared_paths) shared.add(relative(key));
  for(const [path,item] of Object.entries(raw.replacements)) {
    const key=relative(path);
    if(!item || !SHA.test(item.sha256) || !Number.isSafeInteger(item.size) || item.size<0 ||
        typeof item.content_type!=="string" || /[\r\n]/.test(item.content_type)) throw Error("descriptor");
    shared.add(key);values.set(key,item);
  }
  return {release:raw.release_id,ids,blocked,shared,values};
}
async function load(env) {
  if(manifests.has(env)) return manifests.get(env);
  let raw=EMBEDDED_MANIFEST ?? env.PRIVACY_MANIFEST;
  if(typeof raw==="string") raw=JSON.parse(raw);
  if(!raw) {
    if(!validPrefix(env.PRIVACY_PREFIX)) throw Error("namespace");
    const obj=await env.PRIVACY_BUCKET.get(env.PRIVACY_PREFIX+"manifest.json");
    if(!obj) throw Error("missing manifest");
    raw=await obj.json();
  }
  const m=readManifest(raw);manifests.set(env,m);return m;
}
function validPrefix(p) {
  return typeof p==="string" && /^[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_.-]+)*\/$/.test(p) && !p.split("/").some(x=>x==="."||x==="..");
}
function restrictedRow(row) {
  if(!row || typeof row!=="object" || typeof row.id!=="string" || !row.id) return true;
  const clean=v=>String(v||"").normalize("NFKC").replace(/[\u200b-\u200d\ufeff]/gu,"").trim();
  const issuer=/(?:^|[^a-z0-9])(?:jefferies|jef)(?![a-z0-9])|[杰傑]富瑞|富瑞/iu;
  const prefix=/^[\s\d._()【[\]-]*(?:jefferies|jef|[杰傑]?富瑞)(?![a-z0-9])/iu;
  return ["bank","bank_code","bank_name","institution","institution_name","institution_cn","institution_en","publisher","broker","org","orgName","securities"].some(k=>issuer.test(clean(row[k]))) ||
    ["filename","title","title_zh","title_cn","title_en","report_title","display_title","source_report_name"].some(k=>prefix.test(clean(row[k])));
}
function pinned(site,release,path) {
  const u=new URL(site);u.pathname="/.well-known/edge-release/"+release+"/"+path.split("/").map(encodeURIComponent).join("/");return u;
}
async function liveRelease(env,url) {
  const response=await env.ORIGIN.fetch(new Request(new URL("/.well-known/edge-state",url)));
  if(!response.ok) return "";
  const state=await response.json();
  return state.schema_version===1 && REL.test(state.release_id) ? state.release_id : "";
}
async function hasPrivateSplit(obj) {
  if(!obj || obj.size>64*1024*1024 || !obj.body) return false;
  // The producer serializes these two top-level properties on separate indented lines.
  // Escaped strings inside report content cannot match either marker.
  const a='\n  "member_only_blog_slugs": [', b='\n  "member_only_text": {';
  let tail="",hasA=false,hasB=false;
  const reader=obj.body.getReader(), decoder=new TextDecoder();
  try {
    for(;;) {
      const {value,done}=await reader.read(); if(done) break;
      const text=tail+decoder.decode(value,{stream:true});
      hasA ||= text.includes(a);hasB ||= text.includes(b);
      if(hasA&&hasB) return true;
      tail=text.slice(-64);
    }
    return false;
  } finally {await reader.cancel();}
}
// The release writer uses UTF-8 json.dumps(indent=2). Process one report at a
// time so verification can run while large public indexes stream to readers.
// Unrecognized serialization cannot attest a new release.
async function safePublicCatalog(response,m) {
  const len=Number(response.headers.get("content-length")), max=64*1024*1024;
  if(response.status!==200 || !response.body || !len || len>max) {await response.body?.cancel();return false;}
  const reader=response.body.getReader(), decoder=new TextDecoder("utf-8",{fatal:true});
  let rem="",bytes=0,started=false,complete=false,row=null,rowSize=0,count=0,root=false,end=false;
  function line(s) {
    if(s==="{") {if(root||end)return false;root=true;return true;}
    if(!root) return false;
    if(s==="}") {if(!complete||end)return false;end=true;return true;}
    if(end||/^  "member_only_/.test(s))return false;
    if(s==='  "items": [') {if(started)return false;started=true;return true;}
    if(!started||complete)return true;
    if(row===null) {
      if(s==="    {") {row=[s];rowSize=0;return true;}
      if(/^  \],?$/.test(s)) {complete=true;return true;}
      return false;
    }
    rowSize+=s.length;
    if(rowSize>512*1024)return false;
    if(/^    \},?$/.test(s)) {
      row.push("    }");
      const item=JSON.parse(row.join("\n"));row=null;
      if(restrictedRow(item)||m.ids.has(item.id))return false;
      count++;return true;
    }
    row.push(s);return true;
  }
  try{
    for(;;) {
      const {done,value}=await reader.read();
      if(done)break;
      bytes+=value.byteLength;if(bytes>max)return false;
      const lines=(rem+decoder.decode(value,{stream:true})).split("\n");rem=lines.pop();
      if(rem.length>512*1024)return false;
      for(const one of lines)if(!line(one))return false;
    }
    rem+=decoder.decode();if(rem&&!line(rem))return false;
    return bytes===len && root && end && complete && !row && count>0;
  } finally {await reader.cancel();}
}
async function verifySuccessor(env,url,release,m) {
  if(!env.PRIVACY_BUCKET) return false;
  const prefix="edge-static/runtime-data/releases/"+release+"/";
  const receipt=await env.PRIVACY_BUCKET.get(prefix+"manifest.json");
  if(!receipt) return false;
  const manifest=await receipt.json(), descriptor=manifest?.files?.["catalog.json"];
  if(manifest.schema_version!==1 || manifest.release_id!==release || manifest.prefix!==prefix || !SHA.test(descriptor?.sha256||"")) return false;
  const privateCatalog=await env.PRIVACY_BUCKET.get(prefix+"catalog.json");
  if(!privateCatalog || privateCatalog.size!==descriptor.size || privateCatalog.customMetadata?.sha256!==descriptor.sha256 || !await hasPrivateSplit(privateCatalog)) return false;
  const pub=await env.ORIGIN.fetch(new Request(pinned(url,release,"data/catalog.json")));
  if(!await safePublicCatalog(pub,m)) return false;
  const retired="reports/"+m.ids.values().next().value+".html";
  for (const path of ["reports/institutions/jefferies/",retired, ...["en","ko","ja","ar"].map(locale=>locale+"/"+retired)]) {
    const probe=await env.ORIGIN.fetch(new Request(pinned(url,release,path),{method:"HEAD"}));
    if(![404,410].includes(probe.status)) return false;
  }
  return true;
}
async function cleanSuccessor(env,url,release,m) {
  if(!release || release===m.release) return false;
  let rows=checked.get(env);
  if(!rows) {rows=new Set();checked.set(env,rows);}
  if(rows.has(release)) return true;
  if(await verifySuccessor(env,url,release,m)) {if(rows.size>=8)rows.clear();rows.add(release);return true;}
  return false;
}
function digest(obj) {
  if(obj.customMetadata?.sha256) return obj.customMetadata.sha256;
  return obj.checksums?.sha256 ? Array.from(new Uint8Array(obj.checksums.sha256), b=>b.toString(16).padStart(2,"0")).join("") : "";
}
function identityRepresentation(desc,key) {
  return !desc?.content_encoding && !/\.(gz|br)$/i.test(key) && !/^(?:application\/(?:x-)?gzip)(?:;|$)/i.test(desc?.content_type||"");
}
function fixedByteRange(request,desc,key) {
  if(request.method!=="GET" || !identityRepresentation(desc,key) ||
     ["if-range","if-none-match","if-modified-since","if-match","if-unmodified-since"].some(h=>request.headers.has(h))) return null;
  const match=/^bytes=(\d{1,16})-(\d{1,16})$/i.exec(request.headers.get("range")||"");
  if(!match) return null;
  const first=Number(match[1]),last=Number(match[2]);
  return Number.isSafeInteger(first) && Number.isSafeInteger(last) ? {first,last} : null;
}
async function replacement(request,env,desc,key) {
  if(!desc || !validPrefix(env.PRIVACY_PREFIX) || desc.key!==env.PRIVACY_PREFIX+"objects/"+desc.sha256) return closed(503,"unavailable");
  const head=request.method==="HEAD", bounds=fixedByteRange(request,desc,key);
  const invalid=bounds && (bounds.first>=desc.size || bounds.last<bounds.first);
  const slice=bounds && !invalid ? {offset:bounds.first,length:Math.min(bounds.last,desc.size-1)-bounds.first+1} : null;
  const bucket=env.PRIVACY_BUCKET;
  const obj=head || invalid ? await bucket.head(desc.key) :
    slice ? await bucket.get(desc.key,{range:slice}) : await bucket.get(desc.key);
  if(!obj || obj.size!==desc.size || digest(obj)!==desc.sha256 || (!head && !invalid && !obj.body) ||
     (slice && (obj.range?.offset!==slice.offset || obj.range?.length!==slice.length))) {
    await obj?.body?.cancel?.();return closed(503,"unavailable");
  }
  const headers=new Headers({...restrictive,"content-type":desc.content_type,"content-length":String(desc.size),
    "x-publisher-privacy":"filtered","accept-ranges":identityRepresentation(desc,key)?"bytes":"none",
    "access-control-allow-origin":"*","referrer-policy":"strict-origin-when-cross-origin","x-frame-options":"SAMEORIGIN"});
  const lang=key.match(/^(?:data\/i18n\/)?([a-z]{2,3}(?:-[a-z]{2,4})?)\//i)?.[1] || key.match(/^sitemap-(?:extended-)?([a-z]{2,3}(?:-[a-z]{2,4})?)\.xml$/i)?.[1] || "zh-Hans";
  headers.set("content-language",lang);
  if(desc.content_encoding) headers.set("content-encoding",desc.content_encoding);
  if(invalid) {
    headers.set("content-range","bytes */"+obj.size);headers.set("content-length","0");
    return new Response(null,{status:416,headers});
  }
  if(slice) {
    headers.set("content-range",`bytes ${slice.offset}-${slice.offset+slice.length-1}/${obj.size}`);
    headers.set("content-length",String(slice.length));
    return new Response(obj.body,{status:206,headers});
  }
  return new Response(head?null:obj.body,{status:200,headers});
}
const worker={
  async fetch(request,env) {
    const url=new URL(request.url);
    if(!env.SITE_HOST) return closed(404,"host");
    if(url.hostname!==env.SITE_HOST) {
      if(url.hostname==="www."+env.SITE_HOST && url.pathname.startsWith("/.well-known/edge-release/") &&
          ["GET","HEAD"].includes(request.method)) {
        const canonical=new URL("https://"+env.SITE_HOST);
        canonical.pathname=url.pathname;
        canonical.search=url.search;
        return new Response(null,{status:301,headers:{...restrictive,location:canonical.href}});
      }
      return closed(404,"host");
    }
    if(!env.ORIGIN?.fetch) return closed(503,"unavailable");
    if(/^\/api(?:\/|$)/.test(url.pathname)) return env.ORIGIN.fetch(request);
    if(!["GET","HEAD"].includes(request.method)) return env.ORIGIN.fetch(request);
    let key,pin;
    try {key=relative(decodeURIComponent(url.pathname));pin=RELEASE_PATH.exec("/"+key);if(pin)key=relative(pin[2]||"");} catch {return closed(400,"invalid");}
    const loc=local(key);
    if(institution(loc) || /^data\/i18n\/cache-v1\.json\.gz$/i.test(loc))return closed(410,"blocked");
    if (/^(?:api(?:\/|$)|assets\/|favicon[.]|\.well-known\/edge-state$)/i.test(key) || /^(?:report|account|login|member)(?:\.html)?$/i.test(loc)) return env.ORIGIN.fetch(request);
    try {
      const m=await load(env);
      if(isDirect(loc,m.ids) || variants(key).some(v=>m.blocked.has(v)) || variants(loc).some(v=>m.blocked.has(v))) return closed(410,"blocked");
      const shared=variants(key).find(v=>m.shared.has(v));
      if(shared===undefined) return env.ORIGIN.fetch(request);
      let release="";
      try {
        release=await liveRelease(env,url);
        if(pin && release && release!==pin[1]) return closed(404,"inactive");
        if(await cleanSuccessor(env,url,release,m)) {
          // The verified immutable release owns byte offsets for this representation.
          // Drop all caller validators and never forward credentials or arbitrary headers.
          const bounds=fixedByteRange(request,m.values.get(shared),shared);
          const headers=bounds && bounds.first<=bounds.last?{range:`bytes=${bounds.first}-${bounds.last}`,"accept-encoding":"identity"}:{};
          const exact=new Request(pinned(url,release,shared),{method:request.method,headers});
          const response=await env.ORIGIN.fetch(exact);
          if(response.ok || (headers.range && response.status===416)) return response;
          if(response.status===404) return closed(404,"absent");
        }
      } catch { /* Keep the existing sanitized object throughout an unverified transition. */ }
      return await replacement(request,env,m.values.get(shared),shared);
    } catch {return closed(503,"unavailable");}
  }
};
export default worker;
