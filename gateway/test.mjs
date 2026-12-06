// 驗證金鑰與轉送邏輯（不需 Cloudflare）：node test.mjs
import worker from "./src/index.js";

let fails = 0, n = 0;
const check = (ok, name) => { n++; if (!ok) { fails++; console.log("FAIL:", name); } };

let forwarded = null;
const env = {
  COUNTER_KEY: "correct-horse-battery-staple",
  VOICE: { fetch: async (req) => { forwarded = req; return new Response("proxied", { status: 200 }); } },
};
const req = (path, headers = {}) => new Request("https://x.workers.dev" + path, { headers });
const ws = { upgrade: "websocket" };

let r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": env.COUNTER_KEY }), env);
check(r.status === 200 && (await r.text()) === "proxied", "正確金鑰會轉送");
check(forwarded && new URL(forwarded.url).host === "host.vpc" && new URL(forwarded.url).pathname === "/ws", "轉送到 VPC 的 /ws");
check(forwarded.headers.get("upgrade") === "websocket", "Upgrade 標頭原樣保留");
check(new URL(forwarded.url).search === "", "沒帶 pipeline 就不帶查詢字串");
await worker.fetch(req("/ws?pipeline=text&resume=1&x=1", { ...ws, "x-counter-key": env.COUNTER_KEY }), env);
check(new URL(forwarded.url).search === "?pipeline=text", "只轉送 pipeline=text");
await worker.fetch(req("/ws?pipeline=evil", { ...ws, "x-counter-key": env.COUNTER_KEY }), env);
check(new URL(forwarded.url).search === "", "pipeline 只收 text、live");

forwarded = null;
r = await worker.fetch(req("/ws", ws), env);
check(r.status === 401 && !forwarded, "沒帶金鑰 → 401 且不轉送");
r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": "wrong" }), env);
check(r.status === 401 && !forwarded, "錯的金鑰 → 401 且不轉送");
r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": env.COUNTER_KEY.slice(0, -1) }), env);
check(r.status === 401, "金鑰少一個字 → 401");
r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": env.COUNTER_KEY + "x" }), env);
check(r.status === 401, "金鑰多一個字 → 401");

r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": "" }), { ...env, COUNTER_KEY: "" });
check(r.status === 401, "Worker 沒設密鑰時，空金鑰也不能通過");
r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": "k" }), { VOICE: env.VOICE });
check(r.status === 401, "Worker 沒設密鑰（undefined）→ 401");

r = await worker.fetch(req("/other", { ...ws, "x-counter-key": env.COUNTER_KEY }), env);
check(r.status === 404, "其他路徑 → 404");
r = await worker.fetch(req("/ws", { "x-counter-key": env.COUNTER_KEY }), env);
check(r.status === 426, "不是 WebSocket 請求 → 426");

const down = { ...env, VOICE: { fetch: async () => { throw new Error("tunnel down"); } } };
r = await worker.fetch(req("/ws", { ...ws, "x-counter-key": env.COUNTER_KEY }), down);
check(r.status === 502, "主機 連不到 → 502");

// 紀錄：同一把金鑰、只開 GET /history 與 POST /history/clear，不快取、不轉送金鑰
const hreq = (path, method = "GET", headers = {}) => new Request("https://x.workers.dev" + path, { method, headers });
const K = { "x-counter-key": env.COUNTER_KEY };
const histEnv = { ...env, VOICE: { fetch: async (rq) => { forwarded = rq; return new Response('{"entries":[],"more":false}', { status: 200, headers: { "content-type": "application/json" } }); } } };
forwarded = null;
r = await worker.fetch(hreq("/history?limit=50&before=7", "GET", K), histEnv);
check(r.status === 200 && (await r.text()).includes("entries"), "有金鑰 → 取得紀錄");
check(forwarded && new URL(forwarded.url).host === "host.vpc" && new URL(forwarded.url).pathname === "/history"
      && new URL(forwarded.url).search === "?limit=50&before=7", "轉送到 VPC 的 /history，查詢字串原樣");
check(forwarded.headers.get("x-counter-key") === env.COUNTER_KEY && !forwarded.headers.get("x-counter-clear"),
      "轉送時由 Worker 帶自己的金鑰；讀取不帶清除標頭");
