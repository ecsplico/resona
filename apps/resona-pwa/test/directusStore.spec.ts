import { describe, it, expect, vi, beforeEach } from "vitest";
import { mockNuxtImport } from "@nuxt/test-utils/runtime";
import { createDirectusStore } from "~/data/directusStore";

const state = vi.hoisted(() => ({
	request: vi.fn(),
	uploadFiles: vi.fn((data: unknown) => ({ kind: "upload", data })),
	createItem: vi.fn((collection: string, payload: unknown) => ({ kind: "create", collection, payload })),
	readItems: vi.fn((collection: string, query: unknown) => ({ kind: "readItems", collection, query })),
}));

mockNuxtImport("useDirectus", () => () => ({
	client: { request: state.request },
	assetUrl: (id: string) => `http://d/assets/${id}`,
}));

vi.mock("@directus/sdk", () => ({
	uploadFiles: (data: unknown) => state.uploadFiles(data),
	createItem: (collection: string, payload: unknown) => state.createItem(collection, payload),
	readItems: (collection: string, query: unknown) => state.readItems(collection, query),
	readItem: (collection: string, id: string) => ({ kind: "readItem", collection, id }),
	updateItem: (collection: string, id: string, patch: unknown) => ({ kind: "update", collection, id, patch }),
	deleteItem: (collection: string, id: string) => ({ kind: "delete", collection, id }),
}));

const input = {
	title: "Visite",
	language: "de",
	profile: "default",
	source: "batch" as const,
	status: "pending" as const,
	duration_seconds: 42,
};

