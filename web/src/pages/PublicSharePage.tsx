import { useEffect, useRef, useState } from 'react';
import { AudioLines, Download, Expand, Film, ImageIcon, Pause, Play, RotateCw } from 'lucide-react';
import styles from '../components/share.module.css';

type Media = {
  title: string;
  media_type: 'image' | 'video' | 'audio';
  mime: string;
  duration_seconds?: number;
  sample_rate?: number;
  media_url: string;
  download_url?: string;
  allow_download: boolean;
  show_prompt: boolean;
  lyrics?: string;
  prompt?: string;
  credit?: string;
};

const requestOptions = { credentials: 'omit', referrerPolicy: 'no-referrer' } as const;

function time(value: number) {
  return Math.floor(value / 60) + ':' + String(Math.floor(value % 60)).padStart(2, '0');
}

function AudioPlayer({ media, failed }: { media: Media; failed: () => void }) {
  const player = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const [position, setPosition] = useState(0);
  const [duration, setDuration] = useState(media.duration_seconds || 0);
  const [waiting, setWaiting] = useState(false);
  function toggle() {
    const el = player.current!;
    if (!el.paused) return el.pause();
    setWaiting(true);
    void el.play().catch(() => {
      setWaiting(false);
      if (el.error) failed();
    });
  }
  return <>
    <div className={styles.turntable}>
      <div className={styles.record} data-playing={playing} aria-hidden><AudioLines size={34} /></div>
    </div>
    <audio ref={player} src={media.media_url} preload="metadata"
      controlsList={media.allow_download ? undefined : 'nodownload'}
      onError={failed} onWaiting={() => setWaiting(true)}
      onCanPlay={() => setWaiting(false)} onSeeked={() => setWaiting(false)}
      onPlaying={() => { setPlaying(true); setWaiting(false); }}
      onPause={() => { setPlaying(false); setWaiting(false); }}
      onDurationChange={e => { if (Number.isFinite(e.currentTarget.duration)) setDuration(e.currentTarget.duration); }}
      onTimeUpdate={e => setPosition(e.currentTarget.currentTime)} />
    <div className={styles.player}>
      <button type="button" aria-label={playing ? '暂停' : '播放'} onClick={toggle}>
        {playing ? <Pause fill="currentColor" /> : <Play fill="currentColor" />}
      </button>
      <div>
        <input type="range" min="0" max={duration} step="0.1" value={position} disabled={!duration}
          aria-label="播放进度" aria-valuetext={time(position) + ' / ' + time(duration)}
          onChange={e => { player.current!.currentTime = Number(e.target.value); setPosition(Number(e.target.value)); }} />
        <div className={styles.timestamps}>
          <span>{time(position)}</span>{waiting && <span role="status">加载中…</span>}<span>{time(duration)}</span>
        </div>
      </div>
    </div>
    {media.credit && <a className={styles.credit} href="https://acemusic.ai" target="_blank"
      rel="noopener noreferrer">Powered by ACE Music</a>}
  </>;
}

function Artwork({ media, failed }: { media: Media; failed: () => void }) {
  const [full, setFull] = useState(false);
  useEffect(() => {
    if (!full) return;
    function close(event: KeyboardEvent) { if (event.key === 'Escape') setFull(false); }
    window.addEventListener('keydown', close);
    return () => window.removeEventListener('keydown', close);
  }, [full]);
  return <button className={styles.artwork} type="button" data-full={full} onClick={() => setFull(!full)}
    aria-label={full ? '退出全屏' : '全屏查看'}>
    <img src={media.media_url} alt={media.title} onError={failed} />
    {!full && <Expand size={20} />}
  </button>;
}

function Work({ media, onError }: { media: Media; onError: (status: number) => void }) {
  const probe = useRef<AbortController | null>(null);
  useEffect(() => () => probe.current?.abort(), []);
  // Native media events omit the HTTP status. A HEAD probe never downloads the file.
  function failed() {
    if (probe.current) return;
    probe.current = new AbortController();
    const { signal } = probe.current;
    void fetch(media.media_url, { ...requestOptions, method: 'HEAD', signal })
      .then(response => { if (!signal.aborted) onError(response.ok ? 0 : response.status); })
      .catch(() => { if (!signal.aborted) onError(0); });
  }
  const audio = media.media_type === 'audio';
  const Icon = audio ? AudioLines : media.media_type === 'image' ? ImageIcon : Film;
  const format = media.mime === 'audio/mpeg' ? 'MP3' : media.mime.split('/')[1].toUpperCase();
  return <article className={styles.work} data-audio={audio}>
    <header>
      <div>
        <div className={styles.format}>
          <Icon size={16} />{format}{audio && media.sample_rate ? ' · ' + media.sample_rate / 1000 + ' kHz' : ''}
        </div>
        <h1>{media.title}</h1>
      </div>
      {media.allow_download && media.download_url &&
        <a className="button secondary" download href={media.download_url}><Download size={16} />下载</a>}
    </header>
    {audio ? <AudioPlayer media={media} failed={failed} /> : media.media_type === 'image'
      ? <Artwork media={media} failed={failed} />
      : <video src={media.media_url} controls playsInline preload="metadata" onError={failed}
          controlsList={media.allow_download ? undefined : 'nodownload'} />}
    {audio && media.lyrics && <section className={styles.text}>
      <h2>歌词</h2><p tabIndex={0}>{media.lyrics}</p>
    </section>}
    {media.show_prompt && media.prompt && <details className={styles.text}>
      <summary>提示词</summary><p>{media.prompt}</p>
    </details>}
  </article>;
}

function problem(status: number) {
  if (status === 404) return '分享链接不存在或已失效';
  if (status === 429) return '访问过于频繁，请稍后重试';
  if (status === 503) return '云端资源繁忙，请稍后重试';
  return '作品暂时无法加载，请检查网络或稍后重试';
}

export function PublicSharePage({ token }: { token: string }) {
  const [media, setMedia] = useState<Media>();
  const [error, setError] = useState<number>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setMedia(undefined);
    setError(undefined);
    async function load() {
      const response = await fetch('/api/public/shares/' + token, { ...requestOptions, signal });
      if (!response.ok) { if (!signal.aborted) setError(response.status); return; }
      const { data } = await response.json();
      if (!signal.aborted) {
        document.title = data.title;
        setMedia(data);
      }
    }
    void load().catch(() => { if (!signal.aborted) setError(0); });
    return () => controller.abort();
  }, [token, attempt]);

  return <main className={styles.page}>
    {error !== undefined ? <section className={styles.problem} role="alert">
      <h1>{problem(error)}</h1>
      {error !== 404 && <button className="button secondary" onClick={() => setAttempt(attempt + 1)}><RotateCw size={16} />重试</button>}
    </section> : media ? <Work media={media} onError={setError} /> : <p role="status">正在加载作品…</p>}
  </main>;
}
