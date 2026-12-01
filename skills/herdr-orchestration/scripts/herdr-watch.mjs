#!/usr/bin/env node
// Wake the orchestrator when one of ITS children settles — over Herdr's own
// socket event stream (events.subscribe), not by polling.
//
// Herdr emits `pane.agent_status_changed`; this keeps one subscription open,
// maps pane_id -> agent name from an authoritative snapshot, and prompts the
// orchestrator's own pane when a child it owns goes working -> idle/done/blocked
// (or blocks at all).
//
// Ownership is the workspace: Herdr exports HERDR_WORKSPACE_ID into the
// orchestrator's shell and `spawn.sh` always creates children in that same
// workspace. One orchestrator session therefore has exactly one watcher, and it
// hears only its own family — not the sibling session's children.
//
// Settles are coalesced: when another child is still working, a settle is held
// for COALESCE_MS and shipped together with whatever lands behind it, so N
// children settling at once cost one orchestrator turn instead of N.
//
// Run detached from the orchestrator's shell:
//   setsid nohup node herdr-watch.mjs --pane "$HERDR_PANE_ID" \
//     --workspace "$HERDR_WORKSPACE_ID" >>/tmp/opencode/herdr-watch.log 2>&1 &
import { execFile } from "node:child_process";
import { connect } from "node:net";
import { homedir } from "node:os";
import { promisify } from "node:util";
import { appendFileSync, existsSync, readFileSync } from "node:fs";

const run = promisify(execFile);
const LOG = "/tmp/opencode/herdr-watch.log";
const REPORT_DIR = "/tmp/opencode/out";
const SOCKET =
  process.env.HERDR_SOCKET_PATH ?? `${homedir()}/.config/herdr/herdr.sock`;
const COALESCE_MS = Number(process.env.HERDR_WATCH_COALESCE_MS ?? 3000);
const BATCH_CAP = 1800;
const MAX_PENDING = 6;

function arg(flag) {
  const index = process.argv.indexOf(flag);
  return index > -1 ? (process.argv[index + 1] ?? null) : null;
}

/** Our own pane, and the workspace whose children we own. */
let selfPane = arg("--pane") ?? process.env.HERDR_PANE_ID ?? null;
const myWorkspace = arg("--workspace") ?? process.env.HERDR_WORKSPACE_ID ?? null;
const SELFTEST = process.argv.includes("--selftest");
const PRINT_WAKE = process.argv.includes("--print-wake");

/** Optional allowlist: only these panes belong to this orchestrator. */
const onlyPanes = (arg("--panes") ?? "")
  .split(",")
  .map((pane) => pane.trim())
  .filter(Boolean);

const log = (line) =>
  appendFileSync(LOG, `${new Date().toISOString()} [${selfPane ?? "-"}] ${line}\n`);

/** pane_id -> { name, status, named }, owned panes only. */
const panes = new Map();

async function refreshMap() {
  const { stdout } = await run("herdr", ["api", "snapshot"], { maxBuffer: 1 << 24 });
  const agents = JSON.parse(stdout)?.result?.snapshot?.agents ?? [];
  panes.clear();
  for (const agent of agents) {
    if (myWorkspace && agent.workspace_id !== myWorkspace) continue;
    if (onlyPanes.length > 0 && !onlyPanes.includes(agent.pane_id)) continue;
    const named = typeof agent.name === "string" && agent.name.length > 0;
    panes.set(agent.pane_id, {
      name: named ? agent.name : (agent.terminal_title?.split("|").pop()?.trim() ?? ""),
      status: agent.agent_status,
      named,
    });
  }
}

