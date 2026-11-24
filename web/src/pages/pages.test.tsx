import { describe, expect, it } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { device, mockApi, playlist, renderApp, reply, track, user } from "@/test/utils";

const authed = { "GET /auth/me": { user } };
const emptyCommon = {
  "GET /devices": { items: [] },
  "GET /playlists": { items: [] },
  "GET /library/artists": { items: [] },
  "GET /library/albums": { items: [] },
};

describe("Login", () => {
  it("redirects anonymous users to /login, signs in and returns to `next`", async () => {
    let loggedIn = false;
    const { calls } = mockApi({
      ...emptyCommon,
      "GET /auth/me": () => (loggedIn ? { user } : reply(401, { error: { code: "unauthorized", message: "no" } })),
      "POST /auth/login": (c) => {
        if ((c.body as { password: string }).password !== "correct horse") return reply(401, { error: { code: "unauthorized", message: "Invalid credentials" } });
        loggedIn = true;
        return { user };
      },
      "GET /library/stats": { track_count: 0, total_bytes: 0, playlist_count: 0, device_count: 0, online_device_count: 0, formats: {} },
      "GET /library/recent": { uploaded: [], played: [] },
      "GET /tracks": { items: [], next_cursor: null, total: 0 },
    });
    renderApp("/library");
    expect(await screen.findByRole("heading", { name: "Sign in to LYRA" })).toBeInTheDocument();

    await userEvent.type(screen.getByLabelText("Email"), "ada@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect email or password");

    await userEvent.clear(screen.getByLabelText("Password"));
    await userEvent.type(screen.getByLabelText("Password"), "correct horse");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { name: "Library", level: 1 })).toBeInTheDocument();
    const login = calls.find((c) => c.path === "/auth/login")!;
    expect(login.headers["X-Lyra-Client"]).toBe("web");
  });

  it("signup shows a clear message when sign-up is disabled", async () => {
    mockApi({
      "GET /auth/me": reply(401, { error: { code: "unauthorized", message: "no" } }),
      "POST /auth/signup": reply(403, { error: { code: "signup_disabled", message: "Sign-up disabled" } }),
    });
    renderApp("/signup");
    await userEvent.type(await screen.findByLabelText("Name"), "Bob");
    await userEvent.type(screen.getByLabelText("Email"), "bob@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "longenough123");
    await userEvent.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByText(/Sign-up is closed/)).toBeInTheDocument();
  });
});

describe("Dashboard", () => {
  it("shows stats, devices with now playing, and recent tracks", async () => {
    mockApi({
      ...authed, ...emptyCommon,
      "GET /library/stats": { track_count: 1234, total_bytes: 52e9, playlist_count: 7, device_count: 2, online_device_count: 1, formats: { flac: 1000, mp3: 234 } },
      "GET /library/recent": { uploaded: [track(5, { title: "Fresh Upload" })], played: [{ track: track(6, { title: "Played Song" }), played_at: new Date().toISOString(), device_id: device().id }] },
      "GET /devices": { items: [device(), device({ id: "LYRA-00000000-0000-4000-8000-000000000000", name: "Kitchen", status: "offline", state: null })] },
      "GET /tracks/:id": { track: track(1, { title: "Currently Playing" }) },
    });
    renderApp("/");
    expect(await screen.findByText(/^1.234$/)).toBeInTheDocument();
    expect(screen.getByText("48.4 GB")).toBeInTheDocument();
    expect(await screen.findByText("Fresh Upload")).toBeInTheDocument();
    expect(screen.getByText("Played Song")).toBeInTheDocument();
    expect(screen.getAllByText("Living room").length).toBeGreaterThan(0);
    expect(screen.getByText("Kitchen")).toBeInTheDocument();
    expect((await screen.findAllByText("Currently Playing")).length).toBeGreaterThan(0);
    expect(screen.getByText(/2 downloads pending/)).toBeInTheDocument();
    // mini player dock for the playing device
    expect(screen.getByRole("region", { name: "Now playing on Living room" })).toBeInTheDocument();
  });
});

