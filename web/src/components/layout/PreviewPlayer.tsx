import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { Track } from "@lyra/api-types";
import { tracksApi } from "@/api/endpoints";

/** In-browser preview playback through a single shared <audio> element (Range-capable stream). */
interface PreviewState {
  track: Track | null;
  playing: boolean;
  position: number; // seconds
  duration: number; // seconds
  error: string | null;
  loading: boolean;
}
interface PreviewApi extends PreviewState {
  play: (t: Track) => void;
  toggle: () => void;
  stop: () => void;
  seek: (s: number) => void;
  isCurrent: (id: string) => boolean;
}

const Ctx = createContext<PreviewApi | null>(null);

export function PreviewProvider({ children }: { children: ReactNode }) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [s, setS] = useState<PreviewState>({ track: null, playing: false, position: 0, duration: 0, error: null, loading: false });

  const audio = () => {
    if (!audioRef.current) {
      const a = new Audio();
      a.preload = "metadata";
      a.addEventListener("timeupdate", () => setS((p) => ({ ...p, position: a.currentTime })));
      a.addEventListener("durationchange", () => setS((p) => ({ ...p, duration: Number.isFinite(a.duration) ? a.duration : p.duration })));
      a.addEventListener("playing", () => setS((p) => ({ ...p, playing: true, loading: false, error: null })));
      a.addEventListener("pause", () => setS((p) => ({ ...p, playing: false })));
      a.addEventListener("waiting", () => setS((p) => ({ ...p, loading: true })));
      a.addEventListener("ended", () => setS((p) => ({ ...p, playing: false, position: 0 })));
      a.addEventListener("error", () => setS((p) => ({ ...p, playing: false, loading: false, error: "This track can't be previewed in your browser." })));
      audioRef.current = a;
    }
    return audioRef.current;
  };

  useEffect(() => () => { audioRef.current?.pause(); }, []);

  const currentRef = useRef<Track | null>(null);
  const play = useCallback((t: Track) => {
    const a = audio();
    if (currentRef.current?.id === t.id) { void a.play().catch(() => {}); return; }
    currentRef.current = t;
    a.src = tracksApi.streamUrl(t.id);
    void a.play().catch(() => {});
    setS({ track: t, playing: false, position: 0, duration: (t.duration_ms ?? 0) / 1000, error: null, loading: true });
  }, []);
  const toggle = useCallback(() => {
    const a = audio();
    if (a.paused) void a.play().catch(() => {}); else a.pause();
  }, []);
  const stop = useCallback(() => {
    const a = audio();
    a.pause();
    a.removeAttribute("src");
    currentRef.current = null;
    setS({ track: null, playing: false, position: 0, duration: 0, error: null, loading: false });
  }, []);
  const seek = useCallback((sec: number) => { const a = audio(); a.currentTime = sec; setS((p) => ({ ...p, position: sec })); }, []);

  const value = useMemo<PreviewApi>(() => ({ ...s, play, toggle, stop, seek, isCurrent: (id) => s.track?.id === id }), [s, play, toggle, stop, seek]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function usePreview(): PreviewApi {
  const v = useContext(Ctx);
  if (!v) throw new Error("usePreview must be used within <PreviewProvider>");
  return v;
}
