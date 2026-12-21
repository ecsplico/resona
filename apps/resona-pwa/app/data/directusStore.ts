import { createItem, deleteItem, readItem, readItems, updateItem, uploadFiles } from "@directus/sdk";
import type { Query } from "@directus/sdk";
import type { Recording, RecordingPart, ResonaDocument, Schema, Transcript } from "~/types/directus";
import { calendarFields } from "~/data/types";
import type { DataStore } from "~/data/types";

// `listRecordings({ eventIds })` asks per this many ids, keeping each query string short.
const EVENT_ID_CHUNK = 100;

async function uploadFile(file: Blob, filename: string): Promise<string> {
	const { client } = useDirectus();
	const form = new FormData();
	// Wrap in a File so the filename survives every FormData implementation
	// (happy-dom drops the third append() argument for plain Blobs).
	form.append("file", new File([file], filename, { type: file.type }));
	const uploaded = await client.request(uploadFiles(form)) as { id: string };
	return uploaded.id;
}

// A part's audio uploaded for a row that then failed: a retry sends the same Blob
// and reuses the file instead of uploading it again (the user role cannot delete files).
const partFiles = new WeakMap<Blob, string>();

export function createDirectusStore(): DataStore {
	return {
		mode: "directus",

		async listRecordings(opts) {
			const filter: Record<string, unknown> = {};
			if (typeof opts.search === "string" && opts.search.length > 0) {
				filter.title = { _icontains: opts.search };
			}
			if (opts.since) {
				filter.date_created = { _gte: opts.since };
			}
			const { client } = useDirectus();
			if (opts.eventIds) {
				const ids = [...new Set(opts.eventIds)];
				const chunks: string[][] = [];
				for (let i = 0; i < ids.length; i += EVENT_ID_CHUNK) chunks.push(ids.slice(i, i + EVENT_ID_CHUNK));
				const pages = await Promise.all(chunks.map(chunk => client.request(readItems("recordings", {
					sort: ["-date_created"],
					limit: -1,
					filter: { ...filter, calendar_event_id: { _in: chunk } } as Query<Schema, Recording>["filter"],
				})) as Promise<Recording[]>));
				return pages.flat().sort((a, b) => (b.date_created ?? "").localeCompare(a.date_created ?? ""));
			}
			const query: Query<Schema, Recording> = {
				sort: ["-date_created"],
				limit: 100,
			};
			if (Object.keys(filter).length > 0) {
				query.filter = filter as Query<Schema, Recording>["filter"];
			}
			return await client.request(readItems("recordings", query)) as Recording[];
		},

		async getRecording(id) {
			const { client } = useDirectus();
			return await client.request(readItem("recordings", id)) as Recording;
		},

		async getTranscript(recordingId) {
			const { client } = useDirectus();
			const rows = await client.request(readItems("transcripts", {
				filter: { recording: { _eq: recordingId } },
				limit: 1,
			})) as Transcript[];
			return rows[0] ?? null;
		},

		async createRecording(input, audio, filename) {
			const { client } = useDirectus();
			if (input.id) {
				// A retry after an attempt that timed out on the phone but did land: that row,
				// not a second recording (and no second audio upload).
				const existing = await client.request(readItems("recordings", {
					filter: { id: { _eq: input.id } },
					limit: 1,
				})) as Recording[];
				if (existing[0]) return existing[0];
			}
			const fileId = audio ? await uploadFile(audio, filename) : null;
			return await client.request(createItem("recordings", {
				...(input.id ? { id: input.id } : {}),
				title: input.title,
				title_auto: input.title_auto ?? false,
				audio_file: fileId ?? undefined,
				language: input.language,
				profile: input.profile,
				source: input.source,
				status: input.status,
				duration_seconds: input.duration_seconds,
				...calendarFields(input),
			})) as Recording;
		},

		async updateRecording(id, patch) {
			const { client } = useDirectus();
			await client.request(updateItem("recordings", id, patch));
		},

		async setAdopted(id, adopted) {
			const { client } = useDirectus();
			await client.request(updateItem("recordings", id, { adopted_at: adopted ? new Date().toISOString() : null }));
		},

		// The previous file stays in directus_files: the `user` role has no delete
		// permission there (same as deleteRecording).
		async replaceAudio(id, audio, filename, durationSeconds) {
			const fileId = await uploadFile(audio, filename);
			const { client } = useDirectus();
			await client.request(updateItem("recordings", id, { audio_file: fileId, duration_seconds: durationSeconds }));
			return { audio_file: fileId, duration_seconds: durationSeconds };
		},

		async deleteRecording(id) {
			const { client } = useDirectus();
			await client.request(deleteItem("recordings", id));
		},

		async createTranscript(recordingId, input) {
			const { client } = useDirectus();
			const payload: Partial<Transcript> = { recording: recordingId, text: input.text };
			if (input.engine) payload.engine = input.engine;
			return await client.request(createItem("transcripts", payload)) as Transcript;
		},

		async updateTranscript(id, patch) {
			const { client } = useDirectus();
			await client.request(updateItem("transcripts", id, patch));
		},

		async recordCorrection(input) {
			const { client } = useDirectus();
			await client.request(createItem("transcript_corrections", input));
		},

		async audioUrl(recording) {
			return recording.audio_file ? await useDirectus().assetUrl(recording.audio_file) : null;
		},

		async listDocuments(opts) {
			const query: Query<Schema, ResonaDocument> = {
				sort: ["-date_created"],
				limit: 100,
			};
			if (typeof opts.search === "string" && opts.search.length > 0) {
				query.filter = { title: { _icontains: opts.search } } as Query<Schema, ResonaDocument>["filter"];
			}
			const { client } = useDirectus();
			return await client.request(readItems("documents", query)) as ResonaDocument[];
		},

		async getDocument(id) {
			const { client } = useDirectus();
			return await client.request(readItem("documents", id)) as ResonaDocument;
		},

		async createDocument(input, file, filename) {
			const fileId = await uploadFile(file, filename);
			const { client } = useDirectus();
			return await client.request(createItem("documents", {
				title: input.title,
				file: fileId,
				status: "pending",
			})) as ResonaDocument;
		},

		async updateDocument(id, patch) {
			const { client } = useDirectus();
			await client.request(updateItem("documents", id, patch));
		},

		async deleteDocument(id) {
			const { client } = useDirectus();
			await client.request(deleteItem("documents", id));
		},

		async listParts(recordingId) {
			const { client } = useDirectus();
			return await client.request(readItems("recording_parts", {
				filter: { recording: { _eq: recordingId } },
				sort: ["seq"],
				limit: -1,
			})) as RecordingPart[];
		},

		// `status` is sent although it is the default: the `user` policy validates it on create.
		async createPart(input, audio, filename) {
			let fileId = partFiles.get(audio);
			if (!fileId) {
				fileId = await uploadFile(audio, filename);
				partFiles.set(audio, fileId);
			}
			const { client } = useDirectus();
			const row = await client.request(createItem("recording_parts", { ...input, audio: fileId, status: "pending" })) as RecordingPart;
			partFiles.delete(audio);
			return row;
		},

		async updatePart(id, patch) {
			const { client } = useDirectus();
			await client.request(updateItem("recording_parts", id, patch));
		},

		async partAudio(part) {
			if (!part.audio) return null;
			const resp = await fetch(await useDirectus().assetUrl(part.audio));
			if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
			return await resp.blob();
		},
	};
}