check(r.headers.get("cache-control") === "no-store", "紀錄回應不快取");
check(r.headers.get("content-type") === "application/json", "保留 content-type");
forwarded = null;
r = await worker.fetch(hreq("/history"), histEnv);
check(r.status === 401 && !forwarded, "紀錄沒帶金鑰 → 401 且不轉送");
r = await worker.fetch(hreq("/history", "GET", { "x-counter-key": "wrong" }), histEnv);
check(r.status === 401 && !forwarded, "紀錄錯的金鑰 → 401 且不轉送");
r = await worker.fetch(hreq("/history", "POST", K), histEnv);
check(r.status === 405 && !forwarded, "POST /history → 405（只能讀）");
r = await worker.fetch(hreq("/history/clear", "GET", K), histEnv);
check(r.status === 405 && !forwarded, "GET /history/clear → 405（清除只能 POST）");
r = await worker.fetch(hreq("/history/clear", "POST"), histEnv);
check(r.status === 401 && !forwarded, "清除沒帶金鑰 → 401");
r = await worker.fetch(hreq("/history/clear", "POST", K), histEnv);
check(r.status === 200 && forwarded && forwarded.method === "POST" && new URL(forwarded.url).pathname === "/history/clear"
      && new URL(forwarded.url).search === "", "有金鑰的清除 → 轉送 POST /history/clear（不帶查詢字串）");
check(forwarded.headers.get("x-counter-clear") === "1", "清除時 Worker 自己加 X-Counter-Clear: 1");
forwarded = null;
r = await worker.fetch(hreq("/history?limit=1", "GET", { ...K, "x-counter-clear": "1", "x-evil": "1", cookie: "a=b" }), histEnv);
check(forwarded && !forwarded.headers.get("x-counter-clear") && !forwarded.headers.get("x-evil") && !forwarded.headers.get("cookie"),
      "客戶端送的其他標頭（含 X-Counter-Clear）一律不轉送");
// 工作欄：GET /work 同一把金鑰、唯讀、不帶查詢字串、不快取
forwarded = null;
r = await worker.fetch(hreq("/work?x=1", "GET", { ...K, cookie: "a=b" }), histEnv);
check(r.status === 200 && forwarded && new URL(forwarded.url).pathname === "/work" && new URL(forwarded.url).search === ""
      && forwarded.headers.get("x-counter-key") === env.COUNTER_KEY && !forwarded.headers.get("cookie")
      && r.headers.get("cache-control") === "no-store", "有金鑰 GET /work → 轉送（不帶查詢字串與客戶端標頭）、不快取");
forwarded = null;
r = await worker.fetch(hreq("/work"), histEnv);
check(r.status === 401 && !forwarded, "工作欄沒帶金鑰 → 401 且不轉送");
r = await worker.fetch(hreq("/work", "POST", K), histEnv);
check(r.status === 405 && !forwarded, "POST /work → 405");
// 關掉對話、照建議回覆已刪：舊網址一律 404、不轉送
for (const p of ["/work/close?id=aaaaaaaa", "/work/reply?id=aaaaaaaa&text=x"]) {
  forwarded = null;
  r = await worker.fetch(hreq(p, "POST", K), histEnv);
  check(r.status === 404 && !forwarded, `POST ${p.split("?")[0]} → 404 且不轉送`);
}
// 聲音清單：遠端機 經 Cloudflare 也要讀到 主機 現在的聲音（沒這條路時 App 退回內建的舊清單）
forwarded = null;
r = await worker.fetch(hreq("/voices?x=1", "GET", { ...K, cookie: "a=b" }), histEnv);
check(r.status === 200 && forwarded && new URL(forwarded.url).pathname === "/voices" && new URL(forwarded.url).search === ""
      && !forwarded.headers.get("cookie") && r.headers.get("cache-control") === "no-store",
      "有金鑰 GET /voices → 轉送（不帶查詢字串與客戶端標頭）、不快取");
forwarded = null;
r = await worker.fetch(hreq("/voices"), histEnv);
check(r.status === 401 && !forwarded, "聲音清單沒帶金鑰 → 401 且不轉送");
r = await worker.fetch(hreq("/voices", "POST", K), histEnv);
check(r.status === 405 && !forwarded, "POST /voices → 405");
for (const p of ["/", "/voicesx", "/voices/x", "/history/x", "/historyx", "/ws/x", "/work/x", "/workx", "/work/closex", "/work/replyx"]) {
  forwarded = null;
  r = await worker.fetch(hreq(p, "GET", K), histEnv);
  check(r.status === 404 && !forwarded, `其他路徑 ${p} → 404 且不轉送`);
}
r = await worker.fetch(hreq("/history", "GET", K), down);
check(r.status === 502, "紀錄：主機 連不到 → 502");

console.log(fails === 0 ? `OK：${n} 項檢查全過` : `${fails}/${n} 項失敗`);
process.exit(fails === 0 ? 0 : 1);
