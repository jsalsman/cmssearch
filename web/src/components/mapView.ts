import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import type { DensityPoint, LocationPin } from "../types";
import { layoutPins, PACKED_RADIUS } from "./pinLayout";

export const OPENFREEMAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";

export interface MapBounds {
  north: number;
  south: number;
  east: number;
  west: number;
}

export interface MapViewCallbacks {
  onViewportSettled: (
    bounds: MapBounds,
    center: { lat: number; lon: number; zoom: number },
    options?: { skipRefresh?: boolean },
  ) => void;
  onViewportMoved: () => void;
  onPinSelect: (locationId: number) => void;
}

const SOURCE_ID = "facilities";
const CLUSTER_LAYER = "facility-clusters";
const CLUSTER_COUNT_LAYER = "facility-cluster-count";
const POINT_LAYER = "facility-points";
const SELECTED_RING_LAYER = "facility-selected-ring";

/** Nearby facilities are combined up to this zoom; above it each has its own dot. */
const CLUSTER_MAX_ZOOM = 13;

const DOT_OUTLINE = 2.2;
const SMALL_DOT = PACKED_RADIUS - DOT_OUTLINE;
const LARGE_DOT = 9.5;
const RING_RADIUS = 15;

/** Features that stand for several facilities: MapLibre clusters, per-tile totals in wide views, or a stack of
 * facilities too close together to fit side by side. */
const IS_GROUP: maplibregl.ExpressionSpecification = [
  "any",
  ["has", "point_count"],
  ["has", "density"],
  ["has", "stack"],
];
const GROUP_SIZE: maplibregl.ExpressionSpecification = [
  "coalesce",
  ["get", "total"],
  ["get", "density"],
  ["get", "stack"],
  ["get", "point_count"],
  1,
];

/** Hit tests read the offset back as a string, which cannot be used and is not needed. */
const DOT_OFFSET: maplibregl.ExpressionSpecification = [
  "case",
  ["==", ["typeof", ["get", "offset"]], "string"],
  ["literal", [0, 0]],
  ["array", "number", 2, ["get", "offset"]],
];

/** A circle as a map icon. Unlike circle layers, icons can be offset in pixels one by one. */
function circleIcon(radius: number, fill: string, outline: number, stroke: string): [ImageData, { pixelRatio: number }] {
  const pixelRatio = Math.max(2, Math.ceil(window.devicePixelRatio || 1));
  const size = Math.ceil(2 * (radius + outline) + 2) * pixelRatio;
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d")!;
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, radius * pixelRatio, 0, 2 * Math.PI);
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, (radius + outline / 2) * pixelRatio, 0, 2 * Math.PI);
  ctx.lineWidth = outline * pixelRatio;
  ctx.strokeStyle = stroke;
  ctx.stroke();
  return [ctx.getImageData(0, 0, size, size), { pixelRatio }];
}

function wrapLon(lon: number): number {
  let wrapped = ((lon + 180) % 360 + 360) % 360 - 180;
  // Preserve +180 when lon is an exact positive multiple of 180 (e.g. +180)
  if (wrapped === -180 && lon > 0) wrapped = 180;
  return wrapped;
}

export class MapView {
  public map: maplibregl.Map;
  private ready = false;
  private initialSettledEmitted = false;
  private pendingPins: { pins: LocationPin[]; density?: DensityPoint[] } | null = null;
  private pins: LocationPin[] | null = null;
  private offsets = new Map<number, [number, number]>();
  private layoutCamera = "";
  private selectedId: number | null = null;
  private hoverPopup: maplibregl.Popup;
  private pickerPopup: maplibregl.Popup | null = null;
  private debounceTimer: number | null = null;
  private callbacks: MapViewCallbacks;

