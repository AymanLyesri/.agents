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
import { appendFileSync, existsSync, readFileSync, statSync, unlinkSync, utimesSync, writeFileSync } from "node:fs";

const run = promisify(execFile);
const LOG = "/tmp/opencode/herdr-watch.log";
const REPORT_DIR = "/tmp/opencode/out";
const SOCKET =
  process.env.HERDR_SOCKET_PATH ?? `${homedir()}/.config/herdr/herdr.sock`;
const COALESCE_MS = Number(process.env.HERDR_WATCH_COALESCE_MS ?? 3000);
const BATCH_CAP = 1800;
const MAX_PENDING = 6;
// A foreman ends his turn to let his own children run, so his `idle` is usually a
// turn boundary, not a result: the deliverable is his report file. Hold those
// settles and wake once if he sits idle without a report for this long.
let stallMs = Number(process.env.HERDR_WATCH_STALL_MS ?? 1_800_000);
// A foreman is silent while a child works, and a child can be silent while a long
// command runs, so pane status is a weak proxy for progress. One window, proven
// quiet: nothing of his working, no counter moving, no report. Only then a nudge.
let quietMs = Number(process.env.HERDR_WATCH_QUIET_MS ?? 1_200_000);
const isForeman = (name) => name.startsWith("foreman-");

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
      mtimeMs: statSync(path).mtimeMs,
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
      : status.startsWith("stalled")
        ? "Suspected stall: nudge it, re-brief it, or take the task back. Do not assume the work is done."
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

const HOLD = "hold"; // a settle that is real but not yet news (see shouldSpeak)

/** The report file this pane already had when it last started working. */
const reportAtWorkStart = new Map();

/**
 * A report unchanged since the pane last started working is the answer to the
 * previous task, not this one. Without this, a finished foreman's report file
 * makes every later settle look like a delivered result. Identity, not time:
 * comparing timestamps against Date.now() loses to filesystem clock granularity.
 */
function freshReport(name) {
  const report = reportHead(name);
  if (!report) return null;
  const before = reportAtWorkStart.get(name);
  if (before !== undefined && before === report.mtimeMs) return null;
  return report;
}

function shouldSpeak(prev, next, name) {
  if (prev === next) return false;
  if (next === "blocked") return true; // a block is always news
  if (!(["idle", "done"].includes(next) && prev === "working")) return false;
  // A foreman works in steps: he dispatches a child, ends his turn, and his own
  // watcher wakes him. Until his report exists that settle - `idle` or `done` -
  // is a turn boundary, so the orchestrator is told once: when the task is
  // finished, or once as a stall.
  if (isForeman(name) && !freshReport(name)) return HOLD;
  return true;
}

/** One pending stall wake per held foreman; re-armed only by a fresh hold. */
const stallTimers = new Map();

function clearStall(name) {
  const timer = stallTimers.get(name);
  if (timer) {
    clearTimeout(timer);
    stallTimers.delete(name);
  }
}

/** Herdr's per-agent monotonic counter: evidence that the pane did something. */
async function stateSeq(name) {
  try {
    const { stdout } = await run("herdr", ["agent", "get", name], { maxBuffer: 1 << 20 });
    const seq = JSON.parse(stdout)?.result?.agent?.state_change_seq;
    return typeof seq === "number" ? seq : null;
  } catch {
    return null;
  }
}

/** Is any of this foreman's own children (herdr panes) still working? */
function familyWorking(slug) {
  const child = new RegExp(`^(worker|planner|reviewer|scout)-${slug}$`);
  return [...panes.values()].some(
    (pane) => pane.named && pane.status === "working" && child.test(pane.name),
  );
}

/** The state counters his children had when he settled (see familyMoved). */
const familyAtHold = new Map();

let readSeq = stateSeq; // overridable so the selftest can drive it