function chromeFree(text) {
  return text
    .replace(/\x1b\[[0-9;]*m/g, "")
    .split("\n")
    .filter((line) => !/[▀▄█▙▟╹┃╻╽│└┌┐┘]/.test(line))
    .filter((line) => !/^\s*~:/.test(line))
    .filter((line) => line.trim().length > 0)
    .slice(-12)
    .join("\n");
}

/**
 * The child's report file, if it wrote one: first 20 lines only. The file is
 * the deliverable (see scripts/brief.sh), so a wake can usually act without a
 * follow-up read and the orchestrator's transcript never carries the body.
 */
function reportHead(name) {
  const path = `${REPORT_DIR}/${name}.md`;
  if (!existsSync(path)) return null;
  try {
    const text = readFileSync(path, "utf8");
    return {
      path,
      bytes: text.length,
      head: text.split("\n").slice(0, 20).join("\n").slice(0, 1600),
    };
  } catch (error) {
    return { path, bytes: 0, head: "", error: error.message };
  }
}

function firstLine(head) {
  return head.split("\n").map((line) => line.trim()).find((line) => line.length > 0) ?? "";
}

async function composeWake(name, status) {
  let body = "";
  let note = "";
  const report = reportHead(name);
  if (report) {
    body = report.head;
    note = `report ${report.path} (${Math.max(1, Math.round(report.bytes / 1024))} KiB), first 20 lines below`;
  } else {
    try {
      const { stdout } = await run(
        "herdr",
        ["agent", "read", name, "--source", "recent-unwrapped", "--lines", "30"],
        { maxBuffer: 1 << 24 },
      );
      body = chromeFree(stdout);
    } catch (error) {
      body = `(read failed: ${error.message})`;
    }
    note = `no report file at ${REPORT_DIR}/${name}.md; pane tail only. More: herdr agent read ${name} --lines 40`;
  }
  const ask =
    status === "blocked"
      ? "A block is a user decision: inspect and ask, never guess an approval."
      : "Act on this; open the full report only if the summary is not enough.";
  return `[herdr event] ${name} is ${status} - ${note}\n\n=== ${name}\n${body}\n\n${ask}`;
}

/** One message, one line per child: blocked first, then done, then idle. */
function composeBatch(items) {
  const order = { blocked: 0, done: 1, idle: 2 };
  const sorted = [...items].sort(
    (a, b) => (order[a.status] ?? 3) - (order[b.status] ?? 3),
  );
  const header = `[herdr event] ${sorted.length} settled: ${sorted
    .map((item) => `${item.name} ${item.status}`)
    .join(", ")}`;
  const lines = [header, ""];
  let used = header.length;
  let dropped = 0;
  for (const item of sorted) {
    const report = reportHead(item.name);
    const line = report
      ? `- ${item.name} ${item.status} — ${report.path} (${Math.max(1, Math.round(report.bytes / 1024))} KiB): "${firstLine(report.head).slice(0, 160)}"`
      : `- ${item.name} ${item.status} — no report file; herdr agent read ${item.name} --lines 40`;
    if (used + line.length > BATCH_CAP) {
      dropped += 1;
      continue;
    }
    used += line.length + 1;
    lines.push(line);
  }
  if (dropped > 0) lines.push(`- (+${dropped} more; herdr agent list)`);
  lines.push("", "Act on each; open a report only where the line is not enough.");
  return lines.join("\n");
}

let deliver = async (msg) => {
  try {
    await run("herdr", ["agent", "prompt", selfPane ?? "", msg], { maxBuffer: 1 << 22 });
    log(`prompted ${selfPane} (${msg.length}B)`);
  } catch (error) {
    log(`prompt failed: ${error.message}`);
  }
};

// --- settle queue -----------------------------------------------------------

let pending = new Map(); // agent name -> status; the latest claim about it
let flushTimer = null;

const cancelTimer = () => {
  if (flushTimer) {
    clearTimeout(flushTimer);
    flushTimer = null;
  }
};

function othersWorking() {
  return [...panes.values()].some((pane) => pane.named && pane.status === "working");
}

async function flush() {
  cancelTimer();
  if (pending.size === 0) return;
  const items = [...pending.entries()].map(([name, status]) => ({ name, status }));
  pending = new Map();
  const msg = items.length === 1 ? await composeWake(items[0].name, items[0].status) : composeBatch(items);
  log(`flush ${items.map((i) => `${i.name}:${i.status}`).join(",")} (${msg.length}B)`);
  await deliver(msg);
}

/**
 * A settle is news, but not always news now:
 * - a block is a user decision and never waits;
 * - with nobody else working there is nothing to batch, so send it;
 * - with another child still working, hold it briefly and ship the group.
 */
function enqueue(name, status) {
  pending.set(name, status);
  if (status === "blocked" || !othersWorking() || pending.size > MAX_PENDING) {
    return flush();
  }
  if (!flushTimer) flushTimer = setTimeout(() => flush().catch((e) => log(`flush error: ${e.message}`)), COALESCE_MS);
  log(`buffered ${name}:${status} (${pending.size} pending)`);
}

function shouldSpeak(prev, next) {
  if (prev === next) return false;
  if (next === "blocked") return true; // a block is always news
  return ["idle", "done"].includes(next) && prev === "working";
}

async function ingest(paneId, status) {
  if (!paneId || !status) return;
  if (paneId === selfPane) return;
  let known = panes.get(paneId);
  if (!known) {
    await refreshMap().catch(() => {});
    known = panes.get(paneId);
  }
  // Only a pane Herdr knows by agent name, in our own workspace, is our child.
  if (!known?.named) {
    log(`${paneId}: ${status} outside this session's family (quiet)`);
    return;
  }
  const previous = known.status ?? "unknown";
  panes.set(paneId, { ...known, status });

  if (status === "working") {
    // A child that started again invalidates any settle we were holding.
    if (pending.delete(known.name)) log(`${known.name}: working again, dropped from the batch`);
    if (pending.size === 0) cancelTimer();
    return;
  }
  if (shouldSpeak(previous, status)) await enqueue(known.name, status);
  else log(`${known.name}: ${previous} -> ${status} (quiet)`);
}

/** Panes worth listening to: named children of this workspace, never ourselves. */
function watchedIds() {
  return [...panes.entries()]
    .filter(([id, pane]) => id !== selfPane && pane.named)
    .map(([id]) => id)
    .sort();
}

// --- socket -----------------------------------------------------------------

let socket = null;
let subscribedIds = [];
let attempt = 0;
let chain = Promise.resolve(); // one event at a time: order decides the batch

function subscribe() {
  if (socket) {
    socket.removeAllListeners();
    socket.destroy();
  }
  const ids = watchedIds();
  subscribedIds = ids;
  socket = connect(SOCKET);
  let buffer = "";

  socket.setEncoding("utf8");
  socket.on("connect", () => {
    attempt = 0;
    socket.write(
      `${JSON.stringify({
        id: `orchestrator-watch-${selfPane ?? "anon"}`,
        method: "events.subscribe",
        params: { subscriptions: ids.map((pane_id) => ({ type: "pane.agent_status_changed", pane_id })) },
      })}\n`,
    );
    log(`subscribed to ${ids.join(",") || "(no panes)"} ws=${myWorkspace ?? "any"} (self ${selfPane})`);
  });

  socket.on("data", (chunk) => {
    buffer += chunk;
    let index;
    while ((index = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, index).trim();
      buffer = buffer.slice(index + 1);
      if (!line) continue;
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        continue;
      }
      if (message.error?.code === "events_lost") {
        log("events_lost: reopening subscription");
        socket.destroy();
        return;
      }
      if (message.result?.type === "subscription_started") {
        log("subscription_started");
        continue;
      }
      const event = message.event ?? message.data?.event;
      if (event !== "pane.agent_status_changed") continue;
      const data = message.data ?? message;
      chain = chain
        .then(() => ingest(data.pane_id, data.agent_status))
        .catch((error) => log(`event error: ${error.message}`));
    }
  });

  const retry = (why) => {
    attempt += 1;
    const wait = Math.min(30_000, 500 * 2 ** attempt);
    log(`connection closed (${why}); retry in ${wait}ms`);
    setTimeout(subscribe, wait);
  };
  socket.on("error", (error) => retry(error.message));
  socket.on("close", () => retry("close"));
}

