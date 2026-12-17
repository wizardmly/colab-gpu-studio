import { Download, Music, Pause, Play, RotateCcw } from 'lucide-react';
import { assetUrl, type GalleryAsset } from '../lib/gpu-api';
import { audioSource, clock, useAudioPlayer } from './AudioPlayerProvider';
import ui from './AudioTrackCard.module.css';

type Props = { asset: GalleryAsset; onError?: () => void };
export function AudioPlayButton({ asset, className, onError }: Props & { className?: string }) {
  const player = useAudioPlayer();
  const playing = player.asset?.id === asset.id && (player.playing || player.loading);
  const Icon = playing ? Pause : Play;
  return <button className={className} type="button" aria-label={`${playing ? '暂停' : '播放'} ${asset.filename || asset.id}`}
    onClick={() => player.toggle(asset, onError)}>
    <Icon size={17} fill="currentColor" aria-hidden />
  </button>;
}

export function AudioProgress({ asset, stacked = false }: Props & { stacked?: boolean }) {
  const player = useAudioPlayer();
  const active = player.asset?.id === asset.id;
  const duration = (active && player.duration) || asset.duration_seconds || 0;
  const current = active ? player.currentTime : 0;
  return <div className={ui.progress} data-stacked={stacked || undefined}>
    <input type="range" aria-label="播放进度" min={0} max={duration || 1} step={0.1}
      value={current} disabled={!active || !duration} onChange={e => player.seek(e.target.valueAsNumber)} />
    {stacked ? (
      <div className={ui.times}>
        <span>{clock(current)}</span>
        <span>{duration ? clock(duration) : '--:--'}</span>
      </div>
    ) : (
      <span>{clock(current)} / {duration ? clock(duration) : '--:--'}</span>
    )}
  </div>;
}

export function AudioTrackCard({ asset, onOpen, onReuse, onError, selecting, showDownload = true }: Props & {
  onOpen?: () => void;
  selecting?: boolean;
  onReuse?: () => void;
  showDownload?: boolean;
}) {
  const active = useAudioPlayer().asset?.id === asset.id;
  const type = asset.mime.split('/')[1]?.replace(/^x-/, '').replace('mpeg', 'mp3').toUpperCase();
  const hasTools = Boolean(onOpen || onReuse || showDownload);
  return <section className={ui.track} data-active={active} aria-label={asset.filename || '音频'}>
    <div className={ui.head}>
      <AudioPlayButton className={ui.play} asset={asset} onError={onError} />
      <div>
        <strong title={asset.filename}>{asset.filename || asset.id}</strong>
        <div className={ui.badges}>
          <small>{type}{asset.sample_rate ? ` · ${asset.sample_rate / 1000} kHz` : ''}</small>
          <small>{audioSource(asset)}</small>
        </div>
      </div>
    </div>
    <AudioProgress asset={asset} stacked />
    {hasTools && <div className={ui.tools}>
      {onOpen && <button type="button" onClick={onOpen}><Music size={14} />{selecting ? '勾选' : '详情'}</button>}
      {onReuse && <button type="button" onClick={onReuse}><RotateCcw size={14} />同风格再创作</button>}
      {showDownload && <a href={assetUrl(asset)} download={asset.filename || asset.id} aria-label={`下载 ${type}`}><Download size={16} /></a>}
    </div>}
    <a className={ui.credit} href="https://acemusic.ai" target="_blank" rel="noopener noreferrer">Powered by ACE Music</a>
  </section>;
}