  constructor(
    container: HTMLElement,
    initial: { lat: number; lon: number; zoom: number },
    callbacks: MapViewCallbacks,
  ) {
    this.callbacks = callbacks;

    this.map = new maplibregl.Map({
      container,
      style: OPENFREEMAP_STYLE_URL,
      center: [wrapLon(initial.lon), Math.max(-85, Math.min(85, initial.lat))],
      zoom: Math.max(3, Math.min(18, initial.zoom)),
      minZoom: 3,
      maxZoom: 18,
      attributionControl: {
        compact: false,
      },
    });

    this.map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
    this.map.addControl(
      new maplibregl.ScaleControl({ maxWidth: 110, unit: "imperial" }),
      "bottom-left",
    );

    this.hoverPopup = new maplibregl.Popup({
      closeButton: false,
      closeOnClick: false,
      offset: 14,
      className: "map-hover-popup",
    });

    this.map.on("load", () => {
      this.setupLayers();
      this.ready = true;
      if (this.pendingPins) {
        this.setPins(this.pendingPins.pins, this.pendingPins.density);
        this.pendingPins = null;
      }
      this.initialSettledEmitted = true;
      this.emitSettled();
    });

    // If base vector tiles fail to load, still allow facility search in the sidebar
    this.map.on("error", () => {
      if (!this.initialSettledEmitted) {
        this.initialSettledEmitted = true;
        this.emitSettled();
      }
    });

    this.map.on("movestart", (ev) => {
      const data = ev as { programmatic?: boolean };
      if (!data.programmatic) {
        this.callbacks.onViewportMoved();
      }
    });

    // Dots are kept apart for one view: zooming, rotating and tilting change how far apart their positions are
    this.map.on("moveend", () => {
      if (this.pins && this.camera() !== this.layoutCamera) this.drawPins(this.pins);
    });

    this.map.on("moveend", (ev) => {
      const data = ev as { programmatic?: boolean; skipRefresh?: boolean };
      if (this.debounceTimer !== null) {
        window.clearTimeout(this.debounceTimer);
        this.debounceTimer = null;
      }
      if (data.skipRefresh) {
        this.emitSettled({ skipRefresh: true });
        return;
      }
      const delay = data.programmatic ? 40 : 380;
      this.debounceTimer = window.setTimeout(() => {
        this.debounceTimer = null;
        this.emitSettled();
      }, delay);
    });
  }

