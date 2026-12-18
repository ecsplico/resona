/**
 * The part of a transcript a title model reads. A text within `maxChars` goes whole;
 * a longer one as three excerpts (start ½, middle ¼, end ¼ of the budget), joined by
 * `TITLE_EXCERPT_SEPARATOR`, so the model sees what the whole dictation is about and
 * not only how it begins. Each excerpt is cut at a word boundary when one is near.
 * Port: `worker/src/resona_project_worker/title_job.py` (`excerpt_for_title`).
 */
export const TITLE_EXCERPT_SEPARATOR = "\n\n[…]\n\n";

function cutEnd(s: string): string {
	const cut = s.search(/\s\S*$/);
	return (cut > s.length / 2 ? s.slice(0, cut) : s).trim();
}

function cutStart(s: string): string {
	const cut = s.search(/\s/);
	return (cut >= 0 && cut < s.length / 2 ? s.slice(cut) : s).trim();
}

export function excerptForTitle(text: string, maxChars: number): string {
	const trimmed = text.trim();
	if (trimmed.length <= maxChars) return trimmed;
	const budget = maxChars - 2 * TITLE_EXCERPT_SEPARATOR.length;
	const headChars = Math.floor(budget / 2);
	const middleChars = Math.floor(budget / 4);
	const tailChars = budget - headChars - middleChars;
	const middleStart = Math.floor((trimmed.length - middleChars) / 2);
	const head = cutEnd(trimmed.slice(0, headChars));
	const middle = cutEnd(cutStart(trimmed.slice(middleStart, middleStart + middleChars)));
	const tail = cutStart(trimmed.slice(trimmed.length - tailChars));
	return [head, middle, tail].join(TITLE_EXCERPT_SEPARATOR);
}
