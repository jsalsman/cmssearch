import type { Directory, LatLon } from "../directory";
import type { LocationDetailResponse, PractitionerSummary } from "../types";

export class FacilityDrawer {
  private drawerEl: HTMLElement;
  private titleEl: HTMLElement;
  private orgEl: HTMLElement;
  private badgeEl: HTMLElement;
  private bodyEl: HTMLElement;
  private closeBtn: HTMLButtonElement;
  private abortController: AbortController | null = null;
  private currentDetail: LocationDetailResponse | null = null;
  private previousFocusEl: HTMLElement | null = null;
  private directory: Directory;
  private onCloseCb: () => void;

  constructor(directory: Directory, onClose: () => void) {
    this.directory = directory;
    this.onCloseCb = onClose;
    this.drawerEl = document.getElementById("facility-drawer") as HTMLElement;
    this.titleEl = document.getElementById("drawer-title") as HTMLElement;
    this.orgEl = document.getElementById("drawer-org") as HTMLElement;
    this.badgeEl = document.getElementById("drawer-type-badge") as HTMLElement;
    this.bodyEl = document.getElementById("drawer-body") as HTMLElement;
    this.closeBtn = document.getElementById("drawer-close-btn") as HTMLButtonElement;

    this.closeBtn.addEventListener("click", () => this.close());
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !this.drawerEl.classList.contains("hidden")) {
        this.close();
      }
    });
  }

  /** `near` is where the facility is, if known; the static site needs it to find a facility not yet loaded. */
  public async open(locationId: number, near: LatLon | null = null): Promise<void> {
    if (this.abortController) {
      this.abortController.abort();
    }
    const controller = new AbortController();
    this.abortController = controller;

    if (this.drawerEl.classList.contains("hidden")) {
      this.previousFocusEl =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
    }

    this.drawerEl.classList.remove("hidden");
    this.drawerEl.setAttribute("aria-hidden", "false");
    this.titleEl.textContent = "Loading facility...";
    this.orgEl.textContent = "";
    this.badgeEl.textContent = "";
    this.badgeEl.className = "badge";
    this.bodyEl.innerHTML = '<div class="drawer-loading">Fetching CMS directory details...</div>';
    this.closeBtn.focus();

    try {
      const detail = await this.directory.locationDetail(locationId, near, controller.signal);
      if (controller.signal.aborted || this.abortController !== controller) return;
      this.currentDetail = detail;
      this.render(detail, controller.signal);
    } catch (err) {
      if (
        (err as Error).name === "AbortError" ||
        controller.signal.aborted ||
        this.abortController !== controller
      ) {
        return;
      }
      this.titleEl.textContent = "Facility unavailable";
      this.bodyEl.innerHTML = `<p class="drawer-error">Could not load facility details. Please try again.</p>`;
    }
  }

  public close(): void {
    if (this.abortController) {
      this.abortController.abort();
      this.abortController = null;
    }
    this.currentDetail = null;
    this.drawerEl.classList.add("hidden");
    this.drawerEl.setAttribute("aria-hidden", "true");
    if (this.previousFocusEl && document.contains(this.previousFocusEl)) {
      this.previousFocusEl.focus();
    }
    this.previousFocusEl = null;
    this.onCloseCb();
  }

  private render(detail: LocationDetailResponse, signal: AbortSignal): void {
    const { location, organization, specialties, networks, practitioners, practitioners_truncated } =
      detail;

    this.titleEl.textContent = location.name;
    this.orgEl.textContent =
      organization && organization.name !== location.name ? organization.name : "";
    this.badgeEl.textContent =
      location.provider_type === "individual" ? "Individual Practice" : "Hospital / Clinic";
    this.badgeEl.className = `badge ${
      location.provider_type === "individual" ? "badge-ind" : "badge-org"
    }`;

    this.bodyEl.innerHTML = "";

    // 1. Contact & Address Card
    const infoCard = document.createElement("div");
    infoCard.className = "drawer-section info-grid";

    const fullAddress = [
      location.address,
      [location.city, location.state, location.zip].filter(Boolean).join(", "),
    ]
      .filter(Boolean)
      .join(", ");

    const mapsHref = `https://www.openstreetmap.org/?mlat=${location.lat}&mlon=${location.lon}#map=16/${location.lat}/${location.lon}`;
    const phoneDigits = location.phone ? location.phone.replace(/[^\d+]/g, "") : "";
    const phoneHtml =
      location.phone && /\d/.test(phoneDigits)
        ? `<a href="tel:${escapeHtml(phoneDigits)}">${escapeHtml(location.phone)}</a>`
        : escapeHtml(location.phone || "Not listed");

    infoCard.innerHTML = `
      <div class="info-row">
        <span class="info-label">Address</span>
        <span class="info-value">${escapeHtml(fullAddress || "Address not listed")}
          <a class="inline-map-link" href="${mapsHref}" target="_blank" rel="noopener noreferrer">Open in OSM</a>
        </span>
      </div>
      <div class="info-row">
        <span class="info-label">Phone</span>
        <span class="info-value">${phoneHtml}</span>
      </div>
      <div class="info-row">
        <span class="info-label">New Patients</span>
        <span class="info-value">
          <span class="status-pill ${location.accepting_new_patients ? "status-yes" : "status-unknown"}">
            ${location.accepting_new_patients ? "Accepting new patients" : "Call to confirm availability"}
          </span>
        </span>
      </div>
    `;
    this.bodyEl.appendChild(infoCard);

    // 2. Specialties at this location
    if (specialties.length > 0) {
      const specSec = document.createElement("div");
      specSec.className = "drawer-section";
      specSec.innerHTML = `
        <h3>Specialties &amp; Services</h3>
        <div class="tag-list">
          ${specialties
            .map(
              (s) =>
                `<span class="tag" title="NUCC ${escapeHtml(s.nucc_code)}">${escapeHtml(s.display_name)}</span>`,
            )
            .join("")}
        </div>
      `;
      this.bodyEl.appendChild(specSec);
    }

    // 3. Listed Networks & Plans
    const netSec = document.createElement("div");
    netSec.className = "drawer-section";
    netSec.innerHTML = `
      <h3>Listed Insurance Networks (${networks.length})</h3>
      <p class="drawer-disclaimer">
        CMS NPD preview network data is partial. Confirm in-network coverage with the facility or insurer before your visit.
      </p>
    `;
    if (networks.length === 0) {
      const emptyNet = document.createElement("p");
      emptyNet.className = "muted-note";
      emptyNet.textContent = "No network affiliations reported in the current CMS NPD preview file.";
      netSec.appendChild(emptyNet);
    } else {
      const netList = document.createElement("ul");
      netList.className = "network-list";
      for (const net of networks) {
        const li = document.createElement("li");
        li.className = "network-item";
        const extraPlans =
          net.total_plan_count && net.total_plan_count > net.plans.length
            ? `<span class="plan-pill">+${net.total_plan_count - net.plans.length} more</span>`
            : "";
        const plansHtml =
          net.plans.length > 0
            ? `<div class="network-plans">${net.plans
                .map((p) => `<span class="plan-pill">${escapeHtml(p.name)}</span>`)
                .join("")}${extraPlans}</div>`
            : "";
        li.innerHTML = `
          <div class="network-title">${escapeHtml(net.name)}</div>
          ${net.payer_name ? `<div class="network-payer">${escapeHtml(net.payer_name)}</div>` : ""}
          ${plansHtml}
        `;
        netList.appendChild(li);
      }
      netSec.appendChild(netList);
    }
    this.bodyEl.appendChild(netSec);

    // 4. Filterable Practitioners Roster (part of the response, or loaded live from the CMS API)
    const pracSec = document.createElement("div");
    pracSec.className = "drawer-section";
    this.bodyEl.appendChild(pracSec);
    const fhirId = location.fhir_id;
    if (this.directory.roster && fhirId && location.practitioner_count > 0) {
      void this.loadLiveRoster(pracSec, fhirId, location.practitioner_count, signal);
    } else {
      this.renderRoster(
        pracSec,
        practitioners,
        Math.max(location.practitioner_count, practitioners.length),
        Boolean(practitioners_truncated),
      );
    }
  }

  private async loadLiveRoster(
    section: HTMLElement,
    fhirId: string,
    expected: number,
    signal: AbortSignal,
  ): Promise<void> {
    const { directory } = this;
    const loaded = new Map<string, PractitionerSummary>();
    let next: string | null = null;

    const status = document.createElement("div");
    status.className = "roster-status";
    status.setAttribute("aria-live", "polite");
    let refreshList: ((list: PractitionerSummary[], total: number, partial: boolean) => void) | null = null;

    const heading = document.createElement("h3");
    heading.textContent = `Practitioners at this Location (${expected})`;
    section.append(heading, status);

    const button = (label: string): void => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-ghost";
      btn.textContent = label;
      btn.addEventListener("click", () => void load());
      status.appendChild(btn);
    };

    const load = async (): Promise<void> => {
      status.textContent = "Loading clinicians from the CMS directory...";
      try {
        const page = await directory.roster?.(fhirId, next, signal);
        if (!page || signal.aborted) return;
        for (const p of page.practitioners) {
          if (!loaded.has(p.id)) loaded.set(p.id, p);
        }
        next = page.next;
        status.textContent = "";
        const list = [...loaded.values()];
        const total = next ? Math.max(expected, list.length) : list.length;
        if (refreshList) {
          refreshList(list, total, next !== null);
        } else {
          heading.remove();
          refreshList = this.renderRoster(section, list, total, next !== null);
          section.appendChild(status);
        }
        if (next) button("Load more clinicians");
      } catch {
        if (signal.aborted) return;
        status.textContent = "The CMS directory did not respond, so clinicians could not be listed. ";
        button("Try again");
      }
    };
    await load();
  }

  /** Render the roster and return a function that replaces its contents, keeping any filter the user typed. */
  private renderRoster(
    pracSec: HTMLElement,
    initial: PractitionerSummary[],
    initialTotal: number,
    initialPartial: boolean,
  ): (list: PractitionerSummary[], total: number, partial: boolean) => void {
    let practitioners = initial;
    const header = document.createElement("div");
    header.className = "roster-header";
    const heading = document.createElement("h3");
    header.appendChild(heading);
    pracSec.appendChild(header);
    const setHeading = (total: number, partial: boolean) => {
      heading.textContent = partial
        ? `Practitioners at this Location (showing ${practitioners.length} of ${total})`
        : `Practitioners at this Location (${practitioners.length})`;
    };

    const none = document.createElement("p");
    none.className = "muted-note";
    pracSec.appendChild(none);

    const controls = document.createElement("div");
    controls.className = "roster-controls";
    controls.innerHTML = `
      <input id="drawer-prac-filter" type="search" aria-label="Filter practitioners at this location" placeholder="Filter by clinician name, specialty, or language..." />
      <label class="roster-accept-toggle">
        <input id="drawer-prac-accepting" type="checkbox" />
        <span>Accepting only</span>
      </label>
    `;
    pracSec.appendChild(controls);

    const listEl = document.createElement("ul");
    listEl.className = "practitioner-list";
    pracSec.appendChild(listEl);

    const filterInput = controls.querySelector("#drawer-prac-filter") as HTMLInputElement;
    const acceptCheck = controls.querySelector("#drawer-prac-accepting") as HTMLInputElement;

    const applyFilter = () => {
      const q = filterInput.value.trim().toLowerCase();
      const acceptOnly = acceptCheck.checked;
      const filtered = practitioners.filter((p) => {
        if (acceptOnly && !p.accepting_new_patients) return false;
        if (!q) return true;
        const hay = [p.name, p.credentials, p.npi, ...p.specialties, ...p.languages].join(" ").toLowerCase();
        return hay.includes(q);
      });
      this.renderPractitionerItems(listEl, filtered);
    };

    filterInput.addEventListener("input", applyFilter);
    acceptCheck.addEventListener("change", applyFilter);
    // A live roster can start with an empty page and fill in later, so the list is always there, just hidden
    const show = (list: PractitionerSummary[], total: number, partial: boolean) => {
      practitioners = list;
      const empty = list.length === 0;
      none.textContent = partial
        ? "No current practitioners among those loaded so far."
        : "No individual practitioners listed at this facility.";
      none.classList.toggle("hidden", !empty);
      controls.classList.toggle("hidden", empty);
      listEl.classList.toggle("hidden", empty);
      setHeading(total, partial);
      applyFilter();
    };
    show(initial, initialTotal, initialPartial);
    return show;
  }

  private renderPractitionerItems(container: HTMLElement, list: PractitionerSummary[]): void {
    container.innerHTML = "";
    if (list.length === 0) {
      container.innerHTML = `<li class="muted-note">No matching practitioners at this location.</li>`;
      return;
    }

    for (const p of list) {
      const li = document.createElement("li");
      li.className = "prac-card";
      const displayName = p.credentials ? `${p.name}, ${p.credentials}` : p.name;
      const metaParts = [
        p.npi ? `NPI ${p.npi}` : "",
        p.languages.length > 0 ? p.languages.join(", ") : "",
      ].filter(Boolean);

      li.innerHTML = `
        <div class="prac-top">
          <strong>${escapeHtml(displayName)}</strong>
          ${
            p.accepting_new_patients
              ? '<span class="status-pill status-yes">Accepting</span>'
              : '<span class="status-pill status-unknown">Confirm</span>'
          }
        </div>
        ${
          p.specialties.length > 0
            ? `<div class="prac-specs">${escapeHtml(p.specialties.join(" · "))}</div>`
            : ""
        }
        ${
          metaParts.length > 0
            ? `<div class="prac-meta">${escapeHtml(metaParts.join(" · "))}</div>`
            : ""
        }
      `;
      container.appendChild(li);
    }
  }

  public getCurrentDetail(): LocationDetailResponse | null {
    return this.currentDetail;
  }
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
