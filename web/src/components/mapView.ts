import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import type { DensityPoint, LocationPin } from "../types";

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

/** Features that stand for several facilities: MapLibre clusters, or per-tile totals in wide views. */
const IS_GROUP: maplibregl.ExpressionSpecification = ["any", ["has", "point_count"], ["has", "density"]];
const GROUP_SIZE: maplibregl.ExpressionSpecification = [
  "coalesce",
  ["get", "total"],
  ["get", "density"],
  ["get", "point_count"],
  1,
];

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
      clusterMaxZoom: 13,
      clusterRadius: 48,
      clusterProperties: { total: ["+", ["coalesce", ["get", "density"], 1]] },
    });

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
          18,
          10,
          23,
          40,
          29,
          10_000,
          34,
        ],
        "circle-stroke-width": 2.5,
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
        "text-size": 12,
        "text-font": ["Noto Sans Bold"],
      },
      paint: {
        "text-color": "#ffffff",
      },
    });

    this.map.addLayer({
      id: SELECTED_RING_LAYER,
      type: "circle",
      source: SOURCE_ID,
      filter: ["all", ["!", ["has", "point_count"]], ["==", ["get", "id"], -1]],
      paint: {
        "circle-radius": 15,
        "circle-color": "rgba(13, 110, 110, 0.22)",
        "circle-stroke-width": 2,
        "circle-stroke-color": "#0d6e6e",
      },
    });

    this.map.addLayer({
      id: POINT_LAYER,
      type: "circle",
      source: SOURCE_ID,
      filter: ["!", IS_GROUP],
      paint: {
        "circle-color": [
          "match",
          ["get", "provider_type"],
          "individual",
          "#c25934",
          "#0d6e6e",
        ],
        "circle-radius": [
          "case",
          [">=", ["get", "practitioner_count"], 3],
          9.5,
          7.5,
        ],
        "circle-stroke-width": 2.2,
        "circle-stroke-color": "#ffffff",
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
        // A lone per-tile total is not a cluster and has no expansion zoom; step in until listings load
        const zoom = Number.isFinite(clusterId)
          ? await source.getClusterExpansionZoom(clusterId)
          : this.map.getZoom() + 2;
        const [lon, lat] = feature.geometry.coordinates;
        this.map.easeTo(
          {
            center: [lon, lat],
            zoom: Math.min(zoom + 0.5, 16),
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
      const features = e.features ?? [];
      if (features.length === 0) return;

      const unique = new Map<number, { name: string; spec: string; coords: [number, number] }>();
      for (const f of features) {
        if (f.geometry.type !== "Point") continue;
        const id = Number(f.properties?.id);
        if (!Number.isFinite(id) || id <= 0 || unique.has(id)) continue;
        unique.set(id, {
          name: String(f.properties?.name ?? ""),
          spec: [f.properties?.org_name, f.properties?.primary_specialty].filter(Boolean).join(" · "),
          coords: [f.geometry.coordinates[0], f.geometry.coordinates[1]],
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
      this.map.getCanvas().style.cursor = "pointer";
      const feature = e.features?.[0];
      if (!feature || feature.geometry.type !== "Point") return;
      const [lon, lat] = feature.geometry.coordinates;
      const props = feature.properties ?? {};
      const pracCount = Number(props.practitioner_count ?? 0);
      const spec = String(props.primary_specialty ?? "");
      const extraCount = (e.features?.length ?? 1) - 1;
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

      this.hoverPopup.setLngLat([lon, lat]).setDOMContent(wrap).addTo(this.map);
    });

    this.map.on("mouseleave", POINT_LAYER, () => {
      this.map.getCanvas().style.cursor = "";
      this.hoverPopup.remove();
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

    source.setData({
      type: "FeatureCollection",
      features: pins.map((pin) => ({
        type: "Feature",
        geometry: {
          type: "Point",
          coordinates: [pin.lon, pin.lat],
        },
        properties: {
          id: pin.id,
          name: pin.name,
          org_name: pin.org_name && pin.org_name !== pin.name ? pin.org_name : "",
          provider_type: pin.provider_type,
          practitioner_count: pin.practitioner_count,
          primary_specialty: pin.primary_specialty,
          accepting_new_patients: pin.accepting_new_patients ? 1 : 0,
        },
      })),
    });
    this.applySelectedFilter();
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
      ["==", ["get", "id"], this.selectedId ?? -1],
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