  private setupLayers(): void {
    this.map.addSource(SOURCE_ID, {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
      cluster: true,
      clusterMaxZoom: CLUSTER_MAX_ZOOM,
      clusterRadius: 48,
      clusterProperties: { total: ["+", ["coalesce", ["get", "density"], ["get", "stack"], 1]] },
    });

    for (const [type, color] of [
      ["organization", "#0d6e6e"],
      ["individual", "#c25934"],
    ]) {
      this.map.addImage(`${type}-small`, ...circleIcon(SMALL_DOT, color, DOT_OUTLINE, "#ffffff"));
      this.map.addImage(`${type}-large`, ...circleIcon(LARGE_DOT, color, DOT_OUTLINE, "#ffffff"));
    }
    this.map.addImage("selected-ring", ...circleIcon(RING_RADIUS, "rgba(13, 110, 110, 0.22)", 2, "#0d6e6e"));

    this.map.addLayer({
      id: CLUSTER_LAYER,
      type: "circle",
      source: SOURCE_ID,
      filter: IS_GROUP,
      paint: {
        "circle-color": [
          "step",
          GROUP_SIZE,
          "#0f766e",
          10,
          "#0d5d5d",
          40,
          "#134e4a",
        ],
        "circle-radius": [
          "step",
          GROUP_SIZE,
          14,
          10,
          17,
          40,
          21,
          10_000,
          25,
        ],
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });

    this.map.addLayer({
      id: CLUSTER_COUNT_LAYER,
      type: "symbol",
      source: SOURCE_ID,
      filter: IS_GROUP,
      layout: {
        "text-field": [
          "case",
          [">=", GROUP_SIZE, 999_500],
          ["concat", ["to-string", ["/", ["round", ["/", GROUP_SIZE, 100_000]], 10]], "M"],
          [">=", GROUP_SIZE, 1000],
          ["concat", ["to-string", ["round", ["/", GROUP_SIZE, 1000]]], "k"],
          ["to-string", GROUP_SIZE],
        ],
        "text-size": 11,
        "text-font": ["Noto Sans Bold"],
      },
      paint: {
        "text-color": "#ffffff",
      },
    });

    this.map.addLayer({
      id: SELECTED_RING_LAYER,
      type: "symbol",
      source: SOURCE_ID,
      filter: ["==", ["get", "id"], -1],
      layout: {
        "icon-image": "selected-ring",
        "icon-size": ["case", ["has", "stack"], 1.6, 1],
        "icon-offset": DOT_OFFSET,
        "icon-allow-overlap": true,
        "icon-ignore-placement": true,
      },
    });

    this.map.addLayer({
      id: POINT_LAYER,
      type: "symbol",
      source: SOURCE_ID,
      filter: ["!", IS_GROUP],
      layout: {
        "icon-image": ["get", "icon"],
        "icon-offset": DOT_OFFSET,
        "icon-allow-overlap": true,
        "icon-ignore-placement": true,
      },
    });

    // Click cluster -> smoothly zoom into expansion level
    this.map.on("click", CLUSTER_LAYER, async (e) => {
      const features = this.map.queryRenderedFeatures(e.point, {
        layers: [CLUSTER_LAYER],
      });
      const feature = features[0];
      if (!feature || feature.geometry.type !== "Point") return;
      const clusterId = Number(feature.properties?.cluster_id);
      const source = this.map.getSource(SOURCE_ID) as maplibregl.GeoJSONSource | undefined;
      if (!source) return;

      try {
        // A lone per-tile total or a stack is not a cluster and has no expansion zoom; step in until it opens up
        const zoom = Number.isFinite(clusterId)
          ? await source.getClusterExpansionZoom(clusterId)
          : this.map.getZoom() + 2;
        const maxZoom = feature.properties?.stack ? 17 : 16;
        const [lon, lat] = feature.geometry.coordinates;
        this.map.easeTo(
          {
            center: [lon, lat],
            zoom: Math.min(zoom + 0.5, maxZoom),
            duration: 450,
          },
          { programmatic: true },
        );
      } catch {
        // Ignore transient cluster zoom failures
      }
    });

    // Click individual facility pin (or show co-located facility picker when multiple pins overlap)
    this.map.on("click", POINT_LAYER, (e) => {
      const features = this.dotsAt(e);
      if (features.length === 0) return;

      const unique = new Map<number, { name: string; spec: string; coords: [number, number] }>();
      for (const f of features) {
        if (f.geometry.type !== "Point") continue;
        const id = Number(f.properties?.id);
        if (!Number.isFinite(id) || id <= 0 || unique.has(id)) continue;
        unique.set(id, {
          name: String(f.properties?.name ?? ""),
          spec: [f.properties?.org_name, f.properties?.primary_specialty].filter(Boolean).join(" · "),
          coords: this.dotLngLat(f),
        });
      }

      if (this.pickerPopup) {
        this.pickerPopup.remove();
        this.pickerPopup = null;
      }

      if (unique.size === 1) {
        const [id] = unique.keys();
        this.setSelectedId(id);
        this.callbacks.onPinSelect(id);
        return;
      }

      if (unique.size > 1) {
        const first = unique.values().next().value;
        if (!first) return;
        const wrap = document.createElement("div");
        wrap.className = "colocated-picker";
        const heading = document.createElement("div");
        heading.className = "colocated-heading";
        heading.textContent = `${unique.size} facilities at this location`;
        wrap.appendChild(heading);

        for (const [id, item] of unique.entries()) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "colocated-item";
          const title = document.createElement("strong");
          title.textContent = item.name;
          btn.appendChild(title);
          if (item.spec) {
            const sub = document.createElement("span");
            sub.textContent = item.spec;
            btn.appendChild(sub);
          }
          btn.addEventListener("click", () => {
            if (this.pickerPopup) {
              this.pickerPopup.remove();
              this.pickerPopup = null;
            }
            this.setSelectedId(id);
            this.callbacks.onPinSelect(id);
          });
          wrap.appendChild(btn);
        }

        this.pickerPopup = new maplibregl.Popup({
          closeButton: true,
          closeOnClick: true,
          offset: 14,
          className: "map-picker-popup",
        })
          .setLngLat(first.coords)
          .setDOMContent(wrap)
          .addTo(this.map);
      }
    });

    // Hover interactions (use mousemove on POINT_LAYER so adjacent pins update tooltip immediately)
    this.map.on("mouseenter", CLUSTER_LAYER, () => {
      this.map.getCanvas().style.cursor = "pointer";
    });
    this.map.on("mouseleave", CLUSTER_LAYER, () => {
      this.map.getCanvas().style.cursor = "";
    });

    this.map.on("mousemove", POINT_LAYER, (e) => {
      const features = this.dotsAt(e);
      const feature = features[0];
      this.map.getCanvas().style.cursor = feature ? "pointer" : "";
      if (!feature) {
        this.hoverPopup.remove();
        return;
      }
      const props = feature.properties ?? {};
      const pracCount = Number(props.practitioner_count ?? 0);
      const spec = String(props.primary_specialty ?? "");
      const extraCount = features.length - 1;
      const subtitle = [
        String(props.org_name ?? ""),
        spec,
        pracCount > 0 ? `${pracCount} clinician${pracCount === 1 ? "" : "s"}` : "",
        extraCount > 0 ? `+${extraCount} co-located` : "",
      ]
        .filter(Boolean)
        .join(" · ");

      const wrap = document.createElement("div");
      wrap.className = "hover-card";
      const strong = document.createElement("strong");
      strong.textContent = String(props.name ?? "");
      wrap.appendChild(strong);
      if (subtitle) {
        const sub = document.createElement("div");
        sub.className = "hover-sub";
        sub.textContent = subtitle;
        wrap.appendChild(sub);
      }

      this.hoverPopup.setLngLat(this.dotLngLat(feature)).setDOMContent(wrap).addTo(this.map);
    });

    this.map.on("mouseleave", POINT_LAYER, () => {
      this.map.getCanvas().style.cursor = "";
      this.hoverPopup.remove();
    });
  }

