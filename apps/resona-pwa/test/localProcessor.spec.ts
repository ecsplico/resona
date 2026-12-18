import { describe, it, expect, vi, beforeEach } from "vitest";
import { mockNuxtImport } from "@nuxt/test-utils/runtime";
import { HubError } from "~/composables/useHub";
import { runLocalCycle } from "~/data/localProcessor";

type Row = Record<string, unknown> & { id: string; status: string; date_created: string };

const db = vi.hoisted(() => ({
	recordings: new Map<string, Record<string, unknown>>(),
	documents: new Map<string, Record<string, unknown>>(),
	files: new Map<string, Blob>(),
	transcripts: new Map<string, Record<string, unknown>>(),
	// Transcript rows by id, for re-processing ("Nachbearbeiten") as hub text jobs.
	texts: new Map<string, Record<string, unknown>>(),
	parts: new Map<string, Record<string, unknown>>(),
}));

vi.mock("~/data/localStore", () => ({
	listByStatus: vi.fn(async (collection: "recordings" | "documents", status: string) =>
		[...db[collection].values()]
			.filter(r => r.status === status)
			.sort((a, b) => String(a.date_created).localeCompare(String(b.date_created)))
			.map(r => ({ ...r }))),
	readFile: vi.fn(async (id: string) => db.files.get(id) ?? null),
	patchRecordingInternal: vi.fn(async (id: string, patch: Record<string, unknown>) => {
		db.recordings.set(id, { ...db.recordings.get(id), ...patch });
	}),
	// Same guard as the real one: only while the row still has `title_auto`.
	replaceAutoTitle: vi.fn(async (id: string, title: string, { final = true }: { final?: boolean } = {}) => {
		const row = db.recordings.get(id);
		if (row?.title_auto !== true) return false;
		db.recordings.set(id, { ...row, title, title_auto: !final });
		return true;
	}),
	patchDocumentInternal: vi.fn(async (id: string, patch: Record<string, unknown>) => {
		db.documents.set(id, { ...db.documents.get(id), ...patch });
	}),
	upsertTranscript: vi.fn(async (recordingId: string, t: Record<string, unknown>) => {
		const supersededJob = (db.transcripts.get(recordingId)?.postprocess_job_id as number | undefined) ?? null;
		db.transcripts.set(recordingId, { recording: recordingId, ...t });
		return { supersededJob };
	}),
	listTranscriptsByPostprocess: vi.fn(async (status: string) =>
		[...db.texts.values()].filter(t => t.postprocess_status === status).map(t => ({ ...t }))),
	patchTranscriptInternal: vi.fn(async (id: string, patch: Record<string, unknown>) => {
		db.texts.set(id, { ...db.texts.get(id), ...patch });
	}),
	listPartsByStatus: vi.fn(async (status: string) =>
		[...db.parts.values()].filter(p => p.status === status).map(p => ({ ...p }))),
	// Like the real one: finished parts whose audio is already in the recording's file.
	listReleasableParts: vi.fn(async () =>
		[...db.parts.values()].filter(p => p.audio != null && p.offset_seconds != null
			&& ["done", "applied", "discarded"].includes(p.status as string)).map(p => ({ ...p }))),
	patchPartInternal: vi.fn(async (id: string, patch: Record<string, unknown>) => {
		if (db.parts.has(id)) db.parts.set(id, { ...db.parts.get(id), ...patch });
	}),
	releasePartAudio: vi.fn(async (id: string) => {
		const row = db.parts.get(id)!;
		db.files.delete(row.audio as string);
		db.parts.set(id, { ...row, audio: null });
	}),
}));

const hub = vi.hoisted(() => ({
	hasToken: vi.fn(() => true),
	upload: vi.fn(async (_blob: Blob, _name: string) => "up-1"),
	createJob: vi.fn(async (_body: Record<string, unknown>, _key: string) => 42),
	getJob: vi.fn(),
	getResult: vi.fn(),
	deleteJob: vi.fn(async (_id: number) => {}),
}));

mockNuxtImport("useHub", () => () => hub);

function recording(id: string, extra: Partial<Row> = {}): Row {
	const row: Row = {
		id,
		title: id,
		audio_file: `f-${id}`,
		language: "de",
		profile: "medical",
		status: "pending",
		source: "batch",
		hub_job_id: null,
		date_created: `2026-01-01T00:00:${id.padStart(2, "0")}Z`,
		...extra,
	};
	db.recordings.set(id, row);
	return row;
}

