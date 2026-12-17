import { Download, X } from 'lucide-react';
import { assetUrl } from '../lib/gpu-api';
import { audioSource, useAudioPlayer } from './AudioPlayerProvider';
import { AudioPlayButton, AudioProgress } from './AudioTrackCard';
import ui from './MiniAudioPlayer.module.css';

export function MiniAudioPlayer() {
  const { asset, stop, error, loading } = useAudioPlayer();
  if (!asset) return null;
  return <section aria-label="音乐播放器" className={ui.player}>
    <AudioPlayButton className={ui.play} asset={asset} />
    <strong title={asset.filename}>{asset.filename || asset.id}</strong>
    <small role="status">{error || (loading ? '加载中…' : audioSource(asset))}</small>
    <AudioProgress asset={asset} />
    <a className={ui.credit} href="https://acemusic.ai" target="_blank" rel="noopener noreferrer">Powered by ACE Music</a>
    <a className={ui.download} href={assetUrl(asset)} download={asset.filename || asset.id} aria-label="下载歌曲"><Download size={18} /></a>
    <button className={ui.close} type="button" onClick={stop} aria-label="关闭播放器"><X size={18} /></button>
  </section>;
}
