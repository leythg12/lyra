import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { PartUrl, Upload, Video, VideoListItem } from "@lyra/api-types";
import { device, mockApi, renderApp, reply, user } from "@/test/utils";
import { createRepeatKeyDetector } from "@/lib/keySequence";
import { UploadEngine } from "@/upload/engine";
import { createMemoryStore } from "@/upload/store";
import type { PartTransport } from "@/upload/types";
import { validateVideoFile, videoMime, videoPin, videoUploadApi } from "./api";
import { resetVideoUploadEngine } from "./engine";

afterEach(() => { videoPin.set(null); resetVideoUploadEngine(); });

const base = {
  "GET /auth/me": { user },
  "GET /devices": { items: [] },
  "GET /playlists": { items: [] },
  "GET /library/stats": { track_count: 0, total_bytes: 0, playlist_count: 0, device_count: 0, online_device_count: 0, formats: {}, format_bytes: {} },
  "GET /library/recent": { uploaded: [], played: [] },
};

function video(i: number, over: Partial<VideoListItem> = {}): VideoListItem {
  return {
    id: `vid_${i}`, title: `Clip ${i}`, filename: `clip${i}.mp4`, format: "mp4", mime: "video/mp4", size_bytes: 50e6 + i,
    sha256: "b".repeat(64), created_at: "2026-11-20T10:00:00.000Z", updated_at: "2026-11-20T10:00:00.000Z",
    sync: { devices: 1, synced: 1 }, ...over,
  };
}

const list = (items: VideoListItem[]) => ({ items, count: items.length, total_bytes: items.reduce((n, v) => n + v.size_bytes, 0), max_bytes: 4 * 1024 ** 3 });

function backspace(times: number, target: Element | Window = window) {
  const results: boolean[] = [];
  for (let i = 0; i < times; i++) results.push(fireEvent.keyDown(target, { key: "Backspace" }));
  return results; // false = default prevented
}

async function dashboard() {
  renderApp("/");
  await screen.findByRole("heading", { level: 1 });
  // the global listener is attached in an effect: wait for it, then reset the sequence
  await waitFor(() => expect(fireEvent.keyDown(window, { key: "Backspace" })).toBe(false));
  fireEvent.keyDown(window, { key: "Escape" });
}

describe("repeat-key detector", () => {
  it("needs 5 presses within 3 s; 4 presses then a pause does nothing", () => {
    let t = 0;
    const hit = vi.fn();
    const onKey = createRepeatKeyDetector(hit, { now: () => t });
    const press = () => onKey(new KeyboardEvent("keydown", { key: "Backspace", cancelable: true }));
    for (let i = 0; i < 4; i++) { press(); t += 500; }
    t += 3000; // pause: the first four fall out of the window
    press();
    expect(hit).not.toHaveBeenCalled();
    for (let i = 0; i < 3; i++) { t += 100; press(); }
    expect(hit).not.toHaveBeenCalled(); // 4 in window
    t += 100; press();
    expect(hit).toHaveBeenCalledTimes(1);
    // another key resets the sequence
    for (let i = 0; i < 4; i++) press();
    onKey(new KeyboardEvent("keydown", { key: "a" }));
    press();
    expect(hit).toHaveBeenCalledTimes(1);
    // auto-repeat (held key) does not count
    for (let i = 0; i < 10; i++) onKey(new KeyboardEvent("keydown", { key: "Backspace", repeat: true, cancelable: true }));
    expect(hit).toHaveBeenCalledTimes(1);
  });
});

