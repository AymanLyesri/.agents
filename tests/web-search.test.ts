import { describe, test, expect } from "bun:test";
import webSearchExtension, { PARAMETERS, parseResults, validateSearchInput, webSearch } from "../extensions/web-search.ts";

type FetchCall = { url: string; init: any };

function makeHarness(response?: any) {
	let toolDef: any;
	const calls: FetchCall[] = [];
	const fetchImpl = async (url: string, init?: any) => {
		calls.push({ url, init });
		if (response instanceof Error) throw response;
		return response ?? { ok: true, status: 200, text: async () => "" };
	};
	const pi: any = { registerTool: (def: any) => { toolDef = def; } };
	webSearchExtension(pi, fetchImpl);
	const run = (params: any, signal?: any) => toolDef.execute("call-1", params, signal, undefined, {});
	return { toolDef, calls, run };
}
const text = (r: any) => r.content[0].text;
const htmlResponse = (html: string) => ({ ok: true, status: 200, text: async () => html });

const FIXTURE = `
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage%3Fa%3D1%26b%3D2&amp;rut=xyz">Example &amp; <b>Title</b></a>
  </h2>
  <a class="result__snippet" href="https://example.com/page">A <b>snippet</b> with &quot;entities&quot; &amp; more.</a>
</div>
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="https://second.example/direct">Second</a>
  </h2>
  <a class="result__snippet" href="https://second.example/direct">Second snippet.</a>
</div>
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="/l/?uddg=https%3A%2F%2Fthird.example%2F">Third</a>
  </h2>
  <a class="result__snippet" href="https://third.example/">Third snippet.</a>
</div>
`;

const EXPECTED = [
	{ title: "Example & Title", url: "https://example.com/page?a=1&b=2", snippet: 'A snippet with "entities" & more.' },
	{ title: "Second", url: "https://second.example/direct", snippet: "Second snippet." },
	{ title: "Third", url: "https://third.example/", snippet: "Third snippet." },
];

describe("registration metadata", () => {
	test("name/label/parameters; no executionMode", () => {
		const h = makeHarness();
		expect(h.toolDef.name).toBe("web-search");
		expect(h.toolDef.label).toBe("Web Search");
		expect(h.toolDef.executionMode).toBeUndefined();
		expect(h.toolDef.parameters).toEqual(PARAMETERS);
		expect(PARAMETERS.required).toEqual(["query"]);
		expect(PARAMETERS.properties.query.type).toBe("string");
		expect(PARAMETERS.properties.maxResults.type).toBe("integer");
		expect(PARAMETERS.properties.maxResults.minimum).toBe(1);
		expect(PARAMETERS.properties.maxResults.maximum).toBe(10);
		expect(PARAMETERS.properties.maxResults.default).toBe(5);
	});
});

describe("validation bounds", () => {
	test("query must be a non-empty string", () => {
		expect(validateSearchInput({ query: "term" })).toBeNull();
		expect(validateSearchInput({ query: "" })).toContain("Error:");
		expect(validateSearchInput({ query: "   " })).toContain("query");
		expect(validateSearchInput({})).toContain("query");
		expect(validateSearchInput({ query: 7 })).toContain("query");
		expect(validateSearchInput(undefined)).toContain("Error:");
	});
	test("maxResults integer 1..10", () => {
		expect(validateSearchInput({ query: "q", maxResults: 1 })).toBeNull();
		expect(validateSearchInput({ query: "q", maxResults: 10 })).toBeNull();
		expect(validateSearchInput({ query: "q", maxResults: 0 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: 11 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: 1.5 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: "5" })).toContain("1-10");
	});
	test("invalid via execute => isError result, zero fetch calls", async () => {
		const h = makeHarness(htmlResponse(FIXTURE));
		for (const params of [{ query: "" }, { query: "q", maxResults: 99 }]) {
			const r = await h.run(params);
			expect(r.isError).toBe(true);
			expect(text(r)).toContain("Error:");
			expect(r.details.results).toEqual([]);
		}
		expect(h.calls).toEqual([]);
	});
});

