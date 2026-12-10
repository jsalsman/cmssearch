import "./style.css";
import { fetchBbox, fetchMeta, fetchNameSearch, setApiReleaseVersion } from "./api";
import { FacilityDrawer } from "./components/facilityDrawer";
import { MapView, type MapBounds } from "./components/mapView";
import {
  ReferenceDataStore,
  type PlanSuggestion,
  type SpecialtySuggestion,
} from "./data/reference";
import { DEFAULT_STATE, readStateFromUrl, writeStateToUrl } from "./state/urlState";
import type { AppFilterState, LocationPin, SearchMatch, ZctaEntry } from "./types";

async function bootstrap(): Promise<void> {
  const refData = new ReferenceDataStore();
  const state: AppFilterState = readStateFromUrl();

  // DOM references
  const mapEl = document.getElementById("map") as HTMLElement;
  const searchAreaBtn = document.getElementById("search-area-btn") as HTMLButtonElement;
  const copyLinkBtn = document.getElementById("copy-link-btn") as HTMLButtonElement;
  const toggleSidebarBtn = document.getElementById("toggle-sidebar-btn") as HTMLButtonElement;
  const sidebarEl = document.getElementById("sidebar") as HTMLElement;

  const zipInput = document.getElementById("zip-input") as HTMLInputElement;
  const zipClearBtn = document.getElementById("zip-clear-btn") as HTMLButtonElement;
  const zipDropdown = document.getElementById("zip-dropdown") as HTMLElement;
  const radiusSelect = document.getElementById("radius-select") as HTMLSelectElement;

  const specInput = document.getElementById("specialty-input") as HTMLInputElement;
  const specClearBtn = document.getElementById("specialty-clear-btn") as HTMLButtonElement;
  const specDropdown = document.getElementById("specialty-dropdown") as HTMLElement;
  const specChipRow = document.getElementById("specialty-chip-row") as HTMLElement;

  const planInput = document.getElementById("plan-input") as HTMLInputElement;
  const planClearBtn = document.getElementById("plan-clear-btn") as HTMLButtonElement;
  const planDropdown = document.getElementById("plan-dropdown") as HTMLElement;
  const planChipRow = document.getElementById("plan-chip-row") as HTMLElement;

  const nameInput = document.getElementById("name-search-input") as HTMLInputElement;
  const nameDropdown = document.getElementById("name-search-results") as HTMLElement;

  const segButtons = Array.from(
    document.querySelectorAll<HTMLButtonElement>(".seg-btn[data-provider-type]"),
  );
  const acceptingCheckbox = document.getElementById("accepting-checkbox") as HTMLInputElement;
  const resetFiltersBtn = document.getElementById("reset-filters-btn") as HTMLButtonElement;
  const resultsSummaryEl = document.getElementById("results-summary") as HTMLElement;
  const resultsListEl = document.getElementById("results-list") as HTMLElement;
  const truncatedBannerEl = document.getElementById("truncated-banner") as HTMLElement;
  const truncatedCountEl = document.getElementById("truncated-count") as HTMLElement;
  const metaReleaseEl = document.getElementById("meta-release") as HTMLElement;

  let currentBounds: MapBounds | null = null;
  let bboxAbort: AbortController | null = null;
  let nameAbort: AbortController | null = null;
  let nameDebounce: number | null = null;
  let latestPins: LocationPin[] = [];

  // Load static reference bundles (zcta.json, specialties.json, plans.json) & active CMS release meta in parallel
  const [, metaResult] = await Promise.all([
    refData.loadAll(),
    fetchMeta().catch(() => null),
  ]);

  if (metaResult && metaResult.release_date && metaResult.release_date !== "unseeded") {
    setApiReleaseVersion(metaResult.release_date);
    metaReleaseEl.textContent = `CMS NPD Release: ${metaResult.release_date}`;
  } else {
    metaReleaseEl.textContent = "CMS NPD Release: local preview";
  }

  // Hydrate initial ZIP origin if URL passed ?zip= without olat/olon
  if (state.zip && (state.originLat === null || state.originLon === null)) {
    const zMatch = refData.zctaByZip.get(state.zip);
    if (zMatch) {
      state.originLat = zMatch.lat;
      state.originLon = zMatch.lon;
      state.lat = zMatch.lat;
      state.lon = zMatch.lon;
    }
  }

  const drawer = new FacilityDrawer(() => {
    state.selectedLocationId = null;
    mapView.setSelectedId(null);
    highlightResultCard(null);
    writeStateToUrl(state, currentBounds ?? undefined);
  });

  const mapView = new MapView(
    mapEl,
    { lat: state.lat, lon: state.lon, zoom: state.zoom },
    {
      onViewportMoved: () => {
        searchAreaBtn.classList.add("dirty");
      },
      onViewportSettled: (bounds, center) => {
        currentBounds = bounds;
        state.lat = center.lat;
        state.lon = center.lon;
        state.zoom = center.zoom;
        searchAreaBtn.classList.remove("dirty");
        void refreshBbox();
      },
      onPinSelect: (locationId) => {
        selectLocation(locationId);
      },
    },
  );

  function selectLocation(locationId: number): void {
    state.selectedLocationId = locationId;
    mapView.setSelectedId(locationId);
    highlightResultCard(locationId);
    writeStateToUrl(state, currentBounds ?? undefined);
    void drawer.open(locationId);
  }

  function highlightResultCard(locationId: number | null): void {
    for (const card of resultsListEl.querySelectorAll<HTMLElement>(".result-card")) {
      const cardId = Number(card.dataset.id);
      card.classList.toggle("selected", locationId !== null && cardId === locationId);
    }
  }

  function syncControlsFromState(): void {
    if (state.zip) {
      const entry = refData.zctaByZip.get(state.zip);
      zipInput.value = entry ? `${entry.zip} — ${entry.city}, ${entry.state}` : state.zip;
      zipClearBtn.classList.remove("hidden");
    } else {
      zipInput.value = "";
      zipClearBtn.classList.add("hidden");
    }
    radiusSelect.value = String(state.radiusMiles);

    specInput.value = state.specialtyLabel;
    specClearBtn.classList.toggle("hidden", state.specialtyIds.length === 0 && !specInput.value);
    renderChip(
      specChipRow,
      state.specialtyIds.length > 0
        ? state.specialtyLabel || `${state.specialtyIds.length} specialties`
        : "",
      () => {
        state.specialtyIds = [];
        state.specialtyLabel = "";
        syncControlsFromState();
        void refreshBbox();
      },
    );

    planInput.value = state.planLabel;
    planClearBtn.classList.toggle("hidden", state.networkIds.length === 0 && !planInput.value);
    renderChip(
      planChipRow,
      state.networkIds.length > 0
        ? state.planLabel || `${state.networkIds.length} network(s)`
        : "",
      () => {
        state.networkIds = [];
        state.planLabel = "";
        syncControlsFromState();
        void refreshBbox();
      },
    );

    for (const btn of segButtons) {
      const active = btn.dataset.providerType === state.providerType;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", String(active));
    }
    acceptingCheckbox.checked = state.acceptingOnly;

    const hasAnyFilter =
      state.specialtyIds.length > 0 ||
      state.networkIds.length > 0 ||
      state.providerType !== "all" ||
      state.acceptingOnly ||
      Boolean(state.zip);
    resetFiltersBtn.classList.toggle("hidden", !hasAnyFilter);
  }

  async function refreshBbox(): Promise<void> {
    if (!currentBounds) return;
    if (bboxAbort) {
      bboxAbort.abort();
    }
    bboxAbort = new AbortController();

    writeStateToUrl(state, currentBounds);
    resultsSummaryEl.textContent = "Searching map area...";

    try {
      const resp = await fetchBbox(
        {
          ...currentBounds,
          specialtyIds: state.specialtyIds,
          networkIds: state.networkIds,
          providerType: state.providerType,
          acceptingNewPatients: state.acceptingOnly,
          originLat: state.originLat,
          originLon: state.originLon,
          radiusMiles: state.radiusMiles,
        },
        bboxAbort.signal,
      );

      latestPins = resp.pins;
      mapView.setPins(resp.pins);
      renderResultsList(resp.pins);

      if (resp.release_date && resp.release_date !== "unseeded") {
        metaReleaseEl.textContent = `CMS NPD Release: ${resp.release_date}`;
      }

      const unit = resp.count === 1 ? "facility" : "facilities";
      resultsSummaryEl.textContent = `${resp.count} ${unit} in view`;
      truncatedBannerEl.classList.toggle("hidden", !resp.truncated);
      truncatedCountEl.textContent = String(resp.limit);
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      resultsSummaryEl.textContent = "Unable to load facilities in this area.";
    }
  }

  function renderResultsList(pins: LocationPin[]): void {
    resultsListEl.innerHTML = "";
    if (pins.length === 0) {
      resultsListEl.innerHTML = `
        <li class="empty-results">
          <strong>No matching facilities in this map view.</strong>
          <p>Try zooming out, jumping to another ZIP code, or clearing specialty / insurance filters.</p>
        </li>
      `;
      return;
    }

    const frag = document.createDocumentFragment();
    for (const pin of pins) {
      const li = document.createElement("li");
      li.className = `result-card${pin.id === state.selectedLocationId ? " selected" : ""}`;
      li.dataset.id = String(pin.id);
      li.tabIndex = 0;

      const addressLine = [pin.address, [pin.city, pin.state].filter(Boolean).join(", ")]
        .filter(Boolean)
        .join(" · ");
      const distBadge =
        pin.distance_miles !== undefined
          ? `<span class="distance-badge">${pin.distance_miles.toFixed(1)} mi</span>`
          : "";
      const pracLabel =
        pin.practitioner_count > 0
          ? `${pin.practitioner_count} clinician${pin.practitioner_count === 1 ? "" : "s"}`
          : "Facility";

      li.innerHTML = `
        <div class="result-top">
          <span class="result-name">${escapeHtml(pin.name)}</span>
          ${distBadge}
        </div>
        <div class="result-spec">${escapeHtml(pin.primary_specialty || (pin.provider_type === "individual" ? "Individual Practice" : "Healthcare Facility"))}</div>
        <div class="result-addr">${escapeHtml(addressLine)}</div>
        <div class="result-footer">
          <span class="result-meta">${escapeHtml(pracLabel)}</span>
          ${
            pin.accepting_new_patients
              ? '<span class="mini-accept">Accepting new patients</span>'
              : ""
          }
        </div>
      `;

      const activate = () => {
        mapView.flyToPoint(pin.lat, pin.lon, Math.max(mapView.getCenter().zoom, 13.5));
        selectLocation(pin.id);
      };
      li.addEventListener("click", activate);
      li.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate();
        }
      });
      frag.appendChild(li);
    }
    resultsListEl.appendChild(frag);
  }

  // --- ZIP / City Autocomplete ---
  function renderZipDropdown(entries: ZctaEntry[]): void {
    zipDropdown.innerHTML = "";
    if (entries.length === 0) {
      zipDropdown.classList.add("hidden");
      return;
    }
    for (const item of entries) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dropdown-item";
      btn.setAttribute("role", "option");
      btn.innerHTML = `
        <span class="dd-title">${escapeHtml(item.zip)} — ${escapeHtml(item.city)}, ${escapeHtml(item.state)}</span>
      `;
      btn.addEventListener("mousedown", (e) => {
        e.preventDefault();
        state.zip = item.zip;
        state.originLat = item.lat;
        state.originLon = item.lon;
        zipDropdown.classList.add("hidden");
        syncControlsFromState();
        mapView.fitRadius(item.lat, item.lon, state.radiusMiles);
      });
      zipDropdown.appendChild(btn);
    }
    zipDropdown.classList.remove("hidden");
  }

  zipInput.addEventListener("input", () => {
    zipClearBtn.classList.toggle("hidden", !zipInput.value);
    renderZipDropdown(refData.searchZcta(zipInput.value));
  });
  zipInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const hits = refData.searchZcta(zipInput.value, 1);
      if (hits[0]) {
        e.preventDefault();
        state.zip = hits[0].zip;
        state.originLat = hits[0].lat;
        state.originLon = hits[0].lon;
        zipDropdown.classList.add("hidden");
        syncControlsFromState();
        mapView.fitRadius(hits[0].lat, hits[0].lon, state.radiusMiles);
      }
    }
  });
  zipInput.addEventListener("blur", () => {
    window.setTimeout(() => zipDropdown.classList.add("hidden"), 150);
  });
  zipClearBtn.addEventListener("click", () => {
    state.zip = "";
    state.originLat = null;
    state.originLon = null;
    syncControlsFromState();
    void refreshBbox();
  });

  radiusSelect.addEventListener("change", () => {
    state.radiusMiles = Number(radiusSelect.value) || 0;
    if (state.originLat !== null && state.originLon !== null) {
      mapView.fitRadius(state.originLat, state.originLon, state.radiusMiles);
    } else {
      void refreshBbox();
    }
  });

  // --- Specialty Thesaurus Typeahead ---
  function renderSpecDropdown(items: SpecialtySuggestion[]): void {
    specDropdown.innerHTML = "";
    if (items.length === 0) {
      specDropdown.classList.add("hidden");
      return;
    }
    for (const item of items) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dropdown-item";
      btn.setAttribute("role", "option");
      btn.innerHTML = `
        <span class="dd-title">${escapeHtml(item.label)}</span>
        <span class="dd-sub">${escapeHtml(item.subtitle)}</span>
      `;
      btn.addEventListener("mousedown", (e) => {
        e.preventDefault();
        state.specialtyLabel = item.label;
        state.specialtyIds = item.specialtyIds;
        specDropdown.classList.add("hidden");
        syncControlsFromState();
        void refreshBbox();
      });
      specDropdown.appendChild(btn);
    }
    specDropdown.classList.remove("hidden");
  }

  specInput.addEventListener("focus", () => {
    renderSpecDropdown(refData.searchSpecialties(specInput.value));
  });
  specInput.addEventListener("input", () => {
    specClearBtn.classList.toggle("hidden", !specInput.value && state.specialtyIds.length === 0);
    renderSpecDropdown(refData.searchSpecialties(specInput.value));
  });
  specInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const hits = refData.searchSpecialties(specInput.value, 1);
      if (hits[0]) {
        e.preventDefault();
        state.specialtyLabel = hits[0].label;
        state.specialtyIds = hits[0].specialtyIds;
        specDropdown.classList.add("hidden");
        syncControlsFromState();
        void refreshBbox();
      }
    }
  });
  specInput.addEventListener("blur", () => {
    window.setTimeout(() => specDropdown.classList.add("hidden"), 150);
  });
  specClearBtn.addEventListener("click", () => {
    state.specialtyLabel = "";
    state.specialtyIds = [];
    syncControlsFromState();
    void refreshBbox();
  });

  // --- Optional Insurance Plan / Network Typeahead ---
  function renderPlanDropdown(items: PlanSuggestion[]): void {
    planDropdown.innerHTML = "";
    if (items.length === 0) {
      planDropdown.classList.add("hidden");
      return;
    }
    for (const item of items) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dropdown-item";
      btn.setAttribute("role", "option");
      btn.innerHTML = `
        <span class="dd-title">${escapeHtml(item.label)}</span>
        <span class="dd-sub">${escapeHtml(item.subtitle)}</span>
      `;
      btn.addEventListener("mousedown", (e) => {
        e.preventDefault();
        state.planLabel = item.label;
        state.networkIds = item.networkIds;
        planDropdown.classList.add("hidden");
        syncControlsFromState();
        void refreshBbox();
      });
      planDropdown.appendChild(btn);
    }
    planDropdown.classList.remove("hidden");
  }

  planInput.addEventListener("focus", () => {
    renderPlanDropdown(refData.searchPlansAndNetworks(planInput.value));
  });
  planInput.addEventListener("input", () => {
    planClearBtn.classList.toggle("hidden", !planInput.value && state.networkIds.length === 0);
    renderPlanDropdown(refData.searchPlansAndNetworks(planInput.value));
  });
  planInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const hits = refData.searchPlansAndNetworks(planInput.value, 1);
      if (hits[0]) {
        e.preventDefault();
        state.planLabel = hits[0].label;
        state.networkIds = hits[0].networkIds;
        planDropdown.classList.add("hidden");
        syncControlsFromState();
        void refreshBbox();
      }
    }
  });
  planInput.addEventListener("blur", () => {
    window.setTimeout(() => planDropdown.classList.add("hidden"), 150);
  });
  planClearBtn.addEventListener("click", () => {
    state.planLabel = "";
    state.networkIds = [];
    syncControlsFromState();
    void refreshBbox();
  });

  // --- Provider / Hospital Name FTS5 Search ---
  function renderNameMatches(matches: SearchMatch[]): void {
    nameDropdown.innerHTML = "";
    if (matches.length === 0) {
      nameDropdown.innerHTML = '<div class="dropdown-empty">No matching doctors or hospitals found.</div>';
      nameDropdown.classList.remove("hidden");
      return;
    }
    for (const m of matches) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dropdown-item";
      btn.setAttribute("role", "option");
      const subParts = [
        m.primary_specialty,
        [m.city, m.state].filter(Boolean).join(", "),
        m.matched_practitioners.length > 0
          ? `Clinicians: ${m.matched_practitioners.join(", ")}`
          : "",
      ].filter(Boolean);
      btn.innerHTML = `
        <span class="dd-title">${escapeHtml(m.name)}</span>
        <span class="dd-sub">${escapeHtml(subParts.join(" · "))}</span>
      `;
      btn.addEventListener("mousedown", (e) => {
        e.preventDefault();
        nameInput.value = m.name;
        nameDropdown.classList.add("hidden");
        mapView.flyToPoint(m.lat, m.lon, 14.5);
        selectLocation(m.id);
      });
      nameDropdown.appendChild(btn);
    }
    nameDropdown.classList.remove("hidden");
  }

  nameInput.addEventListener("input", () => {
    const q = nameInput.value.trim();
    if (nameDebounce !== null) window.clearTimeout(nameDebounce);
    if (q.length < 2) {
      nameDropdown.classList.add("hidden");
      return;
    }
    nameDebounce = window.setTimeout(async () => {
      if (nameAbort) nameAbort.abort();
      nameAbort = new AbortController();
      try {
        const res = await fetchNameSearch(q, nameAbort.signal);
        renderNameMatches(res.results);
      } catch (err) {
        if ((err as Error).name !== "AbortError") {
          nameDropdown.classList.add("hidden");
        }
      }
    }, 240);
  });
  nameInput.addEventListener("blur", () => {
    window.setTimeout(() => nameDropdown.classList.add("hidden"), 180);
  });

  // --- Provider Type & Accepting New Patients & Search Area & Reset ---
  for (const btn of segButtons) {
    btn.addEventListener("click", () => {
      const next = btn.dataset.providerType as AppFilterState["providerType"];
      if (next && next !== state.providerType) {
        state.providerType = next;
        syncControlsFromState();
        void refreshBbox();
      }
    });
  }

  acceptingCheckbox.addEventListener("change", () => {
    state.acceptingOnly = acceptingCheckbox.checked;
    syncControlsFromState();
    void refreshBbox();
  });

  searchAreaBtn.addEventListener("click", () => {
    currentBounds = mapView.getBounds();
    searchAreaBtn.classList.remove("dirty");
    void refreshBbox();
  });

  resetFiltersBtn.addEventListener("click", () => {
    state.zip = "";
    state.originLat = null;
    state.originLon = null;
    state.radiusMiles = DEFAULT_STATE.radiusMiles;
    state.specialtyLabel = "";
    state.specialtyIds = [];
    state.planLabel = "";
    state.networkIds = [];
    state.providerType = "all";
    state.acceptingOnly = false;
    syncControlsFromState();
    void refreshBbox();
  });

  copyLinkBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(window.location.href);
      const label = copyLinkBtn.querySelector("span");
      if (label) {
        label.textContent = "Link copied";
        window.setTimeout(() => {
          label.textContent = "Share view";
        }, 1800);
      }
    } catch {
      // Clipboard API unavailable in non-HTTPS contexts
    }
  });

  toggleSidebarBtn.addEventListener("click", () => {
    const collapsed = sidebarEl.classList.toggle("mobile-collapsed");
    toggleSidebarBtn.setAttribute("aria-expanded", String(!collapsed));
  });

  // Initialize UI controls & deep-linked facility drawer
  syncControlsFromState();
  if (state.selectedLocationId !== null) {
    mapView.setSelectedId(state.selectedLocationId);
    void drawer.open(state.selectedLocationId);
  }

  // Expose debug helper on window for inspection if needed
  (window as unknown as Record<string, unknown>).__cmssearch = {
    getPins: () => latestPins,
    getState: () => ({ ...state }),
  };
}

function renderChip(container: HTMLElement, label: string, onRemove: () => void): void {
  container.innerHTML = "";
  if (!label) {
    container.classList.add("hidden");
    return;
  }
  const chip = document.createElement("span");
  chip.className = "active-chip";
  chip.innerHTML = `<span>${escapeHtml(label)}</span>`;
  const rm = document.createElement("button");
  rm.type = "button";
  rm.className = "chip-remove";
  rm.setAttribute("aria-label", `Remove ${label}`);
  rm.innerHTML = "&times;";
  rm.addEventListener("click", onRemove);
  chip.appendChild(rm);
  container.appendChild(chip);
  container.classList.remove("hidden");
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

void bootstrap();
