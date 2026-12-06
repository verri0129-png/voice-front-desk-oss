// 櫃檯小妹語音入口：遠端機 的 App 經這支 Worker → Workers VPC → Cloudflare Tunnel → 主機 的語音服務（127.0.0.1:7870）。
// 驗證：請求要帶 X-Counter-Key，與 Worker 密鑰 COUNTER_KEY 相同才轉送；其他一律拒絕。
// 只開五條路：/ws（WebSocket）、GET /history（唯讀紀錄）、POST /history/clear（清除紀錄）、GET /work（工作欄，唯讀）、
// GET /voices（聲音清單，唯讀）。

async function sameKey(a, b) {
  // 先各自做 SHA-256 再比，長度固定、逐位元比到底，不洩漏金鑰長度或前綴。
  const enc = new TextEncoder();
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const x = new Uint8Array(da), y = new Uint8Array(db);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];  // 不提前結束
  return diff === 0;
}

// 路徑 → 允許的方法。沒列的路徑一律 404。
const ROUTES = { "/ws": "GET", "/history": "GET", "/history/clear": "POST", "/work": "GET", "/voices": "GET" };

// 對話內容不能被任何中間層快取。
const NO_STORE = { "cache-control": "no-store" };

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const method = ROUTES[url.pathname];
    if (!method) return new Response("not found", { status: 404 });
    const key = request.headers.get("x-counter-key") || "";
    if (!env.COUNTER_KEY || !(await sameKey(key, env.COUNTER_KEY))) {
      return new Response("unauthorized", { status: 401 });
    }
    if (request.method !== method) return new Response("method not allowed", { status: 405, headers: { allow: method } });
    try {
      if (url.pathname === "/ws") {
        if ((request.headers.get("upgrade") || "").toLowerCase() !== "websocket") {
          return new Response("websocket only", { status: 426 });
        }
        // request 原樣轉送（含 Upgrade／Sec-WebSocket-* 標頭），只換成 VPC 內部主機名。查詢字串只帶 pipeline=text|live
        // （遠端機 試文字管線用，），其他一律丟掉。
        const pipeline = url.searchParams.get("pipeline");
        const q = ["text", "live"].includes(pipeline) ? "?pipeline=" + pipeline : "";
        return await env.VOICE.fetch(new Request("http://host.vpc/ws" + q, request));
      }
      // 紀錄、工作欄、聲音清單：只帶路徑與查詢字串過去，不轉送客戶端的任何標頭或本文。由 Worker 自己帶上金鑰（主機 的服務用它認出
      // 這是經過驗證的入口，不必管通道送來的 Host）；清除另外帶 X-Counter-Clear（主機 擋掉沒有
      // 這個標頭的請求）。
      const withQuery = url.pathname === "/history";
      const target = "http://host.vpc" + url.pathname + (withQuery ? url.search : "");
      const headers = { "x-counter-key": env.COUNTER_KEY };
      if (url.pathname === "/history/clear") headers["x-counter-clear"] = "1";
      const r = await env.VOICE.fetch(new Request(target, { method, headers }));
      const h = new Headers(NO_STORE);
      const ct = r.headers.get("content-type");
      if (ct) h.set("content-type", ct);
      return new Response(r.body, { status: r.status, headers: h });
    } catch (e) {
      return new Response("主機 unreachable", { status: 502 });
    }
  },
};
