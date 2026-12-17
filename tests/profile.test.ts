import { describe, test, expect, afterEach } from "bun:test";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import profileExtension, {
	ROLES,
	stripFrontmatter, parseModel, toolsForRole, agentsDirCandidates, resolveAgentsDir,
	skillsDirCandidates, resolveSkillFile,
} from "../extensions/profile.ts";

const savedEnv = process.env.ORQ_AGENTS_DIR;
const savedSkillsEnv = process.env.ORQ_SKILLS_DIR;
const tempDirs: string[] = [];
afterEach(() => {
	if (savedEnv === undefined) delete process.env.ORQ_AGENTS_DIR;
	else process.env.ORQ_AGENTS_DIR = savedEnv;
	if (savedSkillsEnv === undefined) delete process.env.ORQ_SKILLS_DIR;
	else process.env.ORQ_SKILLS_DIR = savedSkillsEnv;
	for (const d of tempDirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

function makeHarness(opts: { setModelResult?: boolean; findResult?: any; flags?: Record<string, any>; activeTools?: string[] } = {}) {
	const calls: string[] = [];
	const handlers: Record<string, any> = {};
	const flagOpts: Record<string, any> = {};
	let commandHandler: any;
	const flags = opts.flags ?? {};
	const pi: any = {
		registerFlag: (n: string, o: any) => { calls.push(`registerFlag:${n}`); flagOpts[n] = o; },
		getFlag: (n: string) => flags[n],
		registerCommand: (n: string, o: any) => { calls.push(`registerCommand:${n}`); commandHandler = o.handler; },
		on: (ev: string, h: any) => { handlers[ev] = h; },
		setModel: async (m: any) => { calls.push(`setModel:${m.provider}/${m.id}`); return opts.setModelResult ?? true; },
		setThinkingLevel: (l: string) => calls.push(`setThinkingLevel:${l}`),
		setActiveTools: (t: string[]) => calls.push(`setActiveTools:${t.join(",")}`),
		getActiveTools: () => opts.activeTools ?? ["read", "bash", "edit", "write", "grep", "find", "ls"],
		getAllTools: () => [],
		getThinkingLevel: () => "medium",
	};
	const notifications: any[] = [];
	const statuses: any[] = [];
	const ctx: any = {
		cwd: "/nonexistent-cwd-that-must-not-be-searched",
		ui: {
			notify: (msg: string, kind: string) => notifications.push({ msg, kind }),
			setStatus: (k: string, t: string) => { statuses.push([k, t]); calls.push(`setStatus:${k}:${t}`); },
		},
		modelRegistry: {
			find: (p: string, id: string) => {
				if ("findResult" in opts) return opts.findResult;
				return { provider: p, id };
			},
		},
	};
	profileExtension(pi);
	calls.length = 0; // registration noise
	return { pi, ctx, handlers, calls, notifications, statuses, flagOpts, getCommand: () => commandHandler };
}
const setters = (calls: string[]) => calls.filter((c) => /^(setModel|setThinkingLevel|setActiveTools|setStatus)/.test(c));
// Pins live in agents/<role>.md (single source); tests read them instead of hardcoding.
function pinnedModel(role: string) {
	const text = readFileSync(join(resolveAgentsDir()!, `${role}.md`), "utf8");
	const line = text.match(/^model:\s*(.+)$/m)![1].trim();
	const m = parseModel(line);
	return { ref: `${m.provider}/${m.id}`, level: m.level };
}
function frontmatterLine(role: string, key: string): string | undefined {
	const lines = readFileSync(join(resolveAgentsDir()!, `${role}.md`), "utf8").split("\n");
	if (lines[0]?.trim() !== "---") return undefined;
	const close = lines.findIndex((l, i) => i > 0 && l.trim() === "---");
	return lines.slice(1, close).find((l) => l.startsWith(`${key}:`));
}
const listOf = (line: string) => line.replace(/^[^:]+:\s*/, "").split(",").map((s) => s.trim()).filter(Boolean);

// The single source of truth this slice ships: explicit per-role tools.
const EXPECTED_TOOLS: Record<string, string[]> = {
	angel: ["read", "bash", "edit", "write", "grep", "find", "ls", "question"],
	foreman: ["read", "bash", "grep", "find", "ls"],
	planner: ["read", "bash", "grep", "find", "ls"],
	researcher: ["read", "bash", "grep", "find", "ls", "web-search"],
	reviewer: ["read", "bash", "grep", "find", "ls"],
	scout: ["read", "bash", "grep", "find", "ls"],
	worker: ["read", "bash", "edit", "write", "grep", "find", "ls"],
};
const AVAILABLE = "angel, foreman, planner, researcher, reviewer, scout, worker";
// persistent: is read by Python paths.persistent_of (strict), ignored by profile.ts.
const EXPECTED_PERSISTENT: Record<string, string> = {
	angel: "persistent: false",
	foreman: "persistent: true",
	planner: "persistent: false",
	researcher: "persistent: false",
	reviewer: "persistent: false",
	scout: "persistent: false",
	worker: "persistent: true",
};

describe("helpers", () => {
	test("constants pinned", () => {
		expect(ROLES).toEqual(["angel", "foreman", "planner", "researcher", "reviewer", "scout", "worker"]);
	});
	test("parseModel plain => medium, :level, legacy #", () => {
		expect(parseModel("opencode-go/muse-ember-1.1-free")).toEqual({ provider: "opencode-go", id: "muse-ember-1.1-free", level: "medium" });
		expect(parseModel("opencode-go/deepseek-v4.1-flash:max")).toEqual({ provider: "opencode-go", id: "deepseek-v4.1-flash", level: "max" });
		expect(parseModel("prov/mod#high")).toEqual({ provider: "prov", id: "mod", level: "high" });
	});
	test("parseModel rejects bad", () => {
		for (const b of ["", "noslash", "prov/", "/mod", "prov/mod:", "prov/mod#", "prov/mod:bogus", "prov/mod:high:extra", "a b/c", "prov/mod#high:x"]) {
			expect(() => parseModel(b)).toThrow();
		}
	});
	test("stripFrontmatter", () => {
		expect(stripFrontmatter("---\nmodel: x/y\n---\n\n\nBody line\n")).toBe("Body line\n");
		expect(stripFrontmatter("no frontmatter\nbody")).toBe("no frontmatter\nbody");
		expect(stripFrontmatter("\n\nhello")).toBe("hello");
	});
	test("toolsForRole filters declared to active, preserving declared order", () => {
		const active = ["read", "bash", "edit", "write", "grep", "find", "ls"];
		expect(toolsForRole(active, ["bash", "read"])).toEqual(["bash", "read"]);
		expect(toolsForRole(active, ["read", "question", "bogus"])).toEqual(["read"]);
		expect(toolsForRole(["read", "question"], ["read", "question"])).toEqual(["read", "question"]);
	});
	test("toolsForRole: empty declared or empty active => []", () => {
		const active = ["read", "bash", "edit", "write", "grep", "find", "ls"];
		expect(toolsForRole(active, [])).toEqual([]);
		expect(toolsForRole([], ["read", "bash"])).toEqual([]);
	});
	test("agentsDirCandidates env first, resolve finds real dir", () => {
		process.env.ORQ_AGENTS_DIR = "/tmp/some-custom-agents";
		expect(agentsDirCandidates()[0]).toBe("/tmp/some-custom-agents");
		delete process.env.ORQ_AGENTS_DIR;
		const dir = resolveAgentsDir();
		expect(dir).toBeTruthy();
		expect(dir!.endsWith("agents")).toBe(true);
		expect(existsSync(join(dir!, "worker.md"))).toBe(true);
	});
	test("factory registers profile flags with defaults", () => {
		const h = makeHarness();
		expect(h.flagOpts.profile.default).toBe("angel");
		expect(h.flagOpts["profile-keep-model"].default).toBe(false);
	});
});

describe("(a) --profile worker applies", () => {
	test("session_start ordered setters, status, body append", async () => {
		const w = pinnedModel("worker");
		const h = makeHarness({ flags: { profile: "worker" } });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			`setModel:${w.ref}`,
			`setThinkingLevel:${w.level}`,
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		expect(h.statuses).toEqual([["profile", "profile: worker"]]);
		expect(h.notifications).toEqual([]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt.startsWith("BASE\n\nYou are the worker")).toBe(true);
	});
	test("no-profile session_start => no setters, no setStatus", async () => {
		const h = makeHarness({ flags: {} });
		await h.handlers.session_start({}, h.ctx);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" })).toBeUndefined();
	});
});

describe("(b) /profile command", () => {
	test("planner switches; no-arg info; bogus zero-mutation", async () => {
		const h = makeHarness({ flags: { profile: "worker" }, activeTools: ["read", "bash", "edit", "write", "grep", "find", "ls"] });
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		const p = pinnedModel("planner");
		await h.getCommand()("planner", h.ctx);
		expect(h.calls).toEqual([
			`setModel:${p.ref}`,
			`setThinkingLevel:${p.level}`,
			"setActiveTools:read,bash,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt.startsWith("BASE\n\nYou are the planner")).toBe(true);
		// no-arg info
		h.calls.length = 0; h.notifications.length = 0;
		await h.getCommand()("", h.ctx);
		expect(h.notifications).toEqual([{
			msg: `profile: active planner; available: ${AVAILABLE}`, kind: "info",
		}]);
		expect(setters(h.calls)).toEqual([]);
		// bogus after prior good: error + zero setters, prior status/body untouched
		h.calls.length = 0; h.notifications.length = 0; const stBefore = [...h.statuses];
		await h.getCommand()("bogus", h.ctx);
		expect(h.notifications).toEqual([{
			msg: `profile: unknown role "bogus" (available: ${AVAILABLE})`, kind: "error",
		}]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual(stBefore);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toContain("You are the planner");
	});
});

describe("(c) failure cases: error + zero mutation after prior good apply", () => {
	async function priorGood(h: ReturnType<typeof makeHarness>) {
		await h.getCommand()("worker", h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
	}
	test("unknown role", async () => {
		const h = makeHarness({});
		await priorGood(h);
		await h.getCommand()("nope", h.ctx);
		expect(h.notifications[0].kind).toBe("error");
		expect(setters(h.calls)).toEqual([]);
	});
	test("cannot locate agents dir via ORQ_AGENTS_DIR=/nonexistent", async () => {
		process.env.ORQ_AGENTS_DIR = "/nonexistent/orq-agents-dir";
		const h = makeHarness({});
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: cannot locate agents dir", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" })).toBeUndefined();
	});
	test("missing file via ORQ_AGENTS_DIR empty temp", async () => {
		const empty = mkdtempSync(join(tmpdir(), "orq-empty-agents-"));
		tempDirs.push(empty);
		process.env.ORQ_AGENTS_DIR = empty;
		const h = makeHarness({});
		// prior good cannot happen with env overridden before creation from same dir;
		// apply worker first is impossible, so: zero setters + exact error is the pin here,
		// and prior-state-untouched is covered by unknown/find/setModel cases below.
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: missing agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" })).toBeUndefined();
	});
	test("find undefined", async () => {
		const h = makeHarness({ findResult: undefined });
		// need prior good: use keep-model session_start as prior (find not consulted; keep-model is session_start-only), then unset flag for failing /profile call
		h.pi.getFlag = (n: string) => n === "profile" ? "worker" : n === "profile-keep-model" ? true : undefined;
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		h.pi.getFlag = () => undefined;
		await h.getCommand()("planner", h.ctx);
		expect(h.notifications).toEqual([{ msg: `profile: model not found ${pinnedModel("planner").ref}`, kind: "error" }]);
		expect(h.calls).toEqual([]); // find is not a setter; zero setters recorded
		expect(h.handlers.before_agent_start({ systemPrompt: "B" }).systemPrompt).toContain("You are the worker");
	});
	test("setModel false", async () => {
		// Assumption (extensions.md:1971): Pi setModel false means auth not configured, with no model state change; the mock only records calls, so zero later setters pins the rest.
		const h = makeHarness({ setModelResult: false });
		h.pi.getFlag = (n: string) => n === "profile" ? "worker" : n === "profile-keep-model" ? true : undefined;
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		h.pi.getFlag = () => undefined;
		await h.getCommand()("planner", h.ctx);
		expect(h.notifications).toEqual([{ msg: `profile: model unavailable ${pinnedModel("planner").ref}`, kind: "error" }]);
		// only the failed setModel attempt; no setThinkingLevel/setActiveTools/setStatus
		expect(h.calls).toEqual([`setModel:${pinnedModel("planner").ref}`]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" }).systemPrompt).toContain("You are the worker");
	});
});

describe("(d) keep-model", () => {
	test("skips setModel/setThinkingLevel, applies tools/status/body", async () => {
		const h = makeHarness({ flags: { profile: "planner", "profile-keep-model": true }, findResult: undefined });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			"setActiveTools:read,bash,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt.startsWith("BASE\n\nYou are the planner")).toBe(true);
	});
	test("/profile under keep-model applies pin (keep-model is session_start-only)", async () => {
		const h = makeHarness({ flags: { profile: "worker", "profile-keep-model": true } });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		h.calls.length = 0; h.notifications.length = 0;
		const p = pinnedModel("planner");
		await h.getCommand()("planner", h.ctx);
		expect(h.calls).toEqual([
			`setModel:${p.ref}`,
			`setThinkingLevel:${p.level}`,
			"setActiveTools:read,bash,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		expect(h.notifications).toEqual([]);
	});
});

describe("(e) tools: frontmatter", () => {
	const tempWorker = (content: string, activeTools = ["read", "bash", "edit", "write", "grep", "find", "ls", "question"]) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-tools-agents-"));
		tempDirs.push(dir);
		writeFileSync(join(dir, "worker.md"), content);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({ activeTools });
	};
	const header = "---\nmodel: opencode-go/muse-ember-1.1-free:max\n";
	test("temp agents dir: tools line drives setActiveTools order", async () => {
		const h = tempWorker(`${header}tools: read,question,bash\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual([
			"setModel:opencode-go/muse-ember-1.1-free",
			"setThinkingLevel:max",
			"setActiveTools:read,question,bash",
			"setStatus:profile:profile: worker",
		]);
		expect(h.notifications).toEqual([]);
	});
	test("tools names whitespace trimmed", async () => {
		const h = tempWorker(`${header}tools: read , question , bash\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual([
			"setModel:opencode-go/muse-ember-1.1-free",
			"setThinkingLevel:max",
			"setActiveTools:read,question,bash",
			"setStatus:profile:profile: worker",
		]);
		expect(h.notifications).toEqual([]);
	});
	test("empty/whitespace-only tools line is a load error, zero setters", async () => {
		for (const toolsLine of ["tools:", "tools:  "]) {
			const h = tempWorker(`${header}${toolsLine}\n---\n\nYou are the worker (temp).\n`);
			await h.getCommand()("worker", h.ctx);
			expect(h.notifications).toEqual([{ msg: "profile: empty tools: line in agents/worker.md", kind: "error" }]);
			expect(setters(h.calls)).toEqual([]);
		}
	});
	test("missing tools line is a load error, zero setters (body tools: line ignored)", async () => {
		const h = tempWorker(`${header}---\n\ntools: read\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no tools: line in agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
	test("all-unknown tools line errors before setModel", async () => {
		const h = tempWorker(`${header}tools: bogus,nope\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no usable tools in agents/worker.md", kind: "error" }]);
		expect(h.calls.some((c) => c.startsWith("setModel:"))).toBe(false);
		expect(setters(h.calls)).toEqual([]);
	});
	test("body model: line ignored when frontmatter has none -> no model error", async () => {
		const h = tempWorker("---\ntools: read\n---\n\nmodel: opencode-go/muse-ember-1.1-free:max\nYou are the worker (temp).\n");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no model: line in agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
});

describe("(g) skills: frontmatter", () => {
	const header = "---\nmodel: opencode-go/muse-ember-1.1-free:max\n";
	const tempWorker = (skillsLine: string | undefined, activeTools?: string[]) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-skills-agents-"));
		tempDirs.push(dir);
		const fm = `${header}tools: read,bash\n${skillsLine === undefined ? "" : `${skillsLine}\n`}`;
		writeFileSync(join(dir, "worker.md"), `${fm}---\n\nPROFILE BODY`);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({ activeTools });
	};
	const tempSkills = (skills: Record<string, string>) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-skills-dir-"));
		tempDirs.push(dir);
		for (const [name, content] of Object.entries(skills)) {
			mkdirSync(join(dir, name), { recursive: true });
			writeFileSync(join(dir, name, "SKILL.md"), content);
		}
		process.env.ORQ_SKILLS_DIR = dir;
		return dir;
	};
	const alpha = "---\nname: alpha\ndescription: A\n---\n\nALPHA";
	const beta = "---\nname: beta\ndescription: B\n---\n\nBETA";
	const SETTERS = [
		"setModel:opencode-go/muse-ember-1.1-free",
		"setThinkingLevel:max",
		"setActiveTools:read,bash",
		"setStatus:profile:profile: worker",
	];

	test("skillsDirCandidates env authoritative, else cwd then home", () => {
		process.env.ORQ_SKILLS_DIR = "/tmp/x";
		expect(skillsDirCandidates()).toEqual(["/tmp/x"]);
		delete process.env.ORQ_SKILLS_DIR;
		expect(skillsDirCandidates()).toEqual([
			join(process.cwd(), ".agents", "skills"),
			join(process.env.HOME || homedir(), ".agents", "skills"),
		]);
	});
	test("resolveSkillFile reads candidates in order; missing => undefined", () => {
		const dir = tempSkills({ alpha });
		expect(resolveSkillFile("alpha")).toBe(join(dir, "alpha", "SKILL.md"));
		expect(resolveSkillFile("nope")).toBeUndefined();
		mkdirSync(join(dir, "weird", "SKILL.md"), { recursive: true });
		expect(resolveSkillFile("weird")).toBeUndefined(); // a directory is not a file
	});
	test("exact prompt: profile body then skill bodies in declared order", async () => {
		tempSkills({ alpha, beta });
		const h = tempWorker("skills: alpha, beta");
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual(SETTERS);
		expect(h.notifications).toEqual([]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA\n\nBETA");
		expect(out.systemPrompt).not.toContain("name: alpha");
	});
	test("skills names trimmed and deduped in declared order", async () => {
		tempSkills({ alpha, beta });
		const h = tempWorker("skills:  alpha , alpha , beta  ");
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA\n\nBETA");
		expect(prompt.split("ALPHA")).toHaveLength(2);
	});
	test("absent skills: line applies with no skill body", async () => {
		const h = tempWorker(undefined);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe("BASE\n\nPROFILE BODY");
	});
	test("frontmatter-only skill body appends nothing", async () => {
		tempSkills({ empty: "---\nname: empty\ndescription: E\n---\n" });
		const h = tempWorker("skills: empty");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe("BASE\n\nPROFILE BODY");
	});
	test("unreadable skill is a load error, zero setters", async () => {
		if (process.getuid?.() === 0) return; // root can read mode-000 files
		const dir = tempSkills({ locked: alpha });
		const file = join(dir, "locked", "SKILL.md");
		chmodSync(file, 0o000);
		const h = tempWorker("skills: locked");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: cannot read skill: locked", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		chmodSync(file, 0o644); // let afterEach clean up
	});
	test("empty/whitespace-only skills line is a load error, zero setters", async () => {
		for (const line of ["skills:", "skills:  "]) {
			const h = tempWorker(line);
			await h.getCommand()("worker", h.ctx);
			expect(h.notifications).toEqual([{ msg: "profile: empty skills: line in agents/worker.md", kind: "error" }]);
			expect(setters(h.calls)).toEqual([]);
		}
	});
	test("bad skill name is a load error, zero setters", async () => {
		const h = tempWorker("skills: ../evil");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: 'profile: bad skill name "../evil" in agents/worker.md', kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
	test("missing skill is a load error, zero setters, no prompt", async () => {
		tempSkills({});
		const h = tempWorker("skills: nope");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: skill not found: nope", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" })).toBeUndefined();
	});
	test("missing skill after a good apply keeps the prior prompt and status", async () => {
		tempSkills({ alpha });
		const h = tempWorker("skills: alpha");
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA");
		h.calls.length = 0; h.notifications.length = 0; const stBefore = [...h.statuses];
		writeFileSync(join(process.env.ORQ_AGENTS_DIR!, "worker.md"), `${header}tools: read,bash\nskills: nope\n---\n\nPROFILE BODY`);
		tempSkills({}); // switch to an empty skills dir
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: skill not found: nope", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual(stBefore);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe(prompt);
	});
});

describe("(h) duplicate profile extension in one load", () => {
	const extPath = fileURLToPath(new URL("../extensions/profile.ts", import.meta.url));
	const savedArgv = process.argv;
	afterEach(() => { process.argv = savedArgv; });

	test("reload: a second load with no explicit argv still registers", () => {
		const h1 = makeHarness();
		const h2 = makeHarness();
		for (const h of [h1, h2]) {
			expect(h.flagOpts.profile.default).toBe("angel");
			expect(h.getCommand()).toBeDefined();
			expect(Object.keys(h.handlers)).toContain("session_start");
		}
	});
	test("explicit -e copy registers; a discovered copy yields to it", () => {
		const other = mkdtempSync(join(tmpdir(), "orq-argv-ext-"));
		tempDirs.push(other);
		mkdirSync(join(other, "extensions"));
		writeFileSync(join(other, "extensions", "profile.ts"), "// another copy\n");
		process.argv = ["pi", "-e", join(other, "extensions", "profile.ts")];
		const hOther = makeHarness();
		expect(hOther.flagOpts).toEqual({});
		expect(hOther.getCommand()).toBeUndefined();
		expect(Object.keys(hOther.handlers)).toEqual([]);
		for (const explicit of [extPath, `file://${extPath}`]) {
			process.argv = ["pi", "-e", explicit];
			const hSelf = makeHarness();
			expect(hSelf.flagOpts.profile.default).toBe("angel");
			expect(hSelf.getCommand()).toBeDefined();
			expect(Object.keys(hSelf.handlers)).toContain("session_start");
		}
	});
});

describe("(f) real profiles", () => {
	test("every role declares tools matching the map; only researcher has web-search", () => {
		for (const role of ROLES) {
			const line = frontmatterLine(role, "tools");
			expect(line).toBeTruthy();
			const declared = listOf(line!);
			expect(declared).toEqual(EXPECTED_TOOLS[role]);
			expect(declared.includes("web-search")).toBe(role === "researcher");
		}
	});
	test("every role declares skills: ponytail", () => {
		for (const role of ROLES) expect(frontmatterLine(role, "skills")).toBe("skills: ponytail");
	});
	test("every role declares persistent: true only for foreman/worker", () => {
		for (const role of ROLES) expect(frontmatterLine(role, "persistent")).toBe(EXPECTED_PERSISTENT[role]);
	});
	test("real worker prompt appends the ponytail body after the worker body", async () => {
		const h = makeHarness({});
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toContain("# Ponytail");
		expect(prompt.indexOf("# Ponytail")).toBeGreaterThan(prompt.indexOf("You are the worker"));
	});
	test("researcher applies declared tools in declared order, filtered to active", async () => {
		const h = makeHarness({ activeTools: ["question", "web-search", "ls", "find", "grep", "write", "edit", "bash", "read"] });
		await h.getCommand()("researcher", h.ctx);
		const r = pinnedModel("researcher");
		expect(h.calls).toEqual([
			`setModel:${r.ref}`,
			`setThinkingLevel:${r.level}`,
			"setActiveTools:read,bash,grep,find,ls,web-search",
			"setStatus:profile:profile: researcher",
		]);
		expect(h.notifications).toEqual([]);
	});
});
