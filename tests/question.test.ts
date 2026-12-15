import { describe, test, expect } from "bun:test";
import questionExtension, { OTHER_LABEL, PARAMETERS, validateQuestions } from "../extensions/question.ts";

function makeHarness(opts: { mode?: string; selectAnswers?: (string | undefined)[]; inputAnswers?: (string | undefined)[] } = {}) {
	let toolDef: any;
	const pi: any = { registerTool: (def: any) => { toolDef = def; } };
	questionExtension(pi);
	const selectCalls: any[] = [];
	const inputCalls: any[] = [];
	const selects = [...(opts.selectAnswers ?? [])];
	const inputs = [...(opts.inputAnswers ?? [])];
	const ctx: any = {
		mode: opts.mode ?? "tui",
		ui: {
			select: async (title: string, options: string[]) => { selectCalls.push({ title, options: [...options] }); return selects.shift(); },
			input: async (title: string, placeholder?: string) => { inputCalls.push({ title, placeholder }); return inputs.shift(); },
		},
	};
	const run = (questions: any) => toolDef.execute("call-1", { questions }, undefined, undefined, ctx);
	return { toolDef, ctx, selectCalls, inputCalls, run };
}
const text = (r: any) => r.content[0].text;
const q = (over: object = {}) => ({ question: "Pick?", options: ["A", "B"], ...over });

describe("registration metadata", () => {
	test("name/label/executionMode/parameters limits", () => {
		const h = makeHarness();
		expect(h.toolDef.name).toBe("question");
		expect(h.toolDef.label).toBe("Question");
		expect(h.toolDef.executionMode).toBe("sequential");
		expect(h.toolDef.parameters).toEqual(PARAMETERS);
		expect(PARAMETERS.properties.questions.minItems).toBe(1);
		expect(PARAMETERS.properties.questions.maxItems).toBe(5);
		const item: any = PARAMETERS.properties.questions.items;
		expect(item.required).toEqual(["question", "options"]);
		expect(item.properties.options.minItems).toBe(2);
		expect(item.properties.options.maxItems).toBe(5);
		expect(item.properties.options.items.type).toBe("string");
		expect(item.properties.question.type).toBe("string");
	});
});

describe("validation bounds", () => {
	test("0 and 6 questions, 1 and 6 options", () => {
		expect(validateQuestions([])).toContain("1-5");
		expect(validateQuestions([q(), q(), q(), q(), q(), q()])).toContain("1-5");
		expect(validateQuestions([q({ options: ["A"] })])).toContain("questions[0].options must have 2-5");
		expect(validateQuestions([q({ options: ["A", "B", "C", "D", "E", "F"] })])).toContain("2-5");
		expect(validateQuestions([q()])).toBeNull();
	});
	test("empty question, duplicate options, sentinel option, bad allowOther", () => {
		expect(validateQuestions([q({ question: "" })])).toContain("questions[0].question");
		expect(validateQuestions([q({ question: "  " })])).toContain("questions[0].question");
		expect(validateQuestions([q({ options: ["A", "A"] })])).toContain("duplicate");
		expect(validateQuestions([q({ options: ["A", OTHER_LABEL] })])).toContain("Other sentinel");
		expect(validateQuestions([q({ options: ["A", ""] })])).toContain("options[1]");
		expect(validateQuestions([q({ allowOther: "yes" })])).toContain("allowOther must be a boolean");
		expect(validateQuestions([q({ extra: 1 })])).toBeNull();
	});
	test("non-array, null-item, padded sentinel/duplicate inputs return Error", () => {
		expect(validateQuestions(undefined)).toContain("Error:");
		expect(validateQuestions("x")).toContain("Error:");
		expect(validateQuestions([null])).toContain("Error:");
		expect(validateQuestions([q({ options: ["A", ` ${OTHER_LABEL} `] })])).toContain("Other sentinel");
		expect(validateQuestions([q({ options: ["A", "A "] })])).toContain("duplicate");
	});
	test("invalid via execute => isError result naming limit/index", async () => {
		const h = makeHarness();
		const r = await h.run([q({ options: ["A"] })]);
		expect(r.isError).toBe(true);
		expect(text(r)).toContain("Error:");
		expect(text(r)).toContain("questions[0].options");
		expect(r.details).toEqual({ cancelled: false, answers: [] });
		expect(h.selectCalls).toEqual([]);
	});
});

describe("single-select assembly", () => {
	test("details + text lines, custom=false", async () => {
		const h = makeHarness({ selectAnswers: ["B", "Y"] });
		const r = await h.run([
			{ question: "Pick a letter?", options: ["A", "B"] },
			{ question: "Pick?", options: ["X", "Y"], allowOther: false },
		]);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe("1. Pick a letter?: B\n2. Pick?: Y");
		expect(r.details).toEqual({
			cancelled: false,
			answers: [
				{ question: "Pick a letter?", answer: "B", custom: false },
				{ question: "Pick?", answer: "Y", custom: false },
			],
		});
		// Other offered by default on q1, absent when allowOther:false on q2
		expect(h.selectCalls[0].options).toEqual(["A", "B", OTHER_LABEL]);
		expect(h.selectCalls[1].options).toEqual(["X", "Y"]);
	});
});

describe("Other free-text", () => {
	test("custom=true, typed text wins", async () => {
		const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: ["my own"] });
		const r = await h.run([q()]);
		expect(text(r)).toBe("1. Pick?: my own");
		expect(r.details).toEqual({ cancelled: false, answers: [{ question: "Pick?", answer: "my own", custom: true }] });
		expect(h.inputCalls).toEqual([{ title: "Pick?", placeholder: "Type your own answer" }]);
	});
});

describe("cancel", () => {
	test("cancel at select keeps prior answers, non-error", async () => {
		const h = makeHarness({ selectAnswers: ["A", undefined] });
		const r = await h.run([q(), q({ question: "Second?" })]);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toContain("cancelled");
		expect(text(r)).toContain("1. Pick?: A");
		expect(r.details).toEqual({ cancelled: true, answers: [{ question: "Pick?", answer: "A", custom: false }] });
	});
	test("cancel at Other input (undefined and empty)", async () => {
		for (const ans of [undefined, "", "   "]) {
			const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: [ans] });
			const r = await h.run([q()]);
			expect(r.isError).toBeUndefined();
			expect(text(r)).toContain("cancelled");
			expect(r.details).toEqual({ cancelled: true, answers: [] });
		}
	});
});

describe("non-interactive", () => {
	test('mode "rpc" and "print" => isError UI-not-available + plain-chat fragment, no dialogs', async () => {
		for (const mode of ["rpc", "print"]) {
			const h = makeHarness({ mode, selectAnswers: ["A"] });
			const r = await h.run([q()]);
			expect(r.isError).toBe(true);
			expect(text(r).startsWith("Error: UI not available")).toBe(true);
			expect(text(r)).toContain("ask the user in plain chat");
			expect(h.selectCalls).toEqual([]);
			expect(h.inputCalls).toEqual([]);
		}
	});
});