  /** Where a dot is on the screen, which differs from its real position when others are too close. */
  private dotPoint(feature: maplibregl.MapGeoJSONFeature): maplibregl.Point {
    const [lon, lat] = (feature.geometry as GeoJSON.Point).coordinates;
    const [dx, dy] = this.offsets.get(Number(feature.properties?.id)) ?? [0, 0];
    const point = this.map.project([lon, lat]);
    const scale = this.iconScale(point.y);
    return point.add(new maplibregl.Point(dx * scale, dy * scale));
  }

  private dotLngLat(feature: maplibregl.MapGeoJSONFeature): [number, number] {
    const { lng, lat } = this.map.unproject(this.dotPoint(feature));
    return [lng, lat];
  }

  /** Dots under the pointer. MapLibre matches the square around an icon, which reaches into the next dot. */
  private dotsAt(e: maplibregl.MapLayerMouseEvent): maplibregl.MapGeoJSONFeature[] {
    return (e.features ?? []).filter((f) => {
      if (f.geometry.type !== "Point") return false;
      const radius = String(f.properties?.icon).endsWith("-large") ? LARGE_DOT : SMALL_DOT;
      const point = this.dotPoint(f);
      return point.dist(e.point) <= (radius + DOT_OUTLINE) * this.iconScale(point.y);
    });
  }

  public getBounds(): MapBounds {
    const b = this.map.getBounds();
    const north = Math.max(-90, Math.min(90, b.getNorth()));
    const south = Math.max(-90, Math.min(90, b.getSouth()));
    const rawEast = b.getEast();
    const rawWest = b.getWest();

    if (rawEast - rawWest >= 360) {
      return { north, south, east: 180, west: -180 };
    }
    return {
      north,
      south,
      east: wrapLon(rawEast),
      west: wrapLon(rawWest),
    };
  }

  public getCenter(): { lat: number; lon: number; zoom: number } {
    const c = this.map.getCenter().wrap();
    return { lat: c.lat, lon: c.lng, zoom: this.map.getZoom() };
  }

  public containsPoint(lat: number, lon: number): boolean {
    const b = this.getBounds();
    if (lat < b.south || lat > b.north) return false;
    const wLon = wrapLon(lon);
    if (b.west <= b.east) {
      return wLon >= b.west && wLon <= b.east;
    }
    return wLon >= b.west || wLon <= b.east;
  }

  private emitSettled(options?: { skipRefresh?: boolean }): void {
    this.callbacks.onViewportSettled(this.getBounds(), this.getCenter(), options);
  }

  /** Show individual facilities, or (when given) per-area totals in their place. */
  public setPins(pins: LocationPin[], density?: DensityPoint[]): void {
    if (!this.ready) {
      this.pendingPins = { pins, density };
      return;
    }
    const source = this.map.getSource(SOURCE_ID) as maplibregl.GeoJSONSource | undefined;
    if (!source) return;

    if (density) {
      this.pins = null;
      source.setData({
        type: "FeatureCollection",
        features: density.map((d) => ({
          type: "Feature",
          geometry: { type: "Point", coordinates: [d.lon, d.lat] },
          properties: { density: d.count },
        })),
      });
      return;
    }

    this.pins = pins;
    this.drawPins(pins);
    this.applySelectedFilter();
  }

  /** Below the zoom where dots appear, lay them out for that zoom, so that they are ready when it is reached. */
  private currentLayoutZoom(): number {
    return Math.max(CLUSTER_MAX_ZOOM + 1, this.map.getZoom());
  }