describe("Library", () => {
  it("lists tracks with format badges, paginates via cursor, and searches", async () => {
    const page1 = Array.from({ length: 3 }, (_, i) => track(i + 1));
    const { calls } = mockApi({
      ...authed, ...emptyCommon,
      "GET /tracks": (c) => {
        if (c.query.get("q") === "zzz") return { items: [], next_cursor: null, total: 0 };
        if (c.query.get("cursor") === "c2") return { items: [track(9, { title: "Page Two Song" })], next_cursor: null, total: 4 };
        return { items: page1, next_cursor: "c2", total: 4 };
      },
    });
    renderApp("/library");
    expect(await screen.findByText("Song 1")).toBeInTheDocument();
    expect(screen.getByText("4 tracks")).toBeInTheDocument();
    expect(screen.getAllByText("flac").length).toBeGreaterThan(0);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Page Two Song")).toBeInTheDocument();
    expect(calls.some((c) => c.path === "/tracks" && c.query.get("cursor") === "c2")).toBe(true);

    await userEvent.type(screen.getByLabelText("Search library"), "zzz");
    expect(await screen.findByText("No matching tracks")).toBeInTheDocument();
  });

  it("multi-select shows bulk actions and bulk delete calls DELETE for each", async () => {
    const { calls } = mockApi({
      ...authed, ...emptyCommon,
      "GET /tracks": { items: [track(1), track(2), track(3)], next_cursor: null, total: 3 },
      "DELETE /tracks/:id": reply(204),
    });
    renderApp("/library");
    await screen.findByText("Song 1");
    await userEvent.click(screen.getByLabelText("Select Song 1"));
    await userEvent.click(screen.getByLabelText("Select Song 2"));
    const bar = screen.getByRole("region", { name: "Selection actions" });
    expect(within(bar).getByText("2")).toBeInTheDocument();
    await userEvent.click(within(bar).getByRole("button", { name: "Delete" }));
    const dlg = await screen.findByRole("alertdialog");
    await userEvent.click(within(dlg).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByText("Song 1")).not.toBeInTheDocument());
    expect(calls.filter((c) => c.method === "DELETE").map((c) => c.path).sort()).toEqual(["/tracks/trk_1", "/tracks/trk_2"]);
    expect(screen.getByText("Song 3")).toBeInTheDocument();
  });
});

