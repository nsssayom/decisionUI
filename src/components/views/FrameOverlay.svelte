<script lang="ts">
  // A box found in a video at a moment: the frame at `time`, with the box drawn on it like an image's.
  import type { Box } from '../../lib/types';
  import Overlay from './Overlay.svelte';
  let { src, time, box, label = '', faint = false }: { src: string; time: number; box: Box; label?: string; faint?: boolean } = $props();
  let frame = $state('');
  let failed = $state(false);

  $effect(() => {
    frame = '';
    failed = false;
    const v = document.createElement('video');
    v.muted = true;
    v.preload = 'auto';
    v.onloadeddata = () => (v.currentTime = Math.max(0, Math.min(time, (v.duration || time) - 0.01)));
    v.onseeked = () => {
      const c = document.createElement('canvas');
      c.width = v.videoWidth;
      c.height = v.videoHeight;
      c.getContext('2d')!.drawImage(v, 0, 0);
      frame = c.toDataURL('image/jpeg', 0.92);
    };
    v.onerror = () => (failed = true);
    v.src = src;
    return () => {
      v.onloadeddata = v.onseeked = v.onerror = null;
      v.removeAttribute('src');
      v.load();
    };
  });
</script>

{#if frame}
  <Overlay src={frame} {box} {label} {faint} />
  <p class="t">at {time.toFixed(2)} s</p>
{:else}
  <p class="t">{failed ? 'This browser cannot read the video frame' : 'Reading the frame…'}</p>
{/if}

<style>
  .t { margin: 6px 0 0; color: var(--ink-3); font-size: 13px; }
</style>