/** Re-open the subscription when the pane set changes, and only then. */
async function rewatch() {
  const before = subscribedIds.join(",");
  await refreshMap();
  if (watchedIds().join(",") !== before) subscribe();
}

// --- entry points -----------------------------------------------------------

if (SELFTEST) {
  // Drives the real queue with fake panes and a recording delivery, so the
  // coalescing rules are checked without a socket or a model turn.
  selfPane = selfPane ?? "w9:p1";
  panes.clear();
  const seed = (id, name, status) => panes.set(id, { name, status, named: true });
  const sent = [];
  deliver = async (msg) => sent.push(msg);
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  let failures = 0;
  const check = (label, ok, detail) => {
    console.log(`${ok ? "PASS" : "FAIL"} ${label}${detail ? ` — ${detail}` : ""}`);
    if (!ok) failures += 1;
  };

  // 1. single chain: nobody else working -> one prompt, immediately.
  seed("w9:p2", "worker-solo", "working");
  await ingest("w9:p2", "idle");
  check("single settle sends at once", sent.length === 1, `${sent.length} prompt(s)`);

  // 2. two children: the first settle is held, both ship as one message.
  seed("w9:p3", "worker-a", "working");
  seed("w9:p4", "worker-b", "working");
  await ingest("w9:p3", "done");
  check("busy sibling buffers instead of sending", sent.length === 1, `${sent.length} prompt(s) so far`);
  await ingest("w9:p4", "idle");
  await wait(COALESCE_MS + 400);
  check("both settles ship as one", sent.length === 2, `${sent.length} prompt(s) total`);
  check(
    "batch names both children",
    (sent[1] ?? "").includes("worker-a") && (sent[1] ?? "").includes("worker-b"),
    (sent[1] ?? "").split("\n")[0],
  );

  // 3. a child that starts again drops its held settle.
  seed("w9:p5", "worker-c", "working");
  seed("w9:p6", "worker-d", "working");
  await ingest("w9:p5", "done");
  await ingest("w9:p5", "working");
  await wait(COALESCE_MS + 400);
  check("re-entry cancels the stale settle", sent.length === 2, `${sent.length} prompt(s) total`);

  // 4. a block never waits behind the window.
  const before = sent.length;
  const started = Date.now();
  await ingest("w9:p6", "blocked");
  check("block flushes immediately", sent.length === before + 1 && Date.now() - started < 500, `${Date.now() - started}ms, ${sent.length - before} prompt(s)`);

  // 5. an event for a pane outside the family (unknown/unnamed) is not a wake.
  const quiet = sent.length;
  await ingest("w9:p99", "done");
  check("outside-family pane stays quiet", sent.length === quiet, `${sent.length - quiet} prompt(s)`);

  console.log(failures === 0 ? "all checks passed" : `${failures} check(s) failed`);
  process.exit(failures === 0 ? 0 : 1);
}

if (PRINT_WAKE) {
  const [name, status = "idle"] = process.argv.slice(3);
  if (!name) {
    console.error("usage: herdr-watch.mjs --print-wake <agent> [status]");
    process.exit(2);
  }
  await refreshMap().catch(() => {});
  const msg = await composeWake(name, status);
  console.log(`${msg.length}B\n---\n${msg}`);
  process.exit(0);
}

if (!selfPane) {
  console.error(
    "no pane to wake: run from the orchestrator's shell (HERDR_PANE_ID unset), or pass --pane <pane_id>",
  );
  process.exit(1);
}

setInterval(() => rewatch().catch(() => {}), 10_000);

refreshMap()
  .catch((error) => log(`snapshot failed: ${error.message}`))
  .finally(subscribe);