  /** What the distances between dots on the screen depend on; in a tilted view, that includes the center. */
  private camera(): string {
    const pitch = this.map.getPitch();
    const { lng, lat } = this.map.getCenter();
    const parts = [this.currentLayoutZoom(), this.map.getBearing(), pitch, ...(pitch > 0 ? [lng, lat] : [])];
    return parts.map((n) => n.toFixed(5)).join();
  }

  /** How much MapLibre enlarges icons at this height on the screen; nearer ones are larger in a tilted view. */
  private iconScale(y: number): number {
    const halfHeight = this.map.getContainer().clientHeight / 2;
    const cameraDistance = halfHeight / Math.tan((this.map.getVerticalFieldOfView() * Math.PI) / 360);
    const tilt = Math.tan((this.map.getPitch() * Math.PI) / 180);
    return Math.max(0.5, 1 + (0.5 * tilt * (y - halfHeight)) / cameraDistance);
  }

  private drawPins(pins: LocationPin[]): void {
    const source = this.map.getSource(SOURCE_ID) as maplibregl.GeoJSONSource | undefined;
    if (!source) return;
    const isLarge = (pin: LocationPin): boolean => pin.practitioner_count >= 3;
    this.layoutCamera = this.camera();
    const zoom = this.currentLayoutZoom();
    const scale = 2 ** (zoom - this.map.getZoom());
    const { offsets, stacks } = layoutPins(
      pins.map((pin) => {
        const { x, y } = this.map.project([pin.lon, pin.lat]);
        return {
          id: pin.id,
          lat: pin.lat,
          lon: pin.lon,
          x: x * scale,
          y: y * scale,
          radius: (isLarge(pin) ? LARGE_DOT : SMALL_DOT) + DOT_OUTLINE,
          scale: this.iconScale(y),
        };
      }),
      zoom,
    );
    this.offsets = offsets;
    const byId = new Map(pins.map((pin) => [pin.id, pin]));
    const stacked = new Set(stacks.flat());

    const point = (pin: LocationPin, properties: Record<string, unknown>): GeoJSON.Feature => ({
      type: "Feature",
      geometry: { type: "Point", coordinates: [pin.lon, pin.lat] },
      properties,
    });
    source.setData({
      type: "FeatureCollection",
      features: [
        ...stacks.map((ids) =>
          point(byId.get(ids[0])!, { stack: ids.length, ids: `,${ids.join(",")},`, offset: [0, 0] }),
        ),
        ...pins
          .filter((pin) => !stacked.has(pin.id))
          .map((pin) =>
            point(pin, {
              id: pin.id,
              name: pin.name,
              org_name: pin.org_name && pin.org_name !== pin.name ? pin.org_name : "",
              practitioner_count: pin.practitioner_count,
              primary_specialty: pin.primary_specialty,
              icon: `${pin.provider_type}-${isLarge(pin) && !offsets.has(pin.id) ? "large" : "small"}`,
              offset: offsets.get(pin.id) ?? [0, 0],
            }),
          ),
      ],
    });
  }

  public setSelectedId(locationId: number | null): void {
    this.selectedId = locationId;
    this.applySelectedFilter();
  }

  private applySelectedFilter(): void {
    if (!this.ready || !this.map.getLayer(SELECTED_RING_LAYER)) return;
    this.map.setFilter(SELECTED_RING_LAYER, [
      "all",
      ["!", ["has", "point_count"]],
      [
        "any",
        ["==", ["get", "id"], this.selectedId ?? -1],
        ["in", `,${this.selectedId ?? -1},`, ["coalesce", ["get", "ids"], ""]],
      ],
    ]);
  }

  public flyToPoint(lat: number, lon: number, zoom = 14, options?: { skipRefresh?: boolean }): void {
    this.map.flyTo(
      {
        center: [wrapLon(lon), Math.max(-85, Math.min(85, lat))],
        zoom,
        duration: 650,
      },
      { programmatic: true, skipRefresh: Boolean(options?.skipRefresh) },
    );
  }

  public fitRadius(lat: number, lon: number, radiusMiles: number): void {
    const miles = radiusMiles > 0 ? radiusMiles : 20;
    const latDelta = miles / 69.0;
    const cosLat = Math.max(0.2, Math.cos((lat * Math.PI) / 180));
    const lonDelta = miles / (69.172 * cosLat);
    this.map.fitBounds(
      [
        [wrapLon(lon) - lonDelta, Math.max(-85, lat - latDelta)],
        [wrapLon(lon) + lonDelta, Math.min(85, lat + latDelta)],
      ],
      { padding: 48, maxZoom: 14.5, duration: 650 },
      { programmatic: true },
    );
  }
}
