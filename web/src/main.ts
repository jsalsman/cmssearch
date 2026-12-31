import "./style.css";
import { FacilityDrawer } from "./components/facilityDrawer";
import { MapView, type MapBounds } from "./components/mapView";
import { Directory } from "./directory";
import {
  ReferenceDataStore,
  type PlanSuggestion,
  type SpecialtySuggestion,
} from "./data/reference";
import { DEFAULT_STATE, readStateFromUrl, urlHasViewport, writeStateToUrl } from "./state/urlState";
import type { NetworkCounts } from "./static/store";
import type { AppFilterState, BboxQueryParams, LocationPin, SearchMatch, ZctaEntry } from "./types";

const PLAN_COUNTS_WAIT_MS = 400;

interface ComboboxController<T> {
  /** `keepActive` keeps the highlighted option and scroll position when a list is refreshed. */
  render: (
    items: T[],
    format: (item: T) => { title: string; subtitle?: string },
    keepActive?: boolean,
  ) => void;
  renderEmpty: (message: string) => void;
  close: () => void;
  isOpen: () => boolean;
  /** True once the user has highlighted an option or scrolled the list. */
  isBrowsed: () => boolean;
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

  function render(
    items: T[],
    format: (item: T) => { title: string; subtitle?: string },
    keepActive = false,
  ): void {
    // Keep the same option highlighted, not the same position: the refreshed list may differ
    const previousItem = keepActive ? currentItems[activeIndex] : undefined;
    const scrollTop = keepActive ? dropdown.scrollTop : 0;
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
    dropdown.scrollTop = scrollTop;
    const previousIndex = previousItem === undefined ? -1 : items.indexOf(previousItem);
    if (previousIndex >= 0) setActive(previousIndex);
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
    isBrowsed: () => activeIndex >= 0 || dropdown.scrollTop > 0,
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
  const planNote = document.getElementById("plan-note") as HTMLElement;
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

  // Load reference bundles fault-tolerantly, then the index of this release's data files
  await refData.loadAll();
  let directory: Directory;
  try {
    directory = await Directory.open(refData);
  } catch (err) {
    console.error(err);
    resultsSummaryEl.textContent = "The provider directory could not be loaded. Please reload the page.";
    return;
  }
  const showRelease = () => {
    metaReleaseEl.textContent = `CMS NPD Release: ${directory.releaseDate || "local preview"}`;
  };
  showRelease();

  // A shared link names an insurer rather than listing its networks
  if (state.insurer) {
    const known = refData.insurerNetworks(state.insurer);
    setPlan(known && { ...known, insurer: state.insurer });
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

  const drawer = new FacilityDrawer(directory, () => {
    state.selectedLocationId = null;
    state.selectedLat = null;
    state.selectedLon = null;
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
        const pin = latestPins.find((p) => p.id === locationId);
        selectLocation(locationId, pin ?? null);
      },
    },
  );

  function selectLocation(locationId: number, at: { lat: number; lon: number } | null): void {
    state.selectedLocationId = locationId;
    state.selectedLat = at?.lat ?? null;
    state.selectedLon = at?.lon ?? null;
    mapView.setSelectedId(locationId);
    highlightResultCard(locationId);
    writeStateToUrl(state);
    void drawer.open(locationId, at);
  }

  function highlightResultCard(locationId: number | null): void {
    for (const card of resultsListEl.querySelectorAll<HTMLElement>(".result-card")) {
      const cardId = Number(card.dataset.id);
      card.classList.toggle("selected", locationId !== null && cardId === locationId);
    }
  }

  function setPlan(plan: Pick<PlanSuggestion, "label" | "networkIds" | "insurer"> | null): void {
    state.planLabel = plan?.label ?? "";
    state.networkIds = plan?.networkIds ?? [];
    state.insurer = plan?.insurer ?? "";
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
        setPlan(null);
        syncControlsFromState();
        void refreshBbox();
      },
    );

    planNote.textContent = refData.insurerNote(state.insurer);
    planNote.classList.toggle("hidden", !planNote.textContent);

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

