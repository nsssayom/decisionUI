import { describe, expect, it } from 'vitest';
import { boxAt } from './track';

const b = (left: number, top = 0.4) => ({ left, top, right: left + 0.1, bottom: top + 0.2 });

describe('boxAt', () => {
  const track = [{ time: 1, box: b(0.2) }, { time: 0, box: b(0) }, { time: 2, box: null }];
  it('blends between the answers either side of the moment', () => {
    expect(boxAt(track, 0.5)!.left).toBeCloseTo(0.1);
    expect(boxAt(track, 0.5)!.top).toBeCloseTo(0.4);
  });
  it('uses the nearest answer at the ends and next to a missing box', () => {
    expect(boxAt(track, -1)).toEqual(b(0));
    expect(boxAt(track, 1.4)).toEqual(b(0.2));
    expect(boxAt(track, 1.6)).toBeNull();
    expect(boxAt(track, 9)).toBeNull();
    expect(boxAt([], 1)).toBeNull();
  });
});