describe("hidden videos section", () => {
  it("opens with Backspace x5 outside text fields; nothing advertises it", async () => {
    const { calls } = mockApi({ ...base, "GET /videos/lock": { pin_enabled: false }, "GET /videos": list([video(1)]) });
    await dashboard();
    // no nav item / link / text mentions videos before the gesture
    expect(screen.queryByText(/video/i)).toBeNull();
    expect(calls.some((c) => c.path.startsWith("/videos"))).toBe(false);

    const prevented = backspace(4);
    expect(prevented.every((r) => r === false)).toBe(true); // browser "back" can never fire
    expect(screen.queryByRole("dialog")).toBeNull();
    backspace(1);
    const dlg = await screen.findByRole("dialog", { name: "Videos" });
    expect(await within(dlg).findByText("Clip 1")).toBeInTheDocument();
    expect(within(dlg).getByText("On device")).toBeInTheDocument();
    expect(within(dlg).getByText(/1 video · 47\.7 MB stored/)).toBeInTheDocument();
    // closing returns to the page, the URL never changed
    await userEvent.click(within(dlg).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("Backspace inside an input behaves normally and never opens the section", async () => {
    mockApi({ ...base, "GET /videos/lock": { pin_enabled: false }, "GET /videos": list([]) });
    await dashboard();
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();
    const results = backspace(6, input);
    expect(results.every((r) => r === true)).toBe(true); // not prevented
    const ta = document.createElement("textarea");
    document.body.appendChild(ta);
    ta.focus();
    backspace(6, ta);
    const ce = document.createElement("div");
    ce.contentEditable = "true";
    Object.defineProperty(ce, "isContentEditable", { value: true });
    document.body.appendChild(ce);
    backspace(6, ce);
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("dialog")).toBeNull();
    input.remove(); ta.remove(); ce.remove();
  });

  it("asks for the PIN, rejects a wrong one, then sends it on every request; rename and delete", async () => {
    const items = [video(1), video(2, { title: "Beach", sync: { devices: 2, synced: 1 } })];
    const { calls } = mockApi({
      ...base,
      "GET /videos/lock": { pin_enabled: true },
      "GET /videos": (c) => (c.headers["X-Lyra-Videos-Pin"] === "2468" ? list(items) : reply(403, { error: { code: "forbidden", message: "Wrong videos PIN" } })),
      "PATCH /videos/:id": (c) => ({ video: { ...items[0], title: (c.body as { title: string }).title } }),
      "DELETE /videos/:id": reply(204),
    });
    await dashboard();
    backspace(5);
    const dlg = await screen.findByRole("dialog", { name: "Videos" });
    const pin = await within(dlg).findByLabelText("PIN");
    await userEvent.type(pin, "1111");
    await userEvent.click(within(dlg).getByRole("button", { name: "Unlock" }));
    expect(await within(dlg).findByText("Wrong PIN.")).toBeInTheDocument();
    await userEvent.type(within(dlg).getByLabelText("PIN"), "2468");
    await userEvent.click(within(dlg).getByRole("button", { name: "Unlock" }));
    expect(await within(dlg).findByText("Beach")).toBeInTheDocument();
    expect(within(dlg).getByText("Syncing 1/2")).toBeInTheDocument();

    await userEvent.click(within(dlg).getByRole("button", { name: "Rename Clip 1" }));
    const title = within(dlg).getByLabelText("Video title");
    // Backspace inside the rename field edits text and does not re-trigger anything
    await userEvent.clear(title);
    await userEvent.type(title, "Party{Backspace}{Backspace}{Backspace}{Backspace}{Backspace}Holiday");
    expect(title).toHaveValue("Holiday");
    await userEvent.click(within(dlg).getByRole("button", { name: "Save title" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    const patch = calls.find((c) => c.method === "PATCH")!;
    expect(patch.body).toEqual({ title: "Holiday" });
    expect(patch.headers["X-Lyra-Videos-Pin"]).toBe("2468");
    expect(patch.headers["X-Lyra-Client"]).toBe("web");

    await userEvent.click(within(dlg).getByRole("button", { name: "Delete Beach" }));
    const confirm = await screen.findByRole("alertdialog", { name: "Delete video?" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.path === "/videos/vid_2")).toBe(true));
  });

  it("Devices page shows a reported update (additive state.update)", async () => {
    const d = device();
    mockApi({ ...base, "GET /devices": { items: [{ ...d, state: { ...d.state!, update: { current: "0.4.0", available: "0.4.1" } } }, device({ id: "LYRA-00000000-0000-4000-8000-000000000000", name: "Kitchen" })] } });
    renderApp("/devices");
    expect(await screen.findByText("Update 0.4.1")).toBeInTheDocument();
    expect(screen.getAllByText("Living room").length).toBeGreaterThan(0);
  });
});

describe("video upload engine (generic engine, video API)", () => {
  it("validates video files", () => {
    expect(validateVideoFile({ name: "a.mp4", size: 10 })).toBeNull();
    expect(validateVideoFile({ name: "a.MKV", size: 10 })).toBeNull();
    expect(validateVideoFile({ name: "a.flac", size: 10 })).toMatch(/Unsupported/);
    expect(validateVideoFile({ name: "a.mp4", size: 5 * 1024 ** 3 })).toMatch(/larger/);
    expect(videoMime({ name: "x.mov" })).toBe("video/quicktime");
  });

  it("uploads through /videos/uploads with the PIN header, resumes recorded parts, returns the Video", async () => {
    const PART = 8 * 1024 * 1024;
    const size = PART * 2 + 10;
    const vid: Video = { ...video(9), size_bytes: size };
    const upload: Upload = {
      id: "upl_v", filename: "big.mp4", size_bytes: size, sha256: "c".repeat(64), status: "pending", part_size: PART, part_count: 3,
      uploaded_parts: [{ part_number: 1, etag: "e1", size_bytes: PART }], mode: "binding", expires_at: new Date(Date.now() + 864e5).toISOString(), created_at: "",
    };
    const { calls } = mockApi({
      "POST /videos/uploads": upload.uploaded_parts.length ? { duplicate: false, upload } : reply(201, { duplicate: false, upload }),
      "POST /videos/uploads/:id/parts": (c) => ({
        parts: (c.body as { part_numbers: number[] }).part_numbers.map((n): PartUrl => ({ part_number: n, url: `/api/v1/uploads/upl_v/parts/${n}/data?token=t`, method: "PUT", headers: {}, expires_at: new Date(Date.now() + 9e5).toISOString() })),
      }),
      "POST /videos/uploads/:id/parts/:n": reply(204),
      "POST /videos/uploads/:id/complete": { video: vid },
    });
    videoPin.set("2468");
    const puts: number[] = [];
    const transport: PartTransport = { async put(req) { puts.push(Number(/parts\/(\d+)/.exec(req.url)![1])); req.onProgress(req.body.size); return `etag-${puts.length}`; } };
    const engine = new UploadEngine<Video>({
      api: videoUploadApi, transport, store: createMemoryStore(), hasher: async () => "c".repeat(64), sleep: async () => {}, retryBaseMs: 0,
      maxFileBytes: 4 * 1024 ** 3, validate: validateVideoFile, mime: videoMime,
    });
    const [bad] = engine.add([new File([new Uint8Array(10)], "notes.txt")]);
    expect(bad.status).toBe("invalid");
    const [item] = engine.add([new File([new Uint8Array(size)], "big.mp4", { type: "video/mp4" })]);
    await act(async () => { await engine.idle(); });
    const done = engine.get(item.id)!;
    expect(done.status).toBe("done");
    expect(done.track).toEqual(vid);
    expect(puts.sort()).toEqual([2, 3]); // part 1 was already on the server
    const create = calls.find((c) => c.path === "/videos/uploads")!;
    expect(create.body).toEqual({ filename: "big.mp4", size_bytes: size, sha256: "c".repeat(64), mime: "video/mp4" });
    expect(calls.filter((c) => c.path.startsWith("/videos")).every((c) => c.headers["X-Lyra-Videos-Pin"] === "2468")).toBe(true);
    expect(calls.some((c) => c.path === "/uploads")).toBe(false); // never the music endpoints
  });
});