  function searchParams(bounds: MapBounds): BboxQueryParams {
    return {
      ...bounds,
      specialtyIds: state.specialtyIds,
      networkIds: state.networkIds,
      insurer: state.insurer,
      providerType: state.providerType,
      acceptingNewPatients: state.acceptingOnly,
      originLat: state.originLat,
      originLon: state.originLon,
      radiusMiles: state.radiusMiles,
    };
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
      const resp = await directory.search(searchParams(currentBounds), controller.signal);
      if (controller.signal.aborted || bboxAbort !== controller) return;

      latestPins = resp.pins;
      mapView.setPins(resp.pins, resp.density);
      renderResultsList(resp.pins.slice(0, resp.limit), resp.with_care_info);
      showRelease();

      const unit = resp.count === 1 ? "facility" : "facilities";
      const count = resp.count.toLocaleString("en-US");
      resultsSummaryEl.textContent = resp.density
        ? `About ${count} ${unit} in view; nearest listed below`
        : `${count} ${unit} in view`;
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

  function renderResultsList(pins: LocationPin[], withCareInfo: number): void {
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
    for (const [i, pin] of pins.entries()) {
      if (i > 0 && i === withCareInfo) {
        // Distances start over here, so say why
        const divider = document.createElement("li");
        divider.className = "results-divider";
        divider.textContent = "No clinicians or specialties listed";
        frag.appendChild(divider);
      }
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
      // CMS often names a location after its street address, so the organization is what identifies it
      const orgLine =
        pin.org_name && pin.org_name !== pin.name
          ? `<div class="result-org">${escapeHtml(pin.org_name)}</div>`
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
        ${orgLine}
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
        selectLocation(pin.id, pin);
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
    setPlan(item);
    syncControlsFromState();
    void refreshBbox();
  });

  let planCounts: { view: string; counts: Promise<NetworkCounts | null> } | null = null;
  let planRequest = 0;

  /** Facilities in view per network, under the other filters; null if unknown (the view is too wide, or offline). */
  function networkCountsInView(): Promise<NetworkCounts | null> {
    if (!currentBounds) return Promise.resolve(null);
    const params = { ...searchParams(currentBounds), networkIds: [], insurer: "" };
    const view = `${directory.version}|${JSON.stringify(params)}`;
    if (planCounts?.view !== view) {
      const started = { view, counts: directory.networkCounts(params) };
      started.counts = started.counts.catch(() => {
        if (planCounts === started) planCounts = null; // try again next time
        return null;
      });
      planCounts = started;
    }
    return planCounts.counts;
  }

  function renderPlans(counts: NetworkCounts | null): void {
    const query = planInput.value.trim();
    const { items, unlinked } = refData.searchPlansAndNetworks(query, counts);
    if (items.length === 0) {
      planCombo.renderEmpty(
        !refData.hasPlans
          ? "The plan list could not be loaded. Please reload the page."
          : unlinked
            ? `CMS lists plans matching "${query}", but not which providers take them. Ask the insurer or the provider.`
            : `No plan or network on this site matches "${query}".`,
      );
      return;
    }
    planCombo.render(items, (item) => {
      const n = item.inView;
      const here =
        n === undefined
          ? ""
          : n === 0
            ? "None in view"
            : `${n.toLocaleString("en-US")} ${n === 1 ? "facility" : "facilities"} in view`;
      return { title: item.label, subtitle: [here, item.subtitle].filter(Boolean).join(" · ") };
    });
    if (unlinked) {
      const note = document.createElement("div");
      note.className = "dropdown-note";
      note.textContent = `CMS lists other plans matching "${query}", but not which providers take them.`;
      planDropdown.appendChild(note);
    }
  }

  async function suggestPlans(): Promise<void> {
    const request = ++planRequest;
    const stale = () => request !== planRequest || document.activeElement !== planInput;
    const pending = networkCountsInView();
    // The counts are usually quick, so hold a list that is not open yet for a moment rather than reorder it
    const wait = planCombo.isOpen() ? 0 : PLAN_COUNTS_WAIT_MS;
    const early = await Promise.race([
      pending,
      new Promise<undefined>((resolve) => window.setTimeout(() => resolve(undefined), wait)),
    ]);
    if (stale()) return;
    renderPlans(early ?? null);
    if (early !== undefined) return;
    const counts = await pending;
    // Never move options someone is about to choose
    if (!counts || stale() || !planCombo.isOpen() || planCombo.isBrowsed() || planDropdown.matches(":hover")) return;
    renderPlans(counts);
  }

  planInput.addEventListener("focus", () => void suggestPlans());
  planInput.addEventListener("keydown", (e) => {
    if (e.key === "Escape") planRequest++; // a list still waiting for its counts is dismissed too
  });
  planInput.addEventListener("input", () => {
    planClearBtn.classList.toggle("hidden", !planInput.value && state.networkIds.length === 0);
    void suggestPlans();
  });
  planClearBtn.addEventListener("click", () => {
    setPlan(null);
    planCombo.close();
    syncControlsFromState();
    void refreshBbox();
  });

  // --- Provider / Hospital Name FTS5 Search ---
  const nameCombo = createCombobox<SearchMatch>(nameInput, nameDropdown, "name", (m) => {
    nameInput.value = m.clinician?.name ?? m.name;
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
    selectLocation(m.id, m);
  });

  const formatMatch = (m: SearchMatch): { title: string; subtitle: string } => {
    const where = [m.address, m.city, m.state].filter(Boolean).join(", ");
    const parts = m.clinician
      ? [m.clinician.specialty, where]
      : [
          m.primary_specialty,
          m.org_name && m.org_name !== m.name ? m.org_name : "",
          where,
        ];
    return { title: m.clinician?.name ?? m.name, subtitle: parts.filter(Boolean).join(" · ") };
  };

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
        const { lat, lon } = mapView.getCenter();
        const stale = () => controller.signal.aborted || nameAbort !== controller;
        const places = await directory.searchNames(q, { lat, lon }, controller.signal);
        if (stale()) return;
        if (places.length > 0) nameCombo.render(places, formatMatch);

        // Facilities show at once; clinicians come from the live CMS API and are added below them
        if (places.length === 0) nameCombo.renderEmpty("Searching clinicians in the CMS directory...");
        await new Promise((resolve) => window.setTimeout(resolve, 250));
        if (stale()) return;
        let clinicians: SearchMatch[] = [];
        let failed = false;
        try {
          clinicians = await directory.searchClinicians(q, { lat, lon }, controller.signal);
        } catch {
          failed = true;
        }
        // A closed list means the user picked something or dismissed it; do not open it again
        if (stale() || document.activeElement !== nameInput || !nameCombo.isOpen()) return;
        if (clinicians.length > 0) {
          // Shorten the facilities so clinicians are easy to see, unless the user is already going through them
          const shown = nameCombo.isBrowsed() ? places : places.slice(0, 7);
          nameCombo.render([...shown, ...clinicians], formatMatch, true);
        } else if (places.length === 0) {
          nameCombo.renderEmpty(
            failed
              ? "No matching facilities found, and the CMS clinician search did not respond."
              : "No matching doctors or hospitals found.",
          );
        }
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
    setPlan(null);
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
    void drawer.open(state.selectedLocationId, {
      lat: state.selectedLat ?? state.lat,
      lon: state.selectedLon ?? state.lon,
    });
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
