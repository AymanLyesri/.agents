import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const ROLES = ["angel", "foreman", "planner", "researcher", "reviewer", "scout", "worker"];
const THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];

export function stripFrontmatter(text: string): string {
	const lines = text.split("\n");
	if (lines.length && lines[0].trim() === "---") {
		for (let i = 1; i < lines.length; i++) {
			if (lines[i].trim() === "---") {
				const body = lines.slice(i + 1);
				while (body.length && body[0].trim() === "") body.shift();
				return body.join("\n");
			}
		}
	}
	// No (closed) frontmatter: return text with leading blank lines stripped.
	const body = [...lines];
	while (body.length && body[0].trim() === "") body.shift();
	return body.join("\n");
}

// Mirrors spawn.py parse_model: plain=>medium, `id:level`, legacy `id#level`.
// Returns {provider,id,level}; throws on bad input.
export function parseModel(rawInput: string) {
	const raw = String(rawInput ?? "").trim();
	const bad = () => new Error(`bad model '${raw.slice(0, 80)}' (want provider/model[:thinking])`);
	if (!raw || /\s/.test(raw)) throw bad();
	let base: string, level: string;
	if (raw.includes("#")) {
		const idx = raw.indexOf("#");
		base = raw.slice(0, idx); level = raw.slice(idx + 1);
		if (!level || base.includes(":")) throw bad();
	} else if (raw.slice(raw.lastIndexOf("/") + 1).includes(":")) {
		const idx = raw.lastIndexOf(":");
		base = raw.slice(0, idx); level = raw.slice(idx + 1);
		if (!level) throw bad();
	} else { base = raw; level = "medium"; }
	if (!THINKING_LEVELS.includes(level)) throw bad();
	const slash = base.indexOf("/");
	if (slash < 0) throw bad();
	const provider = base.slice(0, slash), id = base.slice(slash + 1);
	if (!provider || !id || provider.includes(":") || provider.includes("#") || id.includes(":") || id.includes("#")) throw bad();
	return { provider, id, level };
}

export function toolsForRole(activeTools: string[], declared: string[]): string[] {
	return declared.filter((n) => activeTools.includes(n));
}

// Explicit -e/--extension arguments naming an extensions/profile.ts, as realpaths.
function explicitProfileExtensions(): string[] {
	const out: string[] = [];
	const home = process.env.HOME || homedir();
	try {
		const argv = process.argv ?? [];
		for (let i = 0; i < argv.length; i++) {
			let v: string | undefined;
			if ((argv[i] === "-e" || argv[i] === "--extension") && argv[i + 1]) v = argv[i + 1];
			else if (argv[i].startsWith("--extension=")) v = argv[i].slice("--extension=".length);
			else if (argv[i].startsWith("-e=")) v = argv[i].slice(3);
			if (!v) continue;
			// Normalize the way pi does before touching the filesystem.
			try {
				if (v.startsWith("~/")) v = join(home, v.slice(2));
				else if (v.startsWith("file://")) v = fileURLToPath(v);
				v = resolve(v);
				if (statSync(v).isDirectory()) v = join(v, "profile.ts");
				if (!statSync(v).isFile()) continue;
			} catch { continue; }
			if (!v.replace(/\\/g, "/").endsWith("extensions/profile.ts")) continue;
			try { out.push(realpathSync(v)); } catch {}
		}
	} catch {}
	return out;
}

export function agentsDirCandidates(): string[] {
	const out: string[] = [];
	const env = process.env.ORQ_AGENTS_DIR;
	if (env) return [env]; // explicit override is authoritative (no fallthrough)
	// (2) import.meta.url dir/../agents
	let metaDir = "";
	try { metaDir = dirname(fileURLToPath(import.meta.url)); } catch {}
	if (metaDir) out.push(join(metaDir, "..", "agents"));
	// (3) realpath variant
	if (metaDir) {
		try { out.push(join(realpathSync(metaDir), "..", "agents")); } catch {}
	}
	// (4) __dirname variant — never reference unguarded (bun ESM may lack it)
	try {
		// typeof guard: direct reference in typeof is safe even if undeclared
		if (typeof __dirname !== "undefined" && __dirname) out.push(join(__dirname, "..", "agents"));
	} catch {}
	// (5) argv -e/--extension scan for .../extensions/profile.ts
	for (const v of explicitProfileExtensions()) out.push(join(dirname(v), "..", "agents"));
	// (6) well-known install location, last so the sibling lookups win when they work
	const home = process.env.HOME || homedir();
	if (home) out.push(join(home, ".agents", "skills", "ordo-orchestration", "agents"));
	return out;
}

export function resolveAgentsDir(): string | undefined {
	for (const c of agentsDirCandidates()) {
		try { if (existsSync(c) && statSync(c).isDirectory()) return c; } catch {}
	}
	return undefined;
}

export function skillsDirCandidates(): string[] {
	const env = process.env.ORQ_SKILLS_DIR;
	if (env) return [env]; // explicit override is authoritative (no fallthrough)
	return [
		join(process.cwd(), ".agents", "skills"),
		join(process.env.HOME || homedir(), ".agents", "skills"),
	];
}

export function resolveSkillFile(name: string): string | undefined {
	for (const c of skillsDirCandidates()) {
		const file = join(c, name, "SKILL.md");
		try { if (existsSync(file) && statSync(file).isFile()) return file; } catch {}
	}
	return undefined;
}