describe("Playlist detail", () => {
  it("renders tracks with drag handles and removes a track via PUT (optimistic)", async () => {
    const { calls } = mockApi({
      ...authed, ...emptyCommon,
      "GET /playlists/pl_1": { playlist: playlist() },
      "PUT /playlists/:id/tracks": (c) => {
        const ids = (c.body as { track_ids: string[] }).track_ids;
        const p = playlist();
        return { playlist: { ...p, track_ids: ids, tracks: p.tracks.filter((t) => ids.includes(t.id)), track_count: ids.length } };
      },
    });
    renderApp("/playlists/pl_1");
    expect(await screen.findByRole("heading", { name: "Road trip" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Drag to reorder" })).toHaveLength(3);
    expect(screen.getByText("3 tracks · 9 min")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "More actions for Song 2" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove from playlist" }));
    await waitFor(() => expect(screen.queryByText("Song 2")).not.toBeInTheDocument());
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.body).toEqual({ track_ids: ["trk_1", "trk_3"] });
  });

  it("rolls back the order when saving fails", async () => {
    mockApi({
      ...authed, ...emptyCommon,
      "GET /playlists/pl_1": { playlist: playlist() },
      "PUT /playlists/:id/tracks": reply(422, { error: { code: "validation_failed", message: "Unknown track" } }),
    });
    renderApp("/playlists/pl_1");
    await screen.findByText("Song 2");
    await userEvent.click(screen.getByRole("button", { name: "More actions for Song 2" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove from playlist" }));
    expect(await screen.findByText("Couldn't save the new order")).toBeInTheDocument();
    expect(screen.getByText("Song 2")).toBeInTheDocument();
  });

  it("smart playlists have no drag handles and offer refresh", async () => {
    mockApi({
      ...authed, ...emptyCommon,
      "GET /playlists/pl_1": { playlist: playlist({ smart_rules: { match: "all", rules: [{ field: "genre", op: "eq", value: "Pop" }], sort: "artist", limit: null } }) },
    });
    renderApp("/playlists/pl_1");
    expect(await screen.findByText("Smart playlist")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Drag to reorder" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });
});

describe("Device detail", () => {
  it("disables remote controls with a clear message when offline", async () => {
    const d = device({ status: "offline", last_seen_at: "2026-11-20T10:00:00.000Z" });
    mockApi({
      ...authed, ...emptyCommon,
      "GET /devices/:id": { device: d, recent_syncs: [] },
      "GET /devices/:id/commands": { items: [] },
      "GET /tracks/:id": { track: track(1) },
    });
    renderApp(`/devices/${d.id}`);
    expect(await screen.findByText(/Remote control is unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/Controls are disabled while the device is offline/)).toBeInTheDocument();
    for (const name of ["Play", "Next", "Previous"]) expect(screen.getByRole("button", { name })).toBeDisabled();
    expect(screen.getByRole("slider", { name: "Volume" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeDisabled();
  });

  it("sends commands when online and shows command history", async () => {
    const d = device();
    const { calls } = mockApi({
      ...authed, ...emptyCommon,
      "GET /devices/:id": { device: d, recent_syncs: [{ id: "s1", started_at: "2026-11-24T09:00:00.000Z", finished_at: "2026-11-24T09:01:00.000Z", result: "ok", downloaded: 3, deleted: 0, bytes: 30e6, errors: [], cursor: 42 }] },
      "GET /devices/:id/commands": { items: [{ id: "cmd_1", type: "next", payload: {}, status: "done", error: null, created_at: new Date().toISOString(), updated_at: new Date().toISOString() }] },
      "POST /devices/:id/commands": reply(201, { command: { id: "cmd_2" } }),
      "GET /tracks/:id": { track: track(1) },
    });
    renderApp(`/devices/${d.id}`);
    const pause = await screen.findByRole("button", { name: "Pause" });
    expect(pause).toBeEnabled();
    await userEvent.click(pause);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path.endsWith("/commands"))).toBe(true));
    expect(calls.find((c) => c.method === "POST")!.body).toEqual({ type: "toggle", payload: {} });
    expect(await screen.findByText("done")).toBeInTheDocument();
    expect(screen.getByText("28.6 MB")).toBeInTheDocument();
  });
});

describe("Device health warnings", () => {
  it("shows running-hot and throttled badges from the reported system block", async () => {
    const base = device();
    const d = device({ state: { ...base.state!, system: { ...base.state!.system, cpu_temp_c: 77.4, throttled: true } } });
    mockApi({
      ...authed, ...emptyCommon,
      "GET /devices/:id": { device: d, recent_syncs: [] },
      "GET /devices/:id/commands": { items: [] },
      "GET /tracks/:id": { track: track(1) },
    });
    renderApp(`/devices/${d.id}`);
    expect(await screen.findByText("Running hot")).toBeInTheDocument();
    expect(screen.getByText("Throttled")).toBeInTheDocument();
    expect(screen.getByText("77.4 °C")).toBeInTheDocument();
  });

  it("shows no warning for a cool device", async () => {
    const d = device();
    mockApi({
      ...authed, ...emptyCommon,
      "GET /devices/:id": { device: d, recent_syncs: [] },
      "GET /devices/:id/commands": { items: [] },
      "GET /tracks/:id": { track: track(1) },
    });
    renderApp(`/devices/${d.id}`);
    expect(await screen.findByText("48.2 °C")).toBeInTheDocument();
    expect(screen.queryByText("Running hot")).not.toBeInTheDocument();
  });
});

describe("Settings storage", () => {
  it("shows storage by format in real bytes when format_bytes is reported (CR-WEB-1)", async () => {
    mockApi({
      ...authed, ...emptyCommon,
      "GET /library/stats": { track_count: 4, total_bytes: 400e6, playlist_count: 0, device_count: 0, online_device_count: 0,
        formats: { mp3: 3, flac: 1 }, format_bytes: { mp3: 100e6, flac: 300e6 } },
    });
    renderApp("/settings");
    const flac = await screen.findByText(/1 track · 75%/);
    expect(flac.textContent).toMatch(/^286 MB · /);
    expect(screen.getByText(/3 tracks · 25%/)).toBeInTheDocument();
  });

  it("falls back to track-count shares without format_bytes", async () => {
    mockApi({
      ...authed, ...emptyCommon,
      "GET /library/stats": { track_count: 4, total_bytes: 400e6, playlist_count: 0, device_count: 0, online_device_count: 0, formats: { mp3: 3, flac: 1 } },
    });
    renderApp("/settings");
    expect(await screen.findByText("3 tracks · 75%")).toBeInTheDocument();
  });
});

describe("Claim device", () => {
  it("pre-fills the code from the QR deep link and claims", async () => {
    const d = device();
    const { calls } = mockApi({
      ...authed, ...emptyCommon,
      "POST /devices/claim": { device: d },
      "GET /devices/:id": { device: d, recent_syncs: [] },
      "GET /devices/:id/commands": { items: [] },
      "GET /tracks/:id": { track: track(1) },
    });
    renderApp("/devices/claim?code=abcd1234");
    const input = await screen.findByLabelText("Claim code");
    expect(input).toHaveValue("ABCD-1234");
    fireEvent.change(input, { target: { value: "wxyz98" } });
    expect(input).toHaveValue("WXYZ-98");
    fireEvent.change(input, { target: { value: "wxyz-9876" } });
    await userEvent.click(screen.getByRole("button", { name: "Link device" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/devices/claim")).toBe(true));
    expect(calls.find((c) => c.path === "/devices/claim")!.body).toEqual({ claim_code: "WXYZ9876" });
  });
});
