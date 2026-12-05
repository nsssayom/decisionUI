import type { Box } from './types';

export type TrackEntry = { time: number; box: Box | null; confidence?: number; visible?: number };

/** The box to draw at video time `t`: blended between the answers either side of `t`, or the nearest one at the ends.
 * Holding the last answer instead made the box trail a moving target by up to one sampling interval. */
export function boxAt(track: TrackEntry[], t: number): Box | null {
  const es = [...track].sort((a, b) => a.time - b.time);
  if (!es.length) return null;
  const i = es.findIndex((e) => e.time > t);
  const prev = i === -1 ? es[es.length - 1] : es[i - 1];
  const next = i === -1 ? undefined : es[i];
  if (!prev) return next!.box;
  if (!next) return prev.box;
  if (!prev.box || !next.box) return t - prev.time <= next.time - t ? prev.box : next.box;
  const k = (t - prev.time) / (next.time - prev.time);
  const mix = (a: number, b: number) => a + (b - a) * k;
  return { left: mix(prev.box.left, next.box.left), top: mix(prev.box.top, next.box.top), right: mix(prev.box.right, next.box.right), bottom: mix(prev.box.bottom, next.box.bottom) };
}
