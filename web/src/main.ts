import "./style.css";
import { fetchBbox, fetchMeta, fetchNameSearch, setApiReleaseVersion } from "./api";
import { FacilityDrawer } from "./components/facilityDrawer";
import { MapView, type MapBounds } from "./components/mapView";
import {
  ReferenceDataStore,
  type PlanSuggestion,
  type SpecialtySuggestion,
} from "./data/reference";
import { DEFAULT_STATE, readStateFromUrl, urlHasViewport, writeStateToUrl } from "./state/urlState";
import type { AppFilterState, LocationPin, SearchMatch, ZctaEntry } from "./types";

interface ComboboxController<T> {
  render: (items: T[], format: (item: T) => { title: string; subtitle?: string }) => void;
  renderEmpty: (message: string) => void;
  close: () => void;
  isOpen: () => boolean;
}

/**
 * Accessible keyboard & pointer combobox controller:
 * - ArrowDown / ArrowUp to highlight options (tracks aria-activedescendant)
 * - Enter to select highlighted (or first) option
 * - Escape to close
 * - Click selects option; mousedown prevents premature blur
 */
function createCombobox<T>(
  input: HTMLInputElement,
  dropdown: HTMLElement,
  idPrefix: string,
  onSelect: (item: T) => void,
): ComboboxController<T> {
  let currentItems: T[] = [];
  let activeIndex = -1;

  function setActive(index: number): void {
    const buttons = Array.from(dropdown.querySelectorAll<HTMLButtonElement>(".dropdown-item"));
    if (buttons.length === 0) {
      activeIndex = -1;
      input.removeAttribute("aria-activedescendant");
      return;
    }
    activeIndex = ((index % buttons.length) + buttons.length) % buttons.length;
    buttons.forEach((btn, idx) => {
      const isAct = idx === activeIndex;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-selected", String(isAct));
      if (isAct) {
        input.setAttribute("aria-activedescendant", btn.id);
        btn.scrollIntoView({ block: "nearest" });
      }
    });
  }

  function close(): void {
    dropdown.classList.add("hidden");
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    currentItems = [];
    activeIndex = -1;
  }

  function renderEmpty(message: string): void {
    currentItems = [];
    activeIndex = -1;
    input.removeAttribute("aria-activedescendant");
    dropdown.innerHTML = `<div class="dropdown-empty">${escapeHtml(message)}</div>`;
    dropdown.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
  }

  function render(items: T[], format: (item: T) => { title: string; subtitle?: string }): void {
    currentItems = items;
    activeIndex = -1;
    input.removeAttribute("aria-activedescendant");
    dropdown.innerHTML = "";
    if (items.length === 0) {
      close();
      return;
    }
    items.forEach((item, idx) => {
      const { title, subtitle } = format(item);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = `${idPrefix}-opt-${idx}`;
      btn.className = "dropdown-item";
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", "false");
      btn.innerHTML = subtitle
        ? `<span class="dd-title">${escapeHtml(title)}</span><span class="dd-sub">${escapeHtml(subtitle)}</span>`
        : `<span class="dd-title">${escapeHtml(title)}</span>`;
      btn.addEventListener("mousedown", (e) => {
        e.preventDefault(); // Keep focus from closing dropdown before click fires
      });
      btn.addEventListener("click", () => {
        close();
        onSelect(item);
      });
      dropdown.appendChild(btn);
    });
    dropdown.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
  }

  input.addEventListener("keydown", (e) => {
    const open = !dropdown.classList.contains("hidden") && currentItems.length > 0;
    if (e.key === "ArrowDown") {
      if (!open) return;
      e.preventDefault();
      setActive(activeIndex + 1);
    } else if (e.key === "ArrowUp") {
      if (!open) return;
      e.preventDefault();
      setActive(activeIndex <= 0 ? currentItems.length - 1 : activeIndex - 1);
    } else if (e.key === "Escape") {
      if (!dropdown.classList.contains("hidden")) {
        e.preventDefault();
        close();
      }
    } else if (e.key === "Enter" && open) {
      const targetIdx = activeIndex >= 0 ? activeIndex : 0;
      const chosen = currentItems[targetIdx];
      if (chosen !== undefined) {
        e.preventDefault();
        close();
        onSelect(chosen);
      }
    }
  });

  input.addEventListener("blur", () => {
    window.setTimeout(() => {
      if (!dropdown.contains(document.activeElement)) {
        close();
      }
    }, 150);
  });

  return {
    render,
    renderEmpty,
    close,
    isOpen: () => !dropdown.classList.contains("hidden"),
  };
}