function doc(id: string, extra: Partial<Row> = {}): Row {
	const row: Row = {
		id,
		title: id,
		file: `f-${id}`,
		status: "pending",
		hub_job_id: null,
		date_created: `2026-01-01T00:00:${id.padStart(2, "0")}Z`,
		...extra,
	};
	db.documents.set(id, row);
	return row;
}

const RESULT = {
	markdown: "# Hallo",
	raw_text: "Hallo",
	raw_markdown: "Hallo",
	language: "de",
	segments: [{ start: 0, end: 1, text: "Hallo" }],
	pages: [{ n: 1 }],
	warnings: [],
	structured: { a: 1 },
	provenance: null,
};

function job(status: string, extra: Record<string, unknown> = {}) {
	return { status, error: null, candidate: null, queue_reason: null, ...extra };
}

describe("runLocalCycle", () => {
	beforeEach(() => {
		vi.clearAllMocks();
		db.recordings.clear();
		db.documents.clear();
		db.files.clear();
		db.transcripts.clear();
		db.parts.clear();
		hub.hasToken.mockReturnValue(true);
		hub.upload.mockResolvedValue("up-1");
		hub.createJob.mockResolvedValue(42);
		hub.deleteJob.mockResolvedValue(undefined);
	});

	it("transcribes a re-dictation part: the text stays on the part, no transcript, audio released once appended", async () => {
		db.parts.set("p1", { id: "p1", recording: "rec-1", seq: 1, status: "pending", audio: "f-p1", language: "de", profile: "medical", offset_seconds: null, hub_job_id: null, hub_job_key: null });
		db.files.set("f-p1", new Blob(["a"], { type: "audio/webm" }));
		await runLocalCycle();
		expect(hub.upload).toHaveBeenCalledWith(expect.any(Blob), "part-p1.webm");
		expect(hub.createJob).toHaveBeenCalledWith({ kind: "audio", upload_id: "up-1", language: "de", profile: "medical" }, expect.stringMatching(/^local:recording_parts:p1:/));
		expect(db.parts.get("p1")).toMatchObject({ status: "transcribing", hub_job_id: 42 });

		hub.getJob.mockResolvedValueOnce(job("completed"));
		hub.getResult.mockResolvedValueOnce(RESULT);
		await runLocalCycle();
		expect(db.parts.get("p1")).toMatchObject({ status: "done", text: "# Hallo", hub_job_id: null, hub_job_key: null, error_message: null });
		expect(db.transcripts.size).toBe(0);
		expect(hub.deleteJob).toHaveBeenCalledWith(42);
		// Not appended to the recording's file yet: the part's audio stays.
		expect(db.files.has("f-p1")).toBe(true);

		db.parts.set("p1", { ...db.parts.get("p1"), status: "applied", offset_seconds: 10 });
		await runLocalCycle();
		expect(db.files.has("f-p1")).toBe(false);
		expect(db.parts.get("p1")!.audio).toBeNull();
	});

	it("does nothing without a hub token", async () => {
		hub.hasToken.mockReturnValue(false);
		recording("1");
		db.files.set("f-1", new Blob(["a"]));
		await runLocalCycle();
		expect(hub.upload).not.toHaveBeenCalled();
		expect(hub.createJob).not.toHaveBeenCalled();
		expect(db.recordings.get("1")!.status).toBe("pending");
	});

	it("submits a pending recording and marks it transcribing with the job id", async () => {
		recording("1");
		db.files.set("f-1", new File(["audio"], "talk.webm", { type: "audio/webm" }));
		await runLocalCycle();
		expect(hub.upload).toHaveBeenCalledWith(expect.any(Blob), "talk.webm");
		const [body, key] = hub.createJob.mock.calls[0]!;
		expect(body).toEqual({ kind: "audio", upload_id: "up-1", language: "de", profile: "medical" });
		expect(key).toMatch(/^local:recordings:1:.+/);
		expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 42, error_message: null });
	});

	it("uses a fallback upload name when the stored blob has none", async () => {
		recording("1");
		db.files.set("f-1", new Blob(["audio"]));
		await runLocalCycle();
		expect(hub.upload).toHaveBeenCalledWith(expect.any(Blob), "1.webm");
	});

	it("uses a fresh idempotency key per submit", async () => {
		recording("1");
		recording("2");
		db.files.set("f-1", new Blob(["a"]));
		db.files.set("f-2", new Blob(["b"]));
		await runLocalCycle();
		const keys = hub.createJob.mock.calls.map(c => c[1]);
		expect(keys[0]).not.toBe(keys[1]);
	});

	it("persists the idempotency key on the row before creating the job", async () => {
		recording("1");
		db.files.set("f-1", new Blob(["a"]));
		const seen: unknown[] = [];
		hub.createJob.mockImplementation(async (_body, key) => {
			seen.push(db.recordings.get("1")!.hub_job_key === key);
			throw new HubError(0, "timeout", "timeout");
		});
		await runLocalCycle();
		expect(seen).toEqual([true]);
		expect(db.recordings.get("1")).toMatchObject({ status: "pending", hub_job_id: null });
		expect(db.recordings.get("1")!.hub_job_key).toMatch(/^local:recordings:1:.+/);
	});

	it("resubmits with the row's existing idempotency key", async () => {
		recording("1", { hub_job_key: "local:recordings:1:first" });
		db.files.set("f-1", new Blob(["a"]));
		await runLocalCycle();
		expect(hub.createJob.mock.calls[0]![1]).toBe("local:recordings:1:first");
		expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 42, hub_job_key: "local:recordings:1:first" });
	});

	it("clears the idempotency key when a submit fails", async () => {
		recording("1", { hub_job_key: "local:recordings:1:first" });
		db.files.set("f-1", new Blob(["a"]));
		hub.createJob.mockRejectedValue(new HubError(400, "bad_request", "bad"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", hub_job_id: null, hub_job_key: null });
	});

	it("sends only kind and upload_id for documents", async () => {
		doc("1");
		db.files.set("f-1", new Blob(["%PDF"]));
		await runLocalCycle();
		expect(hub.upload).toHaveBeenCalledWith(expect.any(Blob), "1.bin");
		const [body, key] = hub.createJob.mock.calls[0]!;
		expect(body).toEqual({ kind: "document", upload_id: "up-1" });
		expect(key).toMatch(/^local:documents:1:.+/);
		expect(db.documents.get("1")).toMatchObject({ status: "processing", hub_job_id: 42 });
	});

	it("marks a row whose file is missing as error 'Datei fehlt'", async () => {
		recording("1");
		await runLocalCycle();
		expect(hub.upload).not.toHaveBeenCalled();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "Datei fehlt" });
	});

	it("writes the transcript from the result markdown, marks done and deletes the hub job", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("completed", { candidate: { engine: "whisper", model: "large" } }));
		hub.getResult.mockResolvedValue(RESULT);
		await runLocalCycle();
		expect(hub.getJob).toHaveBeenCalledWith(7);
		expect(db.transcripts.get("1")).toMatchObject({
			text: "# Hallo",
			segments: RESULT.segments,
			structured: RESULT.structured,
			engine: "whisper",
		});
		expect(db.recordings.get("1")).toMatchObject({ status: "done", hub_job_id: null });
		expect(hub.deleteJob).toHaveBeenCalledWith(7);
	});

	it("deletes the text job still running on the transcript a re-transcription replaced", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		db.transcripts.set("1", { recording: "1", text: "alt", postprocess_status: "processing", postprocess_job_id: 55 });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue(RESULT);
		await runLocalCycle();
		expect(db.transcripts.get("1")).toMatchObject({ text: "# Hallo" });
		expect(hub.deleteJob).toHaveBeenCalledWith(7);
		expect(hub.deleteJob).toHaveBeenCalledWith(55);
	});

	it("replaces a flagged placeholder title from the transcript and clears the flag", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7, title: "Aufnahme 10.11.2026 09:05", title_auto: true });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue({ ...RESULT, markdown: "Patient wach und orientiert. Weitere Details folgen." });
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "done", title: "Patient wach und orientiert", title_auto: false });
	});

	it("titles a flagged recording with the hub title model over the whole transcript", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7, title: "Aufnahme 10.11.2026 09:05", title_auto: true });
		hub.getJob.mockResolvedValue(job("completed"));
		const markdown = "Kontrolle nach Knie-OP rechts. Wunde reizlos. Neu: Schwellung am linken Sprunggelenk.";
		hub.getResult
			.mockResolvedValueOnce({ ...RESULT, markdown })
			.mockResolvedValueOnce({ structured: { title: { title: "Knie-OP Kontrolle, Schwellung Sprunggelenk" } } });
		// While the model job runs (the app could close now): rule title, still flagged, row done.
		let during: Record<string, unknown> | undefined;
		hub.createJob.mockImplementationOnce(async () => {
			during = { ...db.recordings.get("1"), transcriptionJobDeleted: hub.deleteJob.mock.calls.some(([id]) => id === 7) };
			return { job_id: 8, status: "pending" };
		});
		await runLocalCycle();
		expect(during).toMatchObject({ status: "done", title: "Kontrolle nach Knie-OP rechts", title_auto: true, transcriptionJobDeleted: true });
		const titleJob = hub.createJob.mock.calls.find(([body]) => body.profile === "title-de");
		expect(titleJob?.[0]).toMatchObject({ kind: "text", profile: "title-de", language: "de" });
		expect(db.recordings.get("1")).toMatchObject({ status: "done", title: "Knie-OP Kontrolle, Schwellung Sprunggelenk", title_auto: false });
	});

	it("keeps a rename made while the job completes", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7, title: "Aufnahme 10.11.2026 09:05", title_auto: true });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockImplementationOnce(async () => {
			db.recordings.set("1", { ...db.recordings.get("1"), title: "Umbenannt", title_auto: false });
			return { ...RESULT, markdown: "Patient wach und orientiert." };
		});
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "done", title: "Umbenannt", title_auto: false });
	});

	it("keeps the placeholder when the transcript has no usable words", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7, title: "Aufnahme 10.11.2026 09:05", title_auto: true });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue({ ...RESULT, markdown: "äh ähm ja." });
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "done", title: "Aufnahme 10.11.2026 09:05", title_auto: true });
	});

	it("leaves the title of an unflagged recording untouched", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7, title: "Mein Titel", title_auto: false });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue({ ...RESULT, markdown: "Patient wach und orientiert." });
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "done", title: "Mein Titel", title_auto: false });
	});

	it("stores markdown and pages on a completed document", async () => {
		doc("1", { status: "processing", hub_job_id: 8 });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue(RESULT);
		await runLocalCycle();
		expect(db.documents.get("1")).toMatchObject({ status: "done", hub_job_id: null, markdown: "# Hallo", pages: RESULT.pages });
		expect(db.transcripts.size).toBe(0);
	});

	it("ignores deleteJob errors after completing", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockResolvedValue(RESULT);
		hub.deleteJob.mockRejectedValue(new HubError(500, "http_500", "boom"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "done", hub_job_id: null });
	});

	it("maps a failed job to its error message", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("failed", { error: { code: "engine_down", message: "Engine weg" } }));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "Verarbeitung fehlgeschlagen: Engine weg" });
	});

	it("falls back to the job status for a cancelled job without error", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("cancelled"));
		await runLocalCycle();
		expect(db.recordings.get("1")!.error_message).toBe("Verarbeitung fehlgeschlagen: cancelled");
	});

	it("maps a 404 job to 'Hub-Job nicht gefunden'", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockRejectedValue(new HubError(404, "not_found", "nope"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "Hub-Job nicht gefunden" });
	});

	it("maps an expired result (410) to 'Ergebnis auf dem Hub abgelaufen'", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockRejectedValue(new HubError(410, "gone", "expired"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "Ergebnis auf dem Hub abgelaufen" });
		expect(db.transcripts.size).toBe(0);
	});

	it("leaves rows unchanged on network (status 0) errors", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		recording("2");
		db.files.set("f-2", new Blob(["a"]));
		hub.getJob.mockRejectedValue(new HubError(0, "network", "offline"));
		hub.upload.mockRejectedValue(new HubError(0, "network", "offline"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 7 });
		expect(db.recordings.get("2")).toMatchObject({ status: "pending", hub_job_id: null });
	});

	it("leaves rows unchanged on transient hub errors (429/502/503/504)", async () => {
		for (const status of [429, 502, 503, 504]) {
			db.recordings.clear();
			recording("1", { status: "transcribing", hub_job_id: 7 });
			recording("2");
			db.files.set("f-2", new Blob(["a"]));
			hub.getJob.mockRejectedValue(new HubError(status, `http_${status}`, "busy"));
			hub.upload.mockRejectedValue(new HubError(status, `http_${status}`, "busy"));
			await runLocalCycle();
			expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 7 });
			expect(db.recordings.get("2")).toMatchObject({ status: "pending", hub_job_id: null });
		}
	});

	it("marks a row error with the message on a non-transient getJob error", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockRejectedValue(new HubError(500, "http_500", "boom"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "boom", hub_job_id: null });
	});

	it("marks a row error with the message on a non-transient getResult error", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("completed"));
		hub.getResult.mockRejectedValue(new HubError(500, "http_500", "boom"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "boom", hub_job_id: null });
	});

	it("stores a non-transient submit error message without prefix", async () => {
		recording("1");
		db.files.set("f-1", new Blob(["a"]));
		hub.upload.mockRejectedValue(new HubError(413, "too_large", "Datei zu groß"));
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "error", error_message: "Datei zu groß" });
	});

	it("keeps pending/processing jobs unchanged", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		hub.getJob.mockResolvedValue(job("processing"));
		await runLocalCycle();
		expect(hub.getResult).not.toHaveBeenCalled();
		expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 7 });
	});

	it("resets an active row without a job id back to pending", async () => {
		doc("1", { status: "processing", hub_job_id: null });
		db.files.set("f-1", new Blob(["%PDF"]));
		hub.upload.mockRejectedValue(new HubError(0, "network", "offline"));
		await runLocalCycle();
		expect(hub.getJob).not.toHaveBeenCalled();
		expect(db.documents.get("1")!.status).toBe("pending");
	});

	it("isolates per-row failures", async () => {
		recording("1", { status: "transcribing", hub_job_id: 7 });
		recording("2", { status: "transcribing", hub_job_id: 8 });
		hub.getJob.mockImplementation(async (id: number) => {
			if (id === 7) throw new Error("boom");
			return job("failed", { error: { code: "x", message: "kaputt" } });
		});
		await runLocalCycle();
		expect(db.recordings.get("1")).toMatchObject({ status: "transcribing", hub_job_id: 7 });
		expect(db.recordings.get("2")!.error_message).toBe("Verarbeitung fehlgeschlagen: kaputt");
	});

	it("submits at most 5 pending rows per collection per cycle, oldest first", async () => {
		for (let i = 1; i <= 7; i++) {
			recording(String(i));
			db.files.set(`f-${i}`, new Blob([String(i)]));
		}
		await runLocalCycle();
		expect(hub.createJob).toHaveBeenCalledTimes(5);
		const submitted = hub.createJob.mock.calls.map(c => String(c[1]).split(":")[2]);
		expect(submitted).toEqual(["1", "2", "3", "4", "5"]);
		expect(db.recordings.get("6")!.status).toBe("pending");
		expect(db.recordings.get("7")!.status).toBe("pending");
	});
});