describe("createDirectusStore", () => {
	beforeEach(() => {
		vi.clearAllMocks();
	});

	it("lists recordings sorted, limited and filtered", async () => {
		state.request.mockResolvedValueOnce([{ id: "r1" }]);
		const rows = await createDirectusStore().listRecordings({ search: "abc", since: "2026-01-01" });
		expect(rows).toEqual([{ id: "r1" }]);
		expect(state.readItems).toHaveBeenCalledWith("recordings", {
			sort: ["-date_created"],
			limit: 100,
			filter: { title: { _icontains: "abc" }, date_created: { _gte: "2026-01-01" } },
		});
	});

	it("lists recordings without a filter when no opts given", async () => {
		state.request.mockResolvedValueOnce([]);
		await createDirectusStore().listRecordings({});
		expect(state.readItems).toHaveBeenCalledWith("recordings", { sort: ["-date_created"], limit: 100 });
	});

	it("lists every recording of the given calendar events, 100 ids per request", async () => {
		const ids = Array.from({ length: 101 }, (_, i) => `e${i}`);
		state.request
			.mockResolvedValueOnce([{ id: "r1", date_created: "2026-01-01T00:00:00Z" }])
			.mockResolvedValueOnce([{ id: "r2", date_created: "2026-02-01T00:00:00Z" }]);
		const rows = await createDirectusStore().listRecordings({ eventIds: [...ids, "e0"] });
		expect(rows.map(r => r.id)).toEqual(["r2", "r1"]);
		expect(state.readItems).toHaveBeenCalledTimes(2);
		expect(state.readItems).toHaveBeenNthCalledWith(1, "recordings", {
			sort: ["-date_created"],
			limit: -1,
			filter: { calendar_event_id: { _in: ids.slice(0, 100) } },
		});
		expect(state.readItems).toHaveBeenNthCalledWith(2, "recordings", {
			sort: ["-date_created"],
			limit: -1,
			filter: { calendar_event_id: { _in: ["e100"] } },
		});
	});

	it("asks nothing for an empty event id list", async () => {
		expect(await createDirectusStore().listRecordings({ eventIds: [] })).toEqual([]);
		expect(state.request).not.toHaveBeenCalled();
	});

	it("createRecording uploads the blob then creates with audio_file", async () => {
		state.request.mockResolvedValueOnce({ id: "file-1" }).mockResolvedValueOnce({ id: "rec-1" });
		const created = await createDirectusStore().createRecording(input, new Blob(["a"]), "Visite.webm");
		expect(created).toEqual({ id: "rec-1" });
		const fd = state.uploadFiles.mock.calls[0]![0] as FormData;
		expect((fd.get("file") as File).name).toBe("Visite.webm");
		expect(state.createItem).toHaveBeenCalledWith("recordings", { ...input, title_auto: false, audio_file: "file-1" });
	});

	it("createRecording with a null blob skips the upload", async () => {
		state.request.mockResolvedValueOnce({ id: "rec-2" });
		await createDirectusStore().createRecording({ ...input, source: "live", status: "done" }, null, "x.webm");
		expect(state.uploadFiles).not.toHaveBeenCalled();
		const payload = state.createItem.mock.calls[0]![1] as Record<string, unknown>;
		expect(payload.audio_file).toBeUndefined();
		expect(payload.source).toBe("live");
	});

	it("getTranscript returns null when none exists", async () => {
		state.request.mockResolvedValueOnce([]);
		expect(await createDirectusStore().getTranscript("rec-1")).toBeNull();
		expect(state.readItems).toHaveBeenCalledWith("transcripts", { filter: { recording: { _eq: "rec-1" } }, limit: 1 });
	});

	it("replaceAudio uploads the new file then patches audio_file and duration_seconds", async () => {
		state.request.mockResolvedValueOnce({ id: "file-2" }).mockResolvedValueOnce(undefined);
		const res = await createDirectusStore().replaceAudio("rec-1", new Blob(["wav"], { type: "audio/wav" }), "Visite.wav", 48.5);
		expect(res).toEqual({ audio_file: "file-2", duration_seconds: 48.5 });
		const fd = state.uploadFiles.mock.calls[0]![0] as FormData;
		expect((fd.get("file") as File).name).toBe("Visite.wav");
		expect((fd.get("file") as File).type).toBe("audio/wav");
		expect(state.request).toHaveBeenLastCalledWith({
			kind: "update",
			collection: "recordings",
			id: "rec-1",
			patch: { audio_file: "file-2", duration_seconds: 48.5 },
		});
		// The old file stays: the user role has no directus_files delete permission.
		expect(state.request).toHaveBeenCalledTimes(2);
	});

	it("createDocument uploads then creates with status pending", async () => {
		state.request.mockResolvedValueOnce({ id: "file-9" }).mockResolvedValueOnce({ id: "doc-1" });
		const doc = await createDirectusStore().createDocument({ title: "Brief" }, new Blob(["pdf"]), "brief.pdf");
		expect(doc).toEqual({ id: "doc-1" });
		const fd = state.uploadFiles.mock.calls[0]![0] as FormData;
		expect((fd.get("file") as File).name).toBe("brief.pdf");
		expect(state.createItem).toHaveBeenCalledWith("documents", { title: "Brief", file: "file-9", status: "pending" });
	});

	it("createPart retried after a failed create reuses the uploaded file", async () => {
		const audio = new Blob(["webm"], { type: "audio/webm" });
		const part = { id: "p1", recording: "r1", seq: 1, language: "de", profile: "default", anchor_offset: null, anchor_text_sha: null };
		const store = createDirectusStore();
		state.request.mockResolvedValueOnce({ id: "file-7" }).mockRejectedValueOnce(new Error("offline"));
		await expect(store.createPart(part, audio, "x-nachdiktat.webm")).rejects.toThrow("offline");
		state.request.mockResolvedValueOnce({ id: "p1" });
		expect(await store.createPart(part, audio, "x-nachdiktat.webm")).toEqual({ id: "p1" });
		expect(state.uploadFiles).toHaveBeenCalledTimes(1);
		expect(state.createItem).toHaveBeenLastCalledWith("recording_parts", { ...part, audio: "file-7", status: "pending" });
		// A failed upload is not remembered: the next attempt uploads.
		state.request.mockRejectedValueOnce(new Error("offline"));
		const other = new Blob(["webm2"]);
		await expect(store.createPart(part, other, "y.webm")).rejects.toThrow("offline");
		state.request.mockResolvedValueOnce({ id: "file-8" }).mockResolvedValueOnce({ id: "p1" });
		await store.createPart(part, other, "y.webm");
		expect(state.uploadFiles).toHaveBeenCalledTimes(3);
	});

	it("audioUrl returns null without a file", async () => {
		const store = createDirectusStore();
		expect(await store.audioUrl({ id: "r", title: "", language: "de", profile: "p", status: "done", source: "batch" })).toBeNull();
		expect(await store.audioUrl({ id: "r", title: "", language: "de", profile: "p", status: "done", source: "batch", audio_file: "f1" })).toBe("http://d/assets/f1");
	});
});
