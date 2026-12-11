// The dashboard in a real browser: headless Chrome driven over the DevTools
// protocol, against the AlertView that run.sh started. Node 22, no npm install.
//
// Usage: node ui.mjs CHROME BASE_PORT [SCREENSHOT_DIR]
//
// It runs before scenario.py, while the fakes serve their initial alerts.
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";

const [chromePath, basePort, shots] = process.argv.slice(2);
const url = `http://127.0.0.1:${Number(basePort) + 10}/`;
const cdpPort = Number(basePort) + 20;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
const check = (name, ok, detail = "") => {
  results.push(ok);
  console.log(`${ok ? "PASS" : "FAIL"} ${name}${ok ? "" : `  -> ${JSON.stringify(detail)}`}`);
};

const chrome = spawn(chromePath, ["--headless=new", "--no-sandbox", "--disable-gpu",
  `--remote-debugging-port=${cdpPort}`, "--window-size=1400,900", "about:blank"], { stdio: "ignore" });
let ws;
try {
  let target;
  for (let i = 0; i < 75 && !target; i++) {
    await sleep(200);
    try {
      const list = await (await fetch(`http://127.0.0.1:${cdpPort}/json`)).json();
      target = list.find((t) => t.type === "page");
    } catch {}
  }
  if (!target) throw new Error("Chrome did not open its DevTools port");
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((r) => ws.addEventListener("open", r));

  let id = 0;
  const pending = new Map();
  const errors = [];
  ws.addEventListener("message", (m) => {
    const msg = JSON.parse(m.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
    if (msg.method === "Runtime.exceptionThrown") errors.push(msg.params.exceptionDetails.text);
    if (msg.method === "Runtime.consoleAPICalled" && msg.params.type === "error")
      errors.push(msg.params.args.map((a) => a.value ?? a.description).join(" "));
  });
  const send = (method, params = {}) => new Promise((r) => {
    const i = ++id; pending.set(i, r); ws.send(JSON.stringify({ id: i, method, params }));
  });
  const evaluate = async (expr) =>
    (await send("Runtime.evaluate", { expression: expr, returnByValue: true })).result.result.value;
  const waitFor = async (expr, ms = 10000) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(250)) {
      if (await evaluate(expr)) return true;
    }
    return false;
  };
  const shot = async (name) => {
    if (!shots) return;
    const r = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(`${shots}/${name}.png`, Buffer.from(r.result.data, "base64"));
  };
  const text = () => evaluate("document.body.innerText");

  await send("Runtime.enable");
  await send("Page.enable");
  await send("Page.navigate", { url });

  // Default view: firing alerts only.
  const firing = ["DiskFull", "LatencyHigh", "Zabbix agent unreachable"];
  const loaded = await waitFor(`${JSON.stringify(firing)}.every(t => document.body.innerText.includes(t))`);
  check("the firing view shows the 3 firing alerts", loaded, await text());
  check("silenced alerts are not in the firing view",
    !(await evaluate(`["HighCPU", "Disk I/O slow"].some(t => document.body.innerText.includes(t))`)));
  await shot("firing");

  // "All": silenced ones too, and never the problem of a disabled trigger.
  const clicked = await evaluate(`(() => { const b = document.querySelector('[data-status=all]'); b?.click(); return !!b; })()`);
  check("the All filter exists", clicked);
  const all = await waitFor(`["HighCPU", "Disk I/O slow"].every(t => document.body.innerText.includes(t))`);
  check("the All view adds the 2 silenced alerts", all, await text());
  check("the disabled Zabbix trigger is not shown", !(await text()).includes("Orphaned trigger"));
  await shot("all");

  // The silence and acknowledgement comments, behind their 💬 buttons.
  const toggles = await evaluate(`(() => { const t = [...document.querySelectorAll('[data-comment-toggle]')]; t.forEach(b => b.click()); return t.length; })()`);
  check("one comment button per silenced alert", toggles === 2, toggles);
  await sleep(500);
  const comments = await evaluate(`[...document.querySelectorAll('.row-comment')].filter(e => e.offsetParent).map(e => e.innerText).sort()`);
  check("comments show author and text",
    JSON.stringify(comments) === JSON.stringify(["Alice Martin on it", "bob planned maintenance"]), comments);
  await shot("comments");

  check("no JavaScript error in the page", errors.length === 0, errors);
} catch (e) {
  check("browser run", false, String(e));
} finally {
  try { ws?.close(); } catch {}
  chrome.kill("SIGKILL");
}

const failed = results.filter((ok) => !ok).length;
console.log(`\nui: ${results.length - failed}/${results.length} checks passed`);
process.exit(failed ? 1 : 0);