describe("runLocalCycle: re-processing a transcript (text job)", () => {
	const RAW = "Kapitel Befund Absatz Patient wach";

	function text(extra: Record<string, unknown> = {}) {
		const row = {
			id: "t-1",
			recording: "rec-1",
			text: RAW,
			raw_text: null,
			applied_profile: null,
			postprocess_status: "pending",
			postprocess_profile: "transcript-markdown-de",
			postprocess_job_id: null,
			postprocess_job_key: null,
			postprocess_queue_reason: null,
			date_created: "2026-01-01T00:00:00Z",
			...extra,
		};
		db.texts.set(row.id, row);
		return row;
	}

	beforeEach(() => {
		vi.clearAllMocks();
		db.recordings.clear();
		db.documents.clear();
		db.texts.clear();
		hub.hasToken.mockReturnValue(true);
		hub.upload.mockResolvedValue("up-1");
		hub.createJob.mockResolvedValue(42);
		hub.deleteJob.mockResolvedValue(undefined);
	});

	it("round trip: uploads the raw text, polls, writes markdown and keeps the raw transcript", async () => {
		text();
		hub.getJob.mockResolvedValueOnce(job("pending", { queue_reason: "no_capable_worker" }));
		await runLocalCycle(); // submit
		const [file, name] = hub.upload.mock.calls[0]!;
		expect(name).toBe("transcript.md");
		expect(await (file as Blob).text()).toBe(RAW);
		const [body, key] = hub.createJob.mock.calls[0]!;
		expect(body).toEqual({ kind: "text", upload_id: "up-1", profile: "transcript-markdown-de" });
		expect(key).toMatch(/^local:transcripts:t-1:.+/);
		expect(db.texts.get("t-1")).toMatchObject({ postprocess_status: "processing", postprocess_job_id: 42, postprocess_job_key: key });

		await runLocalCycle(); // waiting: the queue reason reaches the row
		expect(db.texts.get("t-1")).toMatchObject({ postprocess_status: "processing", postprocess_queue_reason: "no_capable_worker" });

		hub.getJob.mockResolvedValueOnce(job("completed"));
		hub.getResult.mockResolvedValueOnce({ ...RESULT, markdown: "## Befund\n\nPatient wach" });
		await runLocalCycle(); // completed
		expect(db.texts.get("t-1")).toMatchObject({
			text: "## Befund\n\nPatient wach",
			raw_text: RAW,
			applied_profile: "transcript-markdown-de",
			processed_text: "## Befund\n\nPatient wach",
			postprocess_status: "done",
			postprocess_queue_reason: null,
			postprocess_job_id: null,
			postprocess_job_key: null,
		});
		expect(hub.deleteJob).toHaveBeenCalledWith(42);
	});

	it("re-runs on raw_text, not on the processed text", async () => {
		text({ text: "## Befund\n\nPatient wach", raw_text: RAW, applied_profile: "transcript-markdown-de", postprocess_profile: "transcript-polish-de" });
		await runLocalCycle();
		expect(await (hub.upload.mock.calls[0]![0] as Blob).text()).toBe(RAW);
		expect(hub.createJob.mock.calls[0]![0]).toMatchObject({ profile: "transcript-polish-de" });
	});

	it("sends the request's instructions with the text job and clears them with the run", async () => {
		text({ postprocess_instructions: "Abkürzungen ausschreiben." });
		await runLocalCycle();
		expect(hub.createJob.mock.calls[0]![0]).toEqual({
			kind: "text", upload_id: "up-1", profile: "transcript-markdown-de", instructions: "Abkürzungen ausschreiben.",
		});
		hub.getJob.mockResolvedValueOnce(job("completed"));
		hub.getResult.mockResolvedValueOnce({ ...RESULT, markdown: "## Befund" });
		await runLocalCycle();
		expect(db.texts.get("t-1")).toMatchObject({ postprocess_status: "done", postprocess_instructions: null });
	});

	it("maps profile_required and policy_denied at submit to German messages", async () => {
		text();
		hub.createJob.mockRejectedValueOnce(new HubError(403, "policy_denied", "cloud stage not allowed"));
		await runLocalCycle();
		expect(db.texts.get("t-1")).toMatchObject({
			postprocess_status: "error",
			postprocess_error: "Von der Richtlinie der Organisation abgelehnt: cloud stage not allowed",
			postprocess_job_key: null,
			text: RAW,
		});

		text();
		hub.createJob.mockRejectedValueOnce(new HubError(422, "profile_required", "text jobs need a postprocess profile name"));
		await runLocalCycle();
		expect(db.texts.get("t-1")!.postprocess_error).toBe("Kein Nachbearbeitungsprofil gewählt.");
	});

	it("does not submit without a profile", async () => {
		text({ postprocess_profile: null });
		await runLocalCycle();
		expect(hub.createJob).not.toHaveBeenCalled();
		expect(db.texts.get("t-1")).toMatchObject({ postprocess_status: "error", postprocess_error: "Kein Nachbearbeitungsprofil gewählt." });
	});

	it("maps a job denied by policy while running", async () => {
		text({ postprocess_status: "processing", postprocess_job_id: 7 });
		hub.getJob.mockResolvedValueOnce(job("failed", { error: { code: "policy_denied", message: "endpoint not assigned" } }));
		await runLocalCycle();
		expect(db.texts.get("t-1")).toMatchObject({
			postprocess_status: "error",
			postprocess_error: "Von der Richtlinie der Organisation abgelehnt: endpoint not assigned",
			text: RAW,
		});
	});

	it("leaves the request queued while the hub is unreachable", async () => {
		text();
		hub.upload.mockRejectedValueOnce(new HubError(0, "network", "offline"));
		await runLocalCycle();
		expect(db.texts.get("t-1")).toMatchObject({ postprocess_status: "pending", postprocess_job_id: null });
		expect(db.texts.get("t-1")!.postprocess_error).toBeNull();
	});

	it("a request repeated while a job runs deletes that job and submits under a fresh key", async () => {
		text({ postprocess_job_id: 7, postprocess_job_key: "local:transcripts:t-1:old", postprocess_error: "alt", postprocess_queue_reason: "no_capable_worker" });
		await runLocalCycle();
		expect(hub.deleteJob).toHaveBeenCalledWith(7);
		const [, key] = hub.createJob.mock.calls[0]!;
		expect(key).not.toBe("local:transcripts:t-1:old");
		expect(db.texts.get("t-1")).toMatchObject({
			postprocess_status: "processing",
			postprocess_job_id: 42,
			postprocess_job_key: key,
			postprocess_error: null,
			postprocess_queue_reason: null,
		});
	});
});
