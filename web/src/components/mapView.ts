import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import type { LocationPin } from "../types";

export const OPENFREEMAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";

export interface MapBounds {
  north: number;
  south: number;
  east: number;
  west: number;
}

export interface MapViewCallbacks {
  onViewportSettled: (bounds: MapBounds, center: { lat: number; lon: number; zoom: number }) => void;
  onViewportMoved: () => void;
  onPinSelect: (locationId: number) => void;
}

const SOURCE_ID = "facilities";
const CLUSTER_LAYER = "facility-clusters";
const CLUSTER_COUNT_LAYER = "facility-cluster-count";
const POINT_LAYER = "facility-points";
const SELECTED_RING_LAYER = "facility-selected-ring";

export class MapView {
  public map: maplibregl.Map;
  private ready = false;
  private pendingPins: LocationPin[] | null = null;
  private selectedId: number | null = null;
  private hoverPopup: maplibregl.Popup;
  private debounceTimer: number | null = null;
  private programmaticMove = false;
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
      center: [initial.lon, initial.lat],
      zoom: initial.zoom,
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
        this.setPins(this.pendingPins);
        this.pendingPins = null;
      }
      this.emitSettled();
    });

    this.map.on("movestart", () => {
      if (!this.programmaticMove) {
        this.callbacks.onViewportMoved();
      }
    });

    this.map.on("moveend", () => {
      const wasProgrammatic = this.programmaticMove;
      this.programmaticMove = false;
      if (this.debounceTimer !== null) {
        window.clearTimeout(this.debounceTimer);
      }
      // Immediate fetch on programmatic jump (ZIP/search), 380ms debounce on manual pan/zoom
      const delay = wasProgrammatic ? 40 : 380;
      this.debounceTimer = window.setTimeout(() => {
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
    });

    // Cluster bubbles
    this.map.addLayer({
      id: CLUSTER_LAYER,
      type: "circle",
      source: SOURCE_ID,
      filter: ["has", "point_count"],
      paint: {
        "circle-color": [
          "step",
          ["get", "point_count"],
          "#0f766e",
          10,
          "#0d5d5d",
          40,
          "#134e4a",
        ],
        "circle-radius": [
          "step",
          ["get", "point_count"],
          18,
          10,
          23,
          40,
          29,
        ],
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
      },
    });

    // Cluster numeric labels
    this.map.addLayer({
      id: CLUSTER_COUNT_LAYER,
      type: "symbol",
      source: SOURCE_ID,
      filter: ["has", "point_count"],
      layout: {
        "text-field": ["get", "point_count_abbreviated"],
        "text-size": 12,
        "text-font": ["Noto Sans Bold"],
      },
      paint: {
        "text-color": "#ffffff",
      },
    });

    // Highlight halo around selected facility pin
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

    // Individual facility pins
    this.map.addLayer({
      id: POINT_LAYER,
      type: "circle",
      source: SOURCE_ID,
      filter: ["!", ["has", "point_count"]],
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
      if (!source || !Number.isFinite(clusterId)) return;

      try {
        const zoom = await source.getClusterExpansionZoom(clusterId);
        const [lon, lat] = feature.geometry.coordinates;
        this.programmaticMove = true;
        this.map.easeTo({
          center: [lon, lat],
          zoom: Math.min(zoom + 0.5, 16),
          duration: 450,
        });
      } catch {
        // Ignore transient cluster zoom failures
      }
    });

    // Click individual facility pin -> open detail drawer
    this.map.on("click", POINT_LAYER, (e) => {
      const feature = e.features?.[0];
      if (!feature) return;
      const id = Number(feature.properties?.id);
      if (Number.isFinite(id) && id > 0) {
        this.setSelectedId(id);
        this.callbacks.onPinSelect(id);
      }
    });

    // Hover interactions
    this.map.on("mouseenter", CLUSTER_LAYER, () => {
      this.map.getCanvas().style.cursor = "pointer";
    });
    this.map.on("mouseleave", CLUSTER_LAYER, () => {
      this.map.getCanvas().style.cursor = "";
    });

    this.map.on("mouseenter", POINT_LAYER, (e) => {
      this.map.getCanvas().style.cursor = "pointer";
      const feature = e.features?.[0];
      if (!feature || feature.geometry.type !== "Point") return;
      const [lon, lat] = feature.geometry.coordinates;
      const props = feature.properties ?? {};
      const pracCount = Number(props.practitioner_count ?? 0);
      const spec = String(props.primary_specialty ?? "");
      const subtitle = [
        spec,
        pracCount > 0 ? `${pracCount} clinician${pracCount === 1 ? "" : "s"}` : "",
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
    return {
      north: Math.min(90, b.getNorth()),
      south: Math.max(-90, b.getSouth()),
      east: Math.min(180, b.getEast()),
      west: Math.max(-180, b.getWest()),
    };
  }

  public getCenter(): { lat: number; lon: number; zoom: number } {
    const c = this.map.getCenter();
    return { lat: c.lat, lon: c.lng, zoom: this.map.getZoom() };
  }

  private emitSettled(): void {
    this.callbacks.onViewportSettled(this.getBounds(), this.getCenter());
  }

  public setPins(pins: LocationPin[]): void {
    if (!this.ready) {
      this.pendingPins = pins;
      return;
    }
    const source = this.map.getSource(SOURCE_ID) as maplibregl.GeoJSONSource | undefined;
    if (!source) return;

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

  public flyToPoint(lat: number, lon: number, zoom = 14): void {
    this.programmaticMove = true;
    this.map.flyTo({
      center: [lon, lat],
      zoom,
      duration: 650,
    });
  }

  public fitRadius(lat: number, lon: number, radiusMiles: number): void {
    const miles = radiusMiles > 0 ? radiusMiles : 20;
    const latDelta = miles / 69.0;
    const cosLat = Math.max(0.2, Math.cos((lat * Math.PI) / 180));
    const lonDelta = miles / (69.172 * cosLat);
    this.programmaticMove = true;
    this.map.fitBounds(
      [
        [lon - lonDelta, lat - latDelta],
        [lon + lonDelta, lat + latDelta],
      ],
      { padding: 48, maxZoom: 14.5, duration: 650 },
    );
  }
}