function approxMiles(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const dLat = (lat2 - lat1) * 69.172;
  const dLon = (lon2 - lon1) * 69.172 * Math.cos(((lat1 + lat2) * Math.PI) / 360);
  return Math.hypot(dLat, dLon);
}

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

  // Load static reference bundles & active CMS release meta fault-tolerantly
  const [, metaResult] = await Promise.all([
    refData.loadAll(),
    fetchMeta().catch(() => null),
  ]);

  if (metaResult && metaResult.release_date && metaResult.release_date !== "unseeded") {
    setApiReleaseVersion(metaResult.release_date, metaResult.manifest_hash);
    metaReleaseEl.textContent = `CMS NPD Release: ${metaResult.release_date}`;
  } else {
    metaReleaseEl.textContent = "CMS NPD Release: local preview";
  }

  // Region-scoped release (e.g. one county): open on its data unless the URL pins a view
  const region = refData.plans.region;
  if (
    region &&
    !urlHasViewport() &&
    Number.isFinite(region.lat) &&
    Number.isFinite(region.lon) &&
    Math.abs(region.lat) <= 85 &&
    Math.abs(region.lon) <= 180
  ) {
    state.lat = region.lat;
    state.lon = region.lon;
    if (Number.isFinite(region.zoom) && region.zoom >= 3 && region.zoom <= 18) state.zoom = region.zoom;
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
    writeStateToUrl(state);
  });

  const mapView = new MapView(
    mapEl,
    { lat: state.lat, lon: state.lon, zoom: state.zoom },
    {
      onViewportMoved: () => {
        searchAreaBtn.classList.add("dirty");
      },
      onViewportSettled: (bounds, center, options) => {
        currentBounds = bounds;
        state.lat = center.lat;
        state.lon = center.lon;
        state.zoom = center.zoom;
        if (options?.skipRefresh) {
          writeStateToUrl(state);
          return;
        }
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
    writeStateToUrl(state);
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
      btn.tabIndex = active ? 0 : -1;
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
    const controller = new AbortController();
    bboxAbort = controller;

    writeStateToUrl(state);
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
        controller.signal,
      );
      if (controller.signal.aborted || bboxAbort !== controller) return;

      latestPins = resp.pins;
      mapView.setPins(resp.pins);
      renderResultsList(resp.pins);

      if (resp.release_date && resp.release_date !== "unseeded") {
        setApiReleaseVersion(resp.release_date, resp.manifest_hash);
        metaReleaseEl.textContent = `CMS NPD Release: ${resp.release_date}`;
      }

      const unit = resp.count === 1 ? "facility" : "facilities";
      resultsSummaryEl.textContent = `${resp.count} ${unit} in view`;
      truncatedBannerEl.classList.toggle("hidden", !resp.truncated);
      truncatedCountEl.textContent = String(resp.limit);
    } catch (err) {
      if (
        (err as Error).name === "AbortError" ||
        controller.signal.aborted ||
        bboxAbort !== controller
      ) {
        return;
      }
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
      li.setAttribute("role", "button");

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
        // Keep sidebar scroll & focus intact if the facility is already visible in the map viewport
        const alreadyVisible = mapView.containsPoint(pin.lat, pin.lon);
        mapView.flyToPoint(pin.lat, pin.lon, Math.max(mapView.getCenter().zoom, 13.5), {
          skipRefresh: alreadyVisible,
        });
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
  const zipCombo = createCombobox<ZctaEntry>(zipInput, zipDropdown, "zip", (item) => {
    state.zip = item.zip;
    state.originLat = item.lat;
    state.originLon = item.lon;
    syncControlsFromState();
    mapView.fitRadius(item.lat, item.lon, state.radiusMiles);
  });

  zipInput.addEventListener("input", () => {
    const val = zipInput.value.trim();
    if (!val && state.zip) {
      // Backspacing ZIP input to empty clears the active ZIP/radius origin instead of leaving it hidden
      state.zip = "";
      state.originLat = null;
      state.originLon = null;
      zipCombo.close();
      syncControlsFromState();
      void refreshBbox();
      return;
    }
    zipClearBtn.classList.toggle("hidden", !val && !state.zip);
    zipCombo.render(refData.searchZcta(val), (item) => ({
      title: `${item.zip} — ${item.city}, ${item.state}`,
    }));
  });
  zipClearBtn.addEventListener("click", () => {
    state.zip = "";
    state.originLat = null;
    state.originLon = null;
    zipCombo.close();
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
  const specCombo = createCombobox<SpecialtySuggestion>(specInput, specDropdown, "spec", (item) => {
    state.specialtyLabel = item.label;
    state.specialtyIds = item.specialtyIds;
    syncControlsFromState();
    void refreshBbox();
  });

  specInput.addEventListener("focus", () => {
    specCombo.render(refData.searchSpecialties(specInput.value), (item) => ({
      title: item.label,
      subtitle: item.subtitle,
    }));
  });
  specInput.addEventListener("input", () => {
    specClearBtn.classList.toggle("hidden", !specInput.value && state.specialtyIds.length === 0);
    specCombo.render(refData.searchSpecialties(specInput.value), (item) => ({
      title: item.label,
      subtitle: item.subtitle,
    }));
  });
  specClearBtn.addEventListener("click", () => {
    state.specialtyLabel = "";
    state.specialtyIds = [];
    specCombo.close();
    syncControlsFromState();
    void refreshBbox();
  });

  // --- Optional Insurance Plan / Network Typeahead ---
  const planCombo = createCombobox<PlanSuggestion>(planInput, planDropdown, "plan", (item) => {
    state.planLabel = item.label;
    state.networkIds = item.networkIds;
    syncControlsFromState();
    void refreshBbox();
  });

  planInput.addEventListener("focus", () => {
    planCombo.render(refData.searchPlansAndNetworks(planInput.value), (item) => ({
      title: item.label,
      subtitle: item.subtitle,
    }));
  });
  planInput.addEventListener("input", () => {
    planClearBtn.classList.toggle("hidden", !planInput.value && state.networkIds.length === 0);
    planCombo.render(refData.searchPlansAndNetworks(planInput.value), (item) => ({
      title: item.label,
      subtitle: item.subtitle,
    }));
  });
  planClearBtn.addEventListener("click", () => {
    state.planLabel = "";
    state.networkIds = [];
    planCombo.close();
    syncControlsFromState();
    void refreshBbox();
  });

  // --- Provider / Hospital Name FTS5 Search ---
  const nameCombo = createCombobox<SearchMatch>(nameInput, nameDropdown, "name", (m) => {
    nameInput.value = m.name;
    // Clear conflicting ZIP/radius origin if the selected facility falls outside the active radius
    if (
      state.originLat !== null &&
      state.originLon !== null &&
      state.radiusMiles > 0 &&
      approxMiles(state.originLat, state.originLon, m.lat, m.lon) > state.radiusMiles
    ) {
      state.zip = "";
      state.originLat = null;
      state.originLon = null;
      syncControlsFromState();
    }
    mapView.flyToPoint(m.lat, m.lon, 14.5);
    selectLocation(m.id);
  });

  nameInput.addEventListener("input", () => {
    const q = nameInput.value.trim();
    if (nameDebounce !== null) window.clearTimeout(nameDebounce);
    if (q.length < 3) {
      if (nameAbort) {
        nameAbort.abort();
        nameAbort = null;
      }
      nameCombo.close();
      return;
    }
    nameDebounce = window.setTimeout(async () => {
      if (nameAbort) nameAbort.abort();
      const controller = new AbortController();
      nameAbort = controller;
      try {
        const res = await fetchNameSearch(q, controller.signal);
        if (controller.signal.aborted || nameAbort !== controller) return;
        if (res.results.length === 0) {
          nameCombo.renderEmpty("No matching doctors or hospitals found.");
          return;
        }
        nameCombo.render(res.results, (m) => {
          const subParts = [
            m.primary_specialty,
            [m.city, m.state].filter(Boolean).join(", "),
            m.matched_practitioners.length > 0
              ? `Clinicians: ${m.matched_practitioners.join(", ")}`
              : "",
          ].filter(Boolean);
          return { title: m.name, subtitle: subParts.join(" · ") };
        });
      } catch (err) {
        if ((err as Error).name !== "AbortError" && nameAbort === controller) {
          nameCombo.close();
        }
      }
    }, 240);
  });

  // --- Provider Type Segmented Radiogroup (with roving tabindex + Arrow keys) ---
  segButtons.forEach((btn, idx) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.providerType as AppFilterState["providerType"];
      if (next && next !== state.providerType) {
        state.providerType = next;
        syncControlsFromState();
        void refreshBbox();
      }
    });
    btn.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      e.preventDefault();
      const step = e.key === "ArrowRight" ? 1 : -1;
      const nextBtn = segButtons[(idx + step + segButtons.length) % segButtons.length];
      nextBtn.focus();
      nextBtn.click();
    });
  });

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

  syncControlsFromState();
  if (state.selectedLocationId !== null) {
    mapView.setSelectedId(state.selectedLocationId);
    void drawer.open(state.selectedLocationId);
  }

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
