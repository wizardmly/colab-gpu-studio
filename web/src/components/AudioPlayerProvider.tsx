import { createContext, useCallback, useContext, useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react';
import { assetUrl, type GalleryAsset } from '../lib/gpu-api';

export interface AudioControls {
  stop: () => void;
  remove: (ids: Set<string>) => void;
  viewerPlaying: (video: HTMLVideoElement) => void;
}

type Track = {
  asset: GalleryAsset | null;
  playing: boolean;
  loading: boolean;
  currentTime: number;
  duration: number;
  error: string;
};
type Player = Track & {
  toggle: (asset: GalleryAsset, onError?: () => void) => void;
  seek: (time: number) => void;
  stop: () => void;
};
const idle: Track = { asset: null, playing: false, loading: false, currentTime: 0, duration: 0, error: '' };
const Context = createContext<Player>({ ...idle, toggle() {}, seek() {}, stop() {} });
export const useAudioPlayer = () => useContext(Context);

export function audioSource(asset: GalleryAsset) {
  return asset.storage_location === 'drive_only' || asset.local_cached === false || asset.local_state === 'evicted'
    ? 'Drive 流式回源' : '本地热缓存';
}

export function clock(seconds: number) {
  if (!Number.isFinite(seconds) || seconds < 0) return '--:--';
  return [Math.floor(seconds / 60), Math.floor(seconds % 60)].map(n => String(n).padStart(2, '0')).join(':');
}

export function AudioPlayerProvider({ projectId, children, ref }: {
  projectId: string;
  children: ReactNode;
  ref?: Ref<AudioControls>;
}) {
  const audio = useRef<HTMLAudioElement>(null);
  const video = useRef<HTMLVideoElement | null>(null);
  const active = useRef<{ id: string; release: () => void; fail: () => void } | null>(null);
  const [track, setTrack] = useState(idle);

  const stop = useCallback(() => {
    active.current?.release();
    active.current = null;
    setTrack(idle);
  }, []);

  useLayoutEffect(() => {
    setTrack(idle);
    return () => {
      active.current?.release();
      active.current = null;
      video.current = null;
    };
  }, [projectId]);
  useImperativeHandle(ref, () => ({
    stop,
    remove(ids) { if (active.current && ids.has(active.current.id)) stop(); },
    viewerPlaying(element) { stop(); video.current = element; },
  }), [stop]);

  function toggle(asset: GalleryAsset, onError?: () => void) {
    const el = audio.current;
    if (!el) return;
    video.current?.pause();
    video.current = null;
    if (active.current?.id === asset.id && !el.paused) {
      el.pause();
      return;
    }
    if (active.current?.id !== asset.id || el.error || track.error) {
      stop();
      setTrack({ ...idle, asset, duration: asset.duration_seconds || 0, loading: true });
      const update = (delta: Partial<Track>) => setTrack(prev => ({ ...prev, ...delta }));
      const sync = () => update({
        currentTime: el.currentTime,
        duration: Number.isFinite(el.duration) ? el.duration : asset.duration_seconds || 0,
      });
      let failed = false;
      const fail = () => {
        if (failed) return;
        failed = true;
        update({ playing: false, loading: false, error: '播放失败，请重试' });
        onError?.();
      };
      const events: Record<string, () => void> = {
        timeupdate: sync, durationchange: sync, loadedmetadata: sync, error: fail,
        playing: () => update({ playing: true, loading: false }),
        pause: () => update({ playing: false, loading: false }),
        ended: () => update({ playing: false, loading: false }),
        waiting: () => update({ loading: true }),
        canplay: () => update({ loading: false }),
      };
      Object.entries(events).forEach(([name, fn]) => el.addEventListener(name, fn));
      active.current = {
        id: asset.id, fail,
        release() {
          Object.entries(events).forEach(([name, fn]) => el.removeEventListener(name, fn));
          el.pause();
          el.removeAttribute('src');
          el.load();
        },
      };
      el.src = assetUrl(asset);
    }
    const request = active.current;
    el.play().catch(error => {
      if (active.current === request && error.name !== 'AbortError') request.fail();
    });
  }

  function seek(time: number) {
    if (!audio.current || !active.current) return;
    audio.current.currentTime = time;
    setTrack(prev => ({ ...prev, currentTime: time }));
  }
  return <Context.Provider value={{ ...track, toggle, stop, seek }}>
    <audio ref={audio} preload="none" />
    {children}
  </Context.Provider>;
}