function familyNames(slug) {
  const child = new RegExp(`^(worker|planner|reviewer|scout)-${slug}$`);
  return [...panes.values()].filter((pane) => pane.named && child.test(pane.name)).map((pane) => pane.name);
}

async function snapshotFamily(name, slug) {
  if (familyAtHold.has(name)) return;
  const seqs = new Map();
  for (const child of familyNames(slug)) seqs.set(child, await readSeq(child));
  familyAtHold.set(name, seqs);
}

/**
 * A child can end its turn while a long command keeps running, so `working` alone
 * understates progress. Herdr's per-agent counter still moves when it does
 * anything at all, and that is the difference between a quiet step and a dead chain.
 */
async function familyMoved(name) {
  const seqs = familyAtHold.get(name);
  if (!seqs) return false;
  for (const [child, was] of seqs) {
    const now = await readSeq(child);
    if (now !== null && was !== null && now !== was) return true;
  }
  return false;
}

const QUIET_ROUNDS = 4; // up to ~80 minutes of proven-quiet before a nudge

/**
 * Wake on a dead chain quickly, and on a long wait slowly.
 *
 * A foreman settles between steps; if one of his own children is still working,
 * that is a step boundary and he will be woken by his own watcher. If nothing of
 * his is working and there is no report, the chain is dead - and that is news
 * within minutes, not half an hour. Subagents he runs inside his own session are
 * invisible here, which is exactly why the dead-chain check exists.
 */
async function armStall(name, round = 0) {
  if (stallTimers.has(name)) return;
  const armedAt = await readSeq(name);
  await snapshotFamily(name, name.replace(/^foreman-/, ""));
  const timer = setTimeout(async () => {
    stallTimers.delete(name);
    if (freshReport(name)) return void familyAtHold.delete(name); // a stale report is not a result either
    const pane = [...panes.values()].find((entry) => entry.name === name);
    if (!pane || !["idle", "done"].includes(pane.status)) return void familyAtHold.delete(name);
    const slug = name.replace(/^foreman-/, "");
    const waiting = familyWorking(slug);
    const moved = (await readSeq(name)) !== armedAt;
    const childMoved = await familyMoved(name);
    if (round < QUIET_ROUNDS && (waiting || moved || childMoved)) {
      const why = waiting ? "a child is working" : childMoved ? "a child is active" : "he is active";
      log(`${name}: quiet but ${why} - re-arming`);
      familyAtHold.delete(name);
      return void armStall(name, round + 1);
    }
    const minutes = Math.max(1, Math.round(quietMs / 60_000));
    const status = `quiet ${minutes}m: no report, nothing working, no activity`;
    log(`${name}: ${status} (wake)`);
    familyAtHold.delete(name);
    void (async () => {
      try {
        await enqueue(name, status);
      } catch (error) {
        log(`quiet wake error: ${error.message}`);
      }
    })();
  }, quietMs);
  timer.unref?.();
  stallTimers.set(name, timer);
}