describe("parser", () => {
	test("redirect href, entities, <b> tags, direct + relative urls", () => {
		expect(parseResults(FIXTURE, 5)).toEqual(EXPECTED);
	});
	test("uddg extracted only from DuckDuckGo /l/ redirects", () => {
		const html = `<a class="result__a" href="https://example.com/?uddg=https%3A%2F%2Fother.example%2F">Direct</a>`;
		expect(parseResults(html, 1)[0].url).toBe("https://example.com/?uddg=https%3A%2F%2Fother.example%2F");
	});
	test("cap at maxResults and empty html", () => {
		expect(parseResults(FIXTURE, 1)).toEqual([EXPECTED[0]]);
		expect(parseResults(FIXTURE, 0)).toEqual([]);
		expect(parseResults("", 5)).toEqual([]);
	});
	test("drops empty title/url; snippet pairs with the next anchor only", () => {
		const html = `
			<a class="result__snippet">orphan snippet</a>
			<a class="result__a" href="https://first.example/">First</a>
			<a class="result__snippet"><b>paired</b>  snippet</a>
			<a class="result__a" href="https://second.example/">Second</a>
			<a class="result__a" href="https://empty-title.example/"></a>
			<a class="result__snippet">dropped with its anchor</a>
			<a class="result__a" href="">No url</a>
		`;
		expect(parseResults(html, 5)).toEqual([
			{ title: "First", url: "https://first.example/", snippet: "paired snippet" },
			{ title: "Second", url: "https://second.example/", snippet: "" },
		]);
	});
});

describe("webSearch direct", () => {
	test("injected fetch: request URL, parsed results and error shapes", async () => {
		const calls: FetchCall[] = [];
		const okFetch = async (url: string, init?: any) => {
			calls.push({ url, init });
			return htmlResponse(FIXTURE);
		};
		const ok = await webSearch("a b", 2, okFetch as any);
		expect(calls[0].url).toBe("https://html.duckduckgo.com/html/?q=a+b");
		expect(calls[0].init.method).toBe("GET");
		expect(ok).toEqual({ results: [EXPECTED[0], EXPECTED[1]] });
		const httpErr = await webSearch("q", 5, (async () => ({ ok: false, status: 429, text: async () => "" })) as any);
		expect(httpErr).toEqual({ results: [], error: "search failed (HTTP 429)" });
		const thrown = await webSearch("q", 5, (async () => { throw new Error("boom"); }) as any);
		expect(thrown).toEqual({ results: [], error: "search failed: boom" });
	});
});

describe("execute success", () => {
	test("numbered text blocks + details; GET url, user agent, signal", async () => {
		const h = makeHarness(htmlResponse(FIXTURE));
		const controller = new AbortController();
		const r = await h.run({ query: "hello world" }, controller.signal);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe(
			"1. Example & Title\nhttps://example.com/page?a=1&b=2\n" +
				'A snippet with "entities" & more.\n\n' +
				"2. Second\nhttps://second.example/direct\nSecond snippet.\n\n" +
				"3. Third\nhttps://third.example/\nThird snippet.",
		);
		expect(r.details).toEqual({ query: "hello world", results: EXPECTED });
		expect(h.calls.length).toBe(1);
		expect(h.calls[0].url).toBe("https://html.duckduckgo.com/html/?q=hello+world");
		expect(h.calls[0].init.method).toBe("GET");
		expect(h.calls[0].init.headers["User-Agent"]).toContain("Mozilla/5.0");
		expect(h.calls[0].init.signal).toBe(controller.signal);
	});
	test("maxResults default 5 and explicit cap", async () => {
		const many = Array.from({ length: 7 }, (_, i) => `<a class="result__a" href="https://e${i}.example/">T${i}</a><a class="result__snippet">S${i}</a>`).join("");
		const h = makeHarness(htmlResponse(many));
		const r = await h.run({ query: "q" });
		expect(r.details.results.length).toBe(5);
		expect(text(r)).toContain("5. T4");
		expect(text(r)).not.toContain("6. T5");
		const r2 = await h.run({ query: "q", maxResults: 2 });
		expect(r2.details.results.length).toBe(2);
	});
	test("empty results => non-error text + empty details", async () => {
		const h = makeHarness(htmlResponse("<html><body>nothing</body></html>"));
		const r = await h.run({ query: "nothing" });
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe('No results found for "nothing"');
		expect(r.details).toEqual({ query: "nothing", results: [] });
	});
});

describe("execute errors", () => {
	test("HTTP non-ok => isError with status", async () => {
		const h = makeHarness({ ok: false, status: 503, text: async () => "" });
		const r = await h.run({ query: "q" });
		expect(r.isError).toBe(true);
		expect(text(r)).toBe("Error: search failed (HTTP 503)");
		expect(r.details).toEqual({ query: "q", results: [] });
	});
	test("thrown/network error => isError with message", async () => {
		const h = makeHarness(new Error("network down"));
		const r = await h.run({ query: "q" });
		expect(r.isError).toBe(true);
		expect(text(r)).toBe("Error: search failed: network down");
		expect(r.details).toEqual({ query: "q", results: [] });
	});
});
