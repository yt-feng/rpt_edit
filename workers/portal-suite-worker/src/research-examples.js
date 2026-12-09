import { knownRetiredReport } from "./publisher-retirement.js";

const OBJECT = "_analytics/keyword-opportunities/latest.json";
const DAY = 86_400_000;
const CACHE_MS = 300_000;
const cache = new WeakMap();

// Public copy is reviewed here. The aggregate selects a key and a published
// page; no query, generated label, traffic count or account field is rendered.
const EXAMPLES = new Map([
  ["company:yutong-bus", ["宇通客车的海外业务", "宇通客车的海外订单和国内需求有什么差异？结合公开报告比较销量、产品结构和利润率。"]],
  ["company:songcheng-performance", ["宋城演艺的客流", "宋城演艺的客流、票价和演出场次如何影响收入？比较不同景区的表现，并注明数据出处。"]],
  ["company:nvidia", ["英伟达的数据中心收入", "英伟达的数据中心收入由哪些产品和客户需求驱动？比较近期公开报告中的证据和分歧。"]],
  ["company:tsmc", ["台积电的先进制程", "先进制程利用率和先进封装需求如何影响台积电的资本开支？列出公开报告中的判断依据。"]],
  ["company:micron", ["美光的毛利率", "美光的毛利率如何受内存价格、销量和产品结构影响？比较公开资料中的数据。"]],
  ["subject:hbm", ["HBM 供需", "高带宽存储器的产能、良率和客户验证分别怎样影响供给？比较公开报告对这些环节的判断。"]],
  ["subject:memory", ["存储芯片周期", "存储芯片价格与库存最近如何变化？比较服务器、手机和个人电脑需求对这一轮周期的影响。"]],
  ["subject:dram", ["DRAM 价格", "服务器和消费电子的需求变化如何影响 DRAM 价格？列出支持不同判断的公开数据。"]],
  ["subject:nand", ["NAND 闪存需求", "企业级固态硬盘与消费设备对 NAND 闪存的需求有何差异？比较出货、库存和价格变化。"]],
  ["subject:gpu", ["GPU 与算力需求", "训练和推理对 GPU 的需求有何不同？结合公开报告比较芯片出货、系统成本和供给约束。"]],
  ["subject:gold", ["黄金需求与利率", "实际利率、央行购金和资金流入如何影响黄金价格？比较公开报告中的证据和分歧。"]],
  ["subject:data-center", ["数据中心的电力需求", "数据中心扩建如何影响电力需求？比较机架密度、区域电网容量和投产时间。"]],
  ["subject:foundry", ["晶圆代工产能", "晶圆代工的先进制程与成熟制程利用率有何差异？比较订单、产能和定价的公开数据。"]],
  ["subject:inflation", ["通胀的主要来源", "商品、住房和服务价格各自如何影响最新通胀判断？比较公开报告使用的指标和时间范围。"]],
  ["topic:macro-fx-rates", ["利率和汇率", "比较近期宏观报告对利率与汇率的判断，哪些差异来自经济增长和通胀假设？"]],
  ["topic:autos-ev-batteries", ["汽车价格与电池成本", "电池成本下降怎样传导到汽车售价和车企毛利率？按不同市场比较公开研究的判断。"]],
  ["topic:tech-ai-semis", ["AI 芯片供应链", "AI 芯片从设计、制造到先进封装，哪些环节限制出货？比较各环节的公开证据。"]],
  ["institution:morgan-stanley", ["摩根士丹利的行业判断", "整理摩根士丹利近期公开研究对同一行业的判断，比较需求、盈利假设及对应资料日期。"]],
  ["institution:bernstein", ["伯恩斯坦的行业研究", "结合伯恩斯坦的公开行业研究，梳理供需、定价与资本开支假设，并注明资料来源。"]],
  ["institution:goldman-sachs", ["读高盛的研究假设", "从高盛的公开研究中选一个近期主题，梳理其核心判断、关键假设和支持数据。"]],
]);

function dayNumber(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/u.test(value)) return NaN;
  const time = Date.parse(value + "T00:00:00Z");
  return Number.isFinite(time) && new Date(time).toISOString().startsWith(value) ? time / DAY : NaN;
}

function publicPath(key, path) {
  if (typeof path !== "string" || /\s/u.test(path)) return false;
  const report = /^\/reports\/([a-f0-9]{24})\.html$/u.exec(path);
  if (report) return !knownRetiredReport(report[1]);
  const [type, slug] = key.split(":");
  return (type === "topic" && path === `/reports/topics/${slug}/`)
    || (type === "institution" && path === `/reports/institutions/${slug}/`);
}

function examplesFrom(snapshot, now) {
  const start = dayNumber(snapshot?.start_date), end = dayNumber(snapshot?.end_date);
  const age = Math.floor((now + 8 * 3600_000) / DAY) - end;
  if (snapshot?.schema !== "portal-keyword-opportunities-v1" || snapshot.complete !== true
    || !Number.isFinite(start) || !Number.isFinite(end) || end < start || age < 0 || age > 28
    || snapshot.days_with_events !== end - start + 1 || !Array.isArray(snapshot.opportunities)) return [];
  const examples = [], keys = new Set(), paths = new Set();
  for (const row of snapshot.opportunities) {
    const copy = EXAMPLES.get(row?.key);
    if (!copy || !Number.isSafeInteger(row.signal_sessions) || row.signal_sessions < 3
      || !Number.isSafeInteger(row.public_reports) || row.public_reports < 1
      || keys.has(row.key) || paths.has(row.landing_path) || !publicPath(row.key, row.landing_path)) continue;
    keys.add(row.key); paths.add(row.landing_path);
    examples.push({ label: copy[0], question: copy[1], path: row.landing_path });
    if (examples.length === 2) break;
  }
  return examples;
}

async function readExamples(bucket, now) {
  try {
    const object = await bucket.get(OBJECT);
    if (!object || object.size > 2 * 1024 * 1024) return [];
    return examplesFrom(JSON.parse(await object.text()), now);
  } catch { return []; }
}

export async function researchExamplesResponse(request, bucket, cors) {
  if (request.method !== "GET") return new Response(null, { status: 405, headers: { ...cors, Allow: "GET", "Cache-Control": "no-store" } });
  let examples = [];
  if (bucket) {
    const now = Date.now();
    let cached = cache.get(bucket);
    if (!cached || now >= cached.expires) {
      // Coalesce simultaneous reads, independent of visitor and query string.
      cached = { expires: now + CACHE_MS, result: readExamples(bucket, now) };
      cache.set(bucket, cached);
    }
    examples = await cached.result;
  }
  return Response.json({ examples }, { headers: { ...cors, "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff" } });
}