async function ingest(paneId, status) {
  if (!paneId || !status) return;
  if (paneId === selfPane) return;
  let known = panes.get(paneId);
  if (!known) {
    // In a selftest the pane map is fake on purpose; refreshing it from the live
    // workspace would drag real agents in and make the checks depend on them.
    if (!SELFTEST) await refreshMap().catch(() => {});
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
    if (isForeman(known.name)) {
      reportAtWorkStart.set(known.name, reportHead(known.name)?.mtimeMs ?? null);
      familyAtHold.delete(known.name);
    }
    clearStall(known.name);
    if (pending.delete(known.name)) log(`${known.name}: working again, dropped from the batch`);
    if (pending.size === 0) cancelTimer();
    return;
  }
  const speak = shouldSpeak(previous, status, known.name);
  if (speak === true) await enqueue(known.name, status);
  else if (speak === HOLD) {
    log(`${known.name}: ${previous} -> ${status} (held: foreman between steps, no report)`);
    await armStall(known.name);
  } else log(`${known.name}: ${previous} -> ${status} (quiet)`);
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
  // A leftover fixture report would make the next run's first check lie.
  for (const name of ["foreman-solo", "foreman-stall", "worker-solo", "worker-a", "worker-b", "worker-c", "worker-d"]) {
    try {
      unlinkSync(`${REPORT_DIR}/${name}.md`);
    } catch {
      // absent is the normal case
    }
  }
  panes.clear();
  const seed = (id, name, status) => panes.set(id, { name, status, named: true });
  const sent = [];
  deliver = async (msg) => sent.push(msg);
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  // A flush composes its message with a subprocess call, so "sent" can still grow
  // after the ingest that triggered it returned. Wait for it to stop growing.
  const drain = async () => {
    let last = -1;
    while (last !== sent.length) {
      last = sent.length;
      await wait(400);
    }
  };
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

  // Reset the fake family to quiet: check 3 deliberately left a child mid-flight.
  await ingest("w9:p5", "done");
  await ingest("w9:p6", "idle");
  await wait(COALESCE_MS + 400);
  await drain();

  // 6. a foreman's between-steps settle is not news: he ends his turn to let a
  //    child run, and his own watcher wakes him.
  const held = sent.length;
  seed("w9:p7", "foreman-idle", "working");
  await ingest("w9:p7", "idle");
  check("foreman idle without a report stays quiet", sent.length === held, `${sent.length - held} prompt(s)`);

  // 7. a report written during this turn is exactly the wake we want.
  seed("w9:pB", "foreman-report", "working");
  await ingest("w9:pB", "working");
  writeFileSync(`${REPORT_DIR}/foreman-report.md`, "# foreman-report\n\nfinished\n");
  await ingest("w9:pB", "idle");
  check("foreman with a report wakes", sent.length === held + 1, `${sent.length - held - 1} prompt(s)`);
  unlinkSync(`${REPORT_DIR}/foreman-report.md`);

  // 8. a report left over from the previous task is stale, not this task's result.
  const stale = sent.length;
  seed("w9:pC", "foreman-stale", "working");
  writeFileSync(`${REPORT_DIR}/foreman-stale.md`, "# foreman-stale\n\nold task\n");
  const staleTime = new Date(Date.now() - 60_000);
  utimesSync(`${REPORT_DIR}/foreman-stale.md`, staleTime, staleTime);
  await ingest("w9:pC", "working");
  await ingest("w9:pC", "done");
  check("a stale report does not count as this task's result", sent.length === stale, `${sent.length - stale} prompt(s)`);
  unlinkSync(`${REPORT_DIR}/foreman-stale.md`);

  // 9. ...and a stale report does not silence the net either.
  quietMs = 250;
  seed("w9:pD", "foreman-quiet", "working");
  writeFileSync(`${REPORT_DIR}/foreman-quiet.md`, "# foreman-quiet\n\nold task\n");
  utimesSync(`${REPORT_DIR}/foreman-quiet.md`, staleTime, staleTime);
  await ingest("w9:pD", "working");
  await ingest("w9:pD", "done");
  const beforeQuiet = sent.length;
  await wait(800);
  check(
    "a stale report does not silence the net",
    sent.length === beforeQuiet + 1 && (sent.at(-1) ?? "").includes("quiet"),
    `${sent.length - beforeQuiet} prompt(s)`,
  );
  await wait(400);
  check("the quiet wake is not repeated", sent.length === beforeQuiet + 1, `${sent.length - beforeQuiet} prompt(s)`);
  unlinkSync(`${REPORT_DIR}/foreman-quiet.md`);

  // 10. a foreman whose own worker is still running is between steps, not dead.
  await drain();
  seed("w9:pE", "foreman-busy", "working");
  seed("w9:pF", "worker-busy", "working");
  await ingest("w9:pE", "done");
  const between = sent.length;
  await wait(900);
  check("a working child keeps the foreman quiet", sent.length === between, `${sent.length - between} prompt(s)`);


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
