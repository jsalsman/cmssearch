/**
 * Screen layout that keeps dots from covering each other. Listings at one point, such as the suites of a medical
 * building, are packed side by side around it, so each can be seen and clicked. Others stay exactly where they are
 * unless their dot would overlap another.
 */

export interface LayoutPin {
  id: number;
  lat: number;
  lon: number;
  /** Outer radius of its dot in pixels, outline included. */
  radius: number;
}

export interface PinLayout {
  /** Pixel offset (x right, y down) of every listing that is not drawn at its real position. */
  offsets: Map<number, [number, number]>;
  /** Listings that would end up too far away at this zoom; each list is one numbered circle, at its first listing. */
  stacks: number[][];
}

/** Outer radius of every dot that is moved, so that they pack evenly. */
export const PACKED_RADIUS = 9.7;
const GAP = 1;
const PITCH = 2 * PACKED_RADIUS + GAP;
/** Outer radius of the numbered circles, the larger ones included. */
const STACK_RADIUS = 23;
/** How far a dot may be from its real position, except when zoomed in this far, where there is no finer view. */
const MAX_SPREAD_METERS = 90;
const UNLIMITED_ZOOM = 17;
const LATTICE_RINGS = 48;
const CELL = 2 * STACK_RADIUS + GAP;

/** Points of a hexagonal grid, nearest to the center first. */
const LATTICE: [number, number][] = (() => {
  const points: [number, number][] = [];
  for (let r = -LATTICE_RINGS; r <= LATTICE_RINGS; r++) {
    for (let q = Math.max(-LATTICE_RINGS, -r - LATTICE_RINGS); q <= Math.min(LATTICE_RINGS, LATTICE_RINGS - r); q++) {
      points.push([PITCH * (q + r / 2), (PITCH * r * Math.sqrt(3)) / 2]);
    }
  }
  const key = ([x, y]: [number, number]): number => Math.round(Math.hypot(x, y) * 100) * 10 + Math.atan2(y, x);
  return points.sort((a, b) => key(a) - key(b));
})();

interface Dot {
  x: number;
  y: number;
  radius: number;
  group: Group;
}

interface Group {
  pins: LayoutPin[];
  x: number;
  y: number;
}

/** Dots already placed, looked up by position. */
class Placed {
  private cells = new Map<string, Dot[]>();

  public add(dot: Dot): void {
    const key = `${Math.floor(dot.x / CELL)},${Math.floor(dot.y / CELL)}`;
    const cell = this.cells.get(key);
    if (cell) cell.push(dot);
    else this.cells.set(key, [dot]);
  }

  /** Dots that a circle at this position would touch. */
  public *touching(x: number, y: number, radius: number): Generator<Dot> {
    const cx = Math.floor(x / CELL);
    const cy = Math.floor(y / CELL);
    for (let i = cx - 1; i <= cx + 1; i++) {
      for (let j = cy - 1; j <= cy + 1; j++) {
        for (const dot of this.cells.get(`${i},${j}`) ?? []) {
          if (Math.hypot(dot.x - x, dot.y - y) < dot.radius + radius + GAP - 0.01) yield dot;
        }
      }
    }
  }

  public isFree(x: number, y: number, radius = PACKED_RADIUS): boolean {
    return Boolean(this.touching(x, y, radius).next().done);
  }
}

/** Offsets for `count` dots around (x, y) that touch nothing placed so far, or null if they do not fit. */
function pack(count: number, x: number, y: number, maxSpread: number, placed: Placed): [number, number][] | null {
  // Without neighbors, center the group as a whole on its point
  const compact = LATTICE.slice(0, count);
  const mx = compact.reduce((sum, p) => sum + p[0], 0) / count;
  const my = compact.reduce((sum, p) => sum + p[1], 0) / count;
  const centered = compact.map(([px, py]): [number, number] => [px - mx, py - my]);
  if (
    count <= LATTICE.length &&
    centered.every(([px, py]) => Math.hypot(px, py) <= maxSpread && placed.isFree(x + px, y + py))
  ) {
    return centered;
  }
  const found: [number, number][] = [];
  for (const [px, py] of LATTICE) {
    if (Math.hypot(px, py) > maxSpread) return null;
    if (placed.isFree(x + px, y + py)) found.push([px, py]);
    if (found.length === count) return found;
  }
  return null;
}

export function layoutPins(pins: LayoutPin[], zoom: number): PinLayout {
  const world = 512 * 2 ** zoom;
  const project = (pin: LayoutPin): { x: number; y: number } => {
    const sin = Math.sin((Math.max(-85, Math.min(85, pin.lat)) * Math.PI) / 180);
    return {
      x: ((pin.lon + 180) / 360) * world,
      y: (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * world,
    };
  };

  // In a fixed order, so that dots keep their places when the map moves
  const groups = new Map<string, Group>();
  for (const pin of [...pins].sort((a, b) => a.id - b.id)) {
    const key = `${pin.lat.toFixed(5)},${pin.lon.toFixed(5)}`; // about 1 m
    const group = groups.get(key);
    if (group) group.pins.push(pin);
    else groups.set(key, { pins: [pin], ...project(pin) });
  }

  const placed = new Placed();
  const toMove: Group[] = [];
  for (const group of groups.values()) {
    const { x, y } = group;
    const { radius } = group.pins[0];
    if (group.pins.length === 1 && placed.isFree(x, y, radius)) placed.add({ x, y, radius, group });
    else toMove.push(group);
  }
  toMove.sort((a, b) => a.pins.length - b.pins.length);

  const layout: PinLayout = { offsets: new Map(), stacks: [] };
  const stacks: Group[] = [];
  for (const group of toMove) {
    const metersPerPixel = (40_075_017 * Math.cos((group.pins[0].lat * Math.PI) / 180)) / world;
    const maxSpread = zoom >= UNLIMITED_ZOOM ? Infinity : MAX_SPREAD_METERS / metersPerPixel;
    const spots = pack(group.pins.length, group.x, group.y, maxSpread, placed);
    if (!spots) {
      stacks.push(group);
      placed.add({ x: group.x, y: group.y, radius: STACK_RADIUS, group });
      continue;
    }
    group.pins.forEach((pin, i) => {
      const x = group.x + spots[i][0];
      const y = group.y + spots[i][1];
      const own = project(pin);
      layout.offsets.set(pin.id, [x - own.x, y - own.y]);
      placed.add({ x, y, radius: PACKED_RADIUS, group });
    });
  }

  // A numbered circle takes in what it would cover, largest first
  const taken = new Set<Group>();
  for (const stack of stacks.reverse()) {
    if (taken.has(stack)) continue;
    taken.add(stack);
    const members = [...stack.pins];
    for (const { group } of placed.touching(stack.x, stack.y, STACK_RADIUS)) {
      if (taken.has(group)) continue;
      taken.add(group);
      members.push(...group.pins);
    }
    if (members.length === 1) continue; // what it overlapped is in another circle, so it has room now
    for (const pin of members) layout.offsets.delete(pin.id);
    layout.stacks.push(members.map((pin) => pin.id));
  }
  return layout;
}