// Local structural types only (no pi package imports).
type CtxLike = {
	cwd?: string;
	ui: { notify: (msg: string, kind: string) => void; setStatus: (key: string, text: string) => void };
	modelRegistry: { find: (provider: string, id: string) => any };
};
type PiLike = {
	registerFlag: (name: string, opts: any) => void;
	getFlag: (name: string) => any;
	registerCommand: (name: string, opts: any) => void;
	on: (event: string, handler: any) => void;
	setModel: (model: any) => Promise<boolean>;
	setThinkingLevel: (level: string) => void;
	setActiveTools: (tools: string[]) => void;
	getActiveTools: () => string[];
};

export default function profileExtension(pi: PiLike) {
	// A discovered copy must yield to an explicit -e copy; no latch, so reloads and new sessions re-register.
	let self = "";
	try { self = realpathSync(fileURLToPath(import.meta.url)); } catch {}
	const explicit = explicitProfileExtensions();
	if (explicit.length && !explicit.includes(self)) return { applyProfile: async () => false };
	let activeRole: string | undefined;
	let activeBody = "";

	async function applyProfile(roleArg: string, ctx: CtxLike, keepModel: boolean): Promise<boolean> {
		const role = String(roleArg ?? "").trim();
		const fail = (msg: string) => { ctx.ui.notify(msg, "error"); return false; };
		if (!ROLES.includes(role)) {
			return fail(`profile: unknown role "${role}" (available: ${ROLES.join(", ")})`);
		}
		const dir = resolveAgentsDir();
		if (!dir) return fail("profile: cannot locate agents dir");
		let text: string;
		try { text = readFileSync(join(dir, `${role}.md`), "utf8"); }
		catch { return fail(`profile: missing agents/${role}.md`); }
		const allLines = text.split("\n");
		let fmLines: string[] = [];
		if (allLines.length && allLines[0].trim() === "---") {
			const close = allLines.findIndex((l, i) => i > 0 && l.trim() === "---");
			if (close > 0) fmLines = allLines.slice(1, close);
		}
		const m = fmLines.find((l) => /^model:\s*/.test(l));
		if (!m) return fail(`profile: no model: line in agents/${role}.md`);
		const t = fmLines.find((l) => /^tools:\s*/.test(l));
		if (!t) return fail(`profile: no tools: line in agents/${role}.md`);
		const declared = t.replace(/^tools:\s*/, "").split(",").map((s) => s.trim()).filter(Boolean);
		if (!declared.length) return fail(`profile: empty tools: line in agents/${role}.md`);
		const usable = toolsForRole(pi.getActiveTools(), declared);
		if (!usable.length) return fail(`profile: no usable tools in agents/${role}.md`);
		// skills: optional comma-separated names; validate all before loading or applying anything.
		const skillBodies: string[] = [];
		const s = fmLines.find((l) => /^skills:\s*/.test(l));
		if (s !== undefined) {
			const raw = s.replace(/^skills:\s*/, "").split(",").map((n) => n.trim()).filter(Boolean);
			if (!raw.length) return fail(`profile: empty skills: line in agents/${role}.md`);
			const names: string[] = [];
			for (const name of raw) {
				if (!/^[a-z0-9][a-z0-9-]*$/.test(name)) return fail(`profile: bad skill name "${name}" in agents/${role}.md`);
				if (!names.includes(name)) names.push(name);
			}
			for (const name of names) {
				const file = resolveSkillFile(name);
				if (!file) return fail(`profile: skill not found: ${name}`);
				let skillText: string;
				try { skillText = readFileSync(file, "utf8"); }
				catch { return fail(`profile: cannot read skill: ${name}`); }
				const body = stripFrontmatter(skillText);
				if (body) skillBodies.push(body);
			}
		}
		let parsed: ReturnType<typeof parseModel>;
		try { parsed = parseModel(m.replace(/^model:\s*/, "").trim()); }
		catch { return fail(`profile: bad model line in agents/${role}.md`); }
		if (!keepModel) {
			const model = ctx.modelRegistry.find(parsed.provider, parsed.id);
			if (!model) return fail(`profile: model not found ${parsed.provider}/${parsed.id}`);
			const ok = await pi.setModel(model);
			if (!ok) return fail(`profile: model unavailable ${parsed.provider}/${parsed.id}`);
			pi.setThinkingLevel(parsed.level);
		}
		pi.setActiveTools(usable);
		activeRole = role;
		activeBody = [stripFrontmatter(text), ...skillBodies].filter(Boolean).join("\n\n");
		ctx.ui.setStatus("profile", `profile: ${role}`);
		return true;
	}

	pi.registerFlag("profile", { description: "Profile role to apply", type: "string", default: "angel" });
	pi.registerFlag("profile-keep-model", { description: "Keep model/thinking from argv, apply only prompt/tools/status", type: "boolean", default: false });

	pi.on("session_start", async (_event: any, ctx: CtxLike) => {
		const role = pi.getFlag("profile");
		if (role == null || role === "") return;
		await applyProfile(String(role), ctx, Boolean(pi.getFlag("profile-keep-model")));
	});

	pi.on("before_agent_start", (event: any) => {
		if (!activeRole) return undefined;
		return { systemPrompt: event.systemPrompt + "\n\n" + activeBody };
	});

	pi.registerCommand("profile", {
		description: "Show or apply a profile role",
		handler: async (args: string, ctx: CtxLike) => {
			const arg = String(args ?? "").trim();
			if (!arg) {
				ctx.ui.notify(`profile: active ${activeRole ?? "none"}; available: ${ROLES.join(", ")}`, "info");
				return;
			}
			// keepModel is session_start-only (argv --model override); /profile always applies the pin.
			await applyProfile(arg, ctx, false);
		},
	});

	return { applyProfile };
}
