// Local structural types only (no pi package imports).
export const OTHER_LABEL = "Other (type your own answer)";

export type QuestionItem = { question: string; options: string[]; allowOther?: boolean };
export type QuestionAnswer = { question: string; answer: string; custom: boolean };

export const PARAMETERS = {
	type: "object",
	properties: {
		questions: {
			type: "array",
			minItems: 1,
			maxItems: 5,
			items: {
				type: "object",
				properties: {
					question: { type: "string" },
					options: { type: "array", minItems: 2, maxItems: 5, items: { type: "string" } },
					allowOther: { type: "boolean" },
				},
				required: ["question", "options"],
			},
		},
	},
	required: ["questions"],
} as const;

// Pure validation: returns an error string naming the violated limit/index, or null. Unknown fields ignored.
export function validateQuestions(questions: unknown): string | null {
	if (!Array.isArray(questions) || questions.length < 1 || questions.length > 5) {
		const got = Array.isArray(questions) ? questions.length : "non-array";
		return `Error: questions must have 1-5 items (got ${got})`;
	}
	for (let i = 0; i < questions.length; i++) {
		const q = questions[i] as Record<string, unknown> | null;
		if (!q || typeof q !== "object" || typeof q.question !== "string" || q.question.trim() === "") {
			return `Error: questions[${i}].question must be a non-empty string`;
		}
		if (!Array.isArray(q.options) || q.options.length < 2 || q.options.length > 5) {
			const got = Array.isArray(q.options) ? q.options.length : "non-array";
			return `Error: questions[${i}].options must have 2-5 items (got ${got})`;
		}
		const seen = new Set<string>();
		for (let j = 0; j < q.options.length; j++) {
			const opt = q.options[j];
			if (typeof opt !== "string" || opt.trim() === "") {
				return `Error: questions[${i}].options[${j}] must be a non-empty string`;
			}
			if (opt.trim() === OTHER_LABEL) {
				return `Error: questions[${i}].options[${j}] must not equal the Other sentinel "${OTHER_LABEL}"`;
			}
			if (seen.has(opt.trim())) {
				return `Error: questions[${i}].options has duplicate option "${opt}"`;
			}
			seen.add(opt.trim());
		}
		if (q.allowOther !== undefined && typeof q.allowOther !== "boolean") {
			return `Error: questions[${i}].allowOther must be a boolean`;
		}
	}
	return null;
}

type CtxLike = {
	mode: string;
	ui: {
		select: (title: string, options: string[]) => Promise<string | undefined>;
		input: (title: string, placeholder?: string) => Promise<string | undefined>;
	};
};
type PiLike = { registerTool: (def: any) => void };

function result(text: string, details: unknown, isError = false) {
	return { content: [{ type: "text", text }], details, ...(isError ? { isError: true } : {}) };
}

export default function questionExtension(pi: PiLike) {
	pi.registerTool({
		name: "question",
		label: "Question",
		description: "Ask the user 1-5 single-select questions in interactive TUI dialogs; each offers 2-5 options plus an optional Other free-text answer. Non-interactive modes cannot prompt.",
		parameters: PARAMETERS,
		executionMode: "sequential",
		async execute(_toolCallId: string, params: { questions: QuestionItem[] }, _signal: unknown, _onUpdate: unknown, ctx: CtxLike) {
			const err = validateQuestions(params?.questions);
			if (err) return result(err, { cancelled: false, answers: [] }, true);
			// mode is the guard: hasUI is true in RPC, where dialogs would resolve via the RPC client.
			if (ctx.mode !== "tui") {
				return result(
					"Error: UI not available (running in non-interactive mode); ask the user in plain chat instead",
					{ cancelled: false, answers: [] },
					true,
				);
			}
			const answers: QuestionAnswer[] = [];
			const lines: string[] = [];
			const cancelled = () => {
				const text = lines.length ? `cancelled by user\n${lines.join("\n")}` : "cancelled by user (no answers collected)";
				return result(text, { cancelled: true, answers });
			};
			for (const q of params.questions) {
				const options = q.allowOther === false ? [...q.options] : [...q.options, OTHER_LABEL];
				const pick = await ctx.ui.select(q.question, options);
				if (pick === undefined) return cancelled();
				if (pick === OTHER_LABEL) {
					const typed = await ctx.ui.input(q.question, "Type your own answer");
					const text = typed?.trim() ?? "";
					if (!text) return cancelled();
					answers.push({ question: q.question, answer: text, custom: true });
				} else {
					answers.push({ question: q.question, answer: pick, custom: false });
				}
				lines.push(`${answers.length}. ${q.question}: ${answers[answers.length - 1].answer}`);
			}
			return result(lines.join("\n"), { cancelled: false, answers });
		},
	});
}
