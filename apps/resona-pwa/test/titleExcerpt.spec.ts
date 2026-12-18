import { describe, expect, it } from "vitest";
import { excerptForTitle, TITLE_EXCERPT_SEPARATOR } from "~/utils/titleExcerpt";

describe("excerptForTitle", () => {
	it("keeps a text that fits whole", () => {
		expect(excerptForTitle("  Kontrolle Knie rechts.  ", 100)).toBe("Kontrolle Knie rechts.");
	});

	it("takes start, middle and end of a long text, cut at word boundaries", () => {
		const words = Array.from({ length: 2000 }, (_, i) => `w${String(i).padStart(4, "0")}`);
		const excerpt = excerptForTitle(words.join(" "), 1000);
		expect(excerpt.length).toBeLessThanOrEqual(1000);
		const [head, middle, tail] = excerpt.split(TITLE_EXCERPT_SEPARATOR);
		expect(head!.startsWith("w0000")).toBe(true);
		expect(tail!.endsWith("w1999")).toBe(true);
		expect(middle).toMatch(/w0999|w1000/);
		const known = new Set(words);
		for (const part of [head!, middle!, tail!]) {
			expect(part.split(" ").every(token => known.has(token))).toBe(true);
		}
	});

	it("cuts hard when there are no spaces", () => {
		const excerpt = excerptForTitle("x".repeat(5000), 1000);
		expect(excerpt.length).toBeLessThanOrEqual(1000);
		expect(excerpt.split(TITLE_EXCERPT_SEPARATOR)).toHaveLength(3);
	});
});
