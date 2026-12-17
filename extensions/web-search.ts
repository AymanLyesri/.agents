// Local structural types only (no pi package imports).
export type SearchResult = { title: string; url: string; snippet: string };

const DEFAULT_MAX_RESULTS = 5;
const MAX_RESULTS = 10;
const USER_AGENT =
	"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

export const PARAMETERS = {
	type: "object",
	properties: {
		query: { type: "string", description: "Search query" },
		maxResults: { type: "integer", minimum: 1, maximum: MAX_RESULTS, default: DEFAULT_MAX_RESULTS, description: "How many results to return (1-10, default 5)" },
	},
	required: ["query"],
} as const;

// Pure validation: returns an error string naming the violated field, or null. Unknown fields ignored.
export function validateSearchInput(params: unknown): string | null {
	const p = params as Record<string, unknown> | null | undefined;
	if (!p || typeof p.query !== "string" || p.query.trim() === "") {
		return "Error: query must be a non-empty string";
	}
	if (p.maxResults !== undefined) {
		const m = p.maxResults;
		if (typeof m !== "number" || !Number.isInteger(m) || m < 1 || m > MAX_RESULTS) {
			return `Error: maxResults must be an integer 1-10 (got ${typeof m === "number" ? m : JSON.stringify(m)})`;
		}
	}
	return null;
}

const NAMED_ENTITIES: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };

function decodeEntities(text: string): string {
	return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (whole, body: string) => {
		if (body[0] === "#") {
			const hex = body[1] === "x" || body[1] === "X";
			const code = hex ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
			return Number.isFinite(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole;
		}
		return NAMED_ENTITIES[body.toLowerCase()] ?? whole;
	});
}

function cleanText(html: string): string {
	return decodeEntities(html.replace(/<[^>]*>/g, " ")).replace(/\s+/g, " ").trim();
}

function attr(tag: string, name: string): string {
	const m = tag.match(new RegExp(`\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)')`, "i"));
	return m ? (m[1] ?? m[2] ?? "") : "";
}

// Accepts direct URLs, protocol-relative URLs and DuckDuckGo's uddg= redirect wrapper.
function resolveUrl(href: string): string {
	let h = decodeEntities(href).trim();
	if (!h) return "";
	if (h.startsWith("//")) h = `https:${h}`;
	try {
		const u = new URL(h, "https://duckduckgo.com");
		const isDdgRedirect = (u.hostname === "duckduckgo.com" || u.hostname.endsWith(".duckduckgo.com")) && u.pathname === "/l/";
		return isDdgRedirect ? u.searchParams.get("uddg") || u.href : u.href;
	} catch {
		return h;
	}
}

const ITEM_RE = /(<([a-z0-9]+)\b[^>]*\bclass\s*=\s*["'][^"']*\b(result__a|result__snippet)\b[^"']*["'][^>]*>)([\s\S]*?)<\/\2>/gi;

export function parseResults(html: string, maxResults: number): SearchResult[] {
	const cap = Number.isFinite(maxResults) ? Math.max(0, Math.floor(maxResults)) : DEFAULT_MAX_RESULTS;
	const out: SearchResult[] = [];
	let pending: SearchResult | null = null;
	for (const m of String(html ?? "").matchAll(ITEM_RE)) {
		const openTag = m[1];
		const kind = m[3].toLowerCase();
		const inner = m[4];
		if (kind === "result__a") {
			pending = null;
			const title = cleanText(inner);
			const url = resolveUrl(attr(openTag, "href"));
			if (!title || !url) continue;
			pending = { title, url, snippet: "" };
			out.push(pending);
		} else if (pending) {
			pending.snippet = cleanText(inner);
			pending = null;
		}
	}
	return out.slice(0, cap);
}

function formatResults(results: SearchResult[]): string {
	return results.map((r, i) => `${i + 1}. ${r.title}\n${r.url}\n${r.snippet}`).join("\n\n");
}

type FetchLike = (input: string, init?: any) => Promise<{ ok: boolean; status: number; text: () => Promise<string> }>;
type SearchOutcome = { results: SearchResult[]; error?: string };

export async function webSearch(
	query: string,
	maxResults: number = DEFAULT_MAX_RESULTS,
	fetchImpl: FetchLike = fetch as unknown as FetchLike,
): Promise<SearchOutcome> {
	const url = `https://html.duckduckgo.com/html/?${new URLSearchParams({ q: query }).toString()}`;
	try {
		const response = await fetchImpl(url, {
			method: "GET",
			headers: {
				"User-Agent": USER_AGENT,
				Accept: "text/html,application/xhtml+xml",
				"Accept-Language": "en-US,en;q=0.9",
			},
		});
		if (!response.ok) return { results: [], error: `search failed (HTTP ${response.status})` };
		return { results: parseResults(await response.text(), maxResults) };
	} catch (err) {
		return { results: [], error: `search failed: ${err instanceof Error ? err.message : String(err)}` };
	}
}

type PiLike = { registerTool: (def: any) => void };

function result(text: string, details: unknown, isError = false) {
	return { content: [{ type: "text", text }], details, ...(isError ? { isError: true } : {}) };
}

export default function webSearchExtension(pi: PiLike, fetchImpl: FetchLike = fetch as unknown as FetchLike) {
	pi.registerTool({
		name: "web-search",
		label: "Web Search",
		description:
			"Search the web with DuckDuckGo and return the top results (title, URL, snippet). Search-only: it never fetches page contents. Use 1-10 maxResults (default 5).",
		parameters: PARAMETERS,
		async execute(_toolCallId: string, params: { query: string; maxResults?: number }, signal: unknown, _onUpdate: unknown, _ctx: unknown) {
			const err = validateSearchInput(params);
			const query = typeof params?.query === "string" ? params.query : "";
			if (err) return result(err, { query, results: [] }, true);
			const maxResults = params.maxResults ?? DEFAULT_MAX_RESULTS;
			const withSignal: FetchLike = (input, init) => fetchImpl(input, { ...init, signal: signal as AbortSignal | undefined });
			const outcome = await webSearch(query, maxResults, withSignal);
			if (outcome.error) return result(`Error: ${outcome.error}`, { query, results: [] }, true);
			if (outcome.results.length === 0) return result(`No results found for "${query}"`, { query, results: [] });
			return result(formatResults(outcome.results), { query, results: outcome.results });
		},
	});
}
