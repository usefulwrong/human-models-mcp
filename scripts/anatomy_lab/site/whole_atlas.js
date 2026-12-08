import { request } from "./lab_bridge.js";

export function wholeAtlas({ reference, show, frame, select }) {
  const el = id => document.getElementById(id);
  const context = el("whole-atlas"), mode = el("whole-atlas-mode"), skin = el("whole-atlas-skin");
  const filters = el("whole-atlas-filters"), layers = el("whole-atlas-layers"), status = el("whole-atlas-status");
  const search = el("whole-coverage"), form = el("whole-coverage-search"), matches = el("whole-coverage-results");
  const more = el("whole-coverage-more"), searchStatus = el("whole-coverage-status");
  let catalog, runId, selected, updateGeneration = 0, queryGeneration = 0, next, query;

  function state() {
    return { source_mesh_inventory_sha256: reference.sha256, mode: mode.value,
      layers: [...layers.querySelectorAll("input:checked")].map(input => input.value),
      skin_opacity: Number(skin.value) / 100, ...(selected ? { selected_fj: selected } : {}) };
  }

  async function update(resetCamera) {
    const generation = ++updateGeneration;
    const chosen = state();
    filters.hidden = chosen.mode === "dynamic";
    show(chosen.mode);
    if (resetCamera) frame(chosen.mode);
    if (chosen.mode === "dynamic") {
      const sections = Object.entries(catalog?.counts?.by_layer ?? {}).map(([layer, counts]) =>
        `${layer} ${counts.animated_fj}/${counts.source_fj}`);
      status.textContent = sections.length ? `BodyParts3D motion / catalog · ${sections.join(" · ")}` : "";
    } else {
      status.textContent = "Loading verified source meshes…";
    }
    try {
      const count = await reference.display(chosen, () => updateGeneration === generation);
      if (generation === updateGeneration && chosen.mode !== "dynamic") {
        status.textContent = `${count} static FJ visible · BodyParts3D 4.3`;
      }
    } catch (error) {
      if (generation === updateGeneration) status.textContent = error.message;
    }
  }

  async function loadResults(start) {
    const generation = ++queryGeneration;
    if (start) {
      query = Object.fromEntries([...new FormData(form)].filter(([, value]) => value.trim())
        .map(([key, value]) => [key, value.trim()]));
      next = 0;
      matches.replaceChildren();
    }
    more.hidden = true;
    searchStatus.textContent = "Reading source coverage…";
    try {
      const result = await request("whole.coverage", { run_id: runId, ...query, offset: next, limit: 30 });
      if (generation !== queryGeneration) return;
      if (result.ledger_sha256 !== catalog.ledger_sha256) throw new Error("Coverage ledger changed; reopen the replay");
      for (const row of result.rows) {
        const item = document.createElement("button");
        item.type = "button";
        item.dataset.fj = row.fj_id;
        item.textContent = [row.fj_id, row.label, row.motion_mode].filter(Boolean).join(" · ");
        item.addEventListener("click", () => select(row.fj_id, true));
        matches.append(item);
      }
      next = result.next_offset;
      more.hidden = next === null;
      searchStatus.textContent = `${result.total} matching source objects`;
    } catch (error) {
      if (generation === queryGeneration) searchStatus.textContent = error.message;
    }
  }

  mode.addEventListener("change", () => update(true));
  layers.addEventListener("change", () => update(false));
  skin.addEventListener("input", () => update(false));
  form.addEventListener("submit", event => {
    event.preventDefault();
    void loadResults(true);
  });
  more.addEventListener("click", () => loadResults(false));

  return {
    async open(run, ledger, view) {
      catalog = ledger;
      runId = run;
      context.hidden = !reference.available;
      search.hidden = !ledger;
      if (!reference.available) return;
      if (ledger && ledger.source_mesh_inventory_sha256 !== reference.sha256) {
        throw new Error("Coverage ledger and packed static atlas differ");
      }
      mode.value = view?.mode ?? "dynamic";
      skin.value = 100 * (view?.skin_opacity ?? .18);
      selected = view?.selected_fj;
      const selectedLayers = new Set(view?.layers ?? ["bone", "organ"]);
      layers.replaceChildren(...reference.layers.map(([value, title]) => {
        const label = document.createElement("label"), input = document.createElement("input");
        input.type = "checkbox";
        input.value = value;
        input.checked = selectedLayers.has(value);
        label.append(input, " " + title);
        return label;
      }));
      form.reset();
      form.elements.layer.replaceChildren(new Option("All layers", ""),
        ...reference.layers.map(([value, label]) => new Option(label, value)));
      form.elements.region.replaceChildren(new Option("All regions", ""),
        ...Object.keys(ledger?.counts?.by_region ?? {}).sort().map(region => new Option(region, region)));
      await update(false);
    },
    dispose() {
      ++updateGeneration;
      ++queryGeneration;
      context.hidden = search.hidden = true;
      search.open = false;
      matches.replaceChildren();
      more.hidden = true;
      searchStatus.textContent = status.textContent = "";
      selected = undefined;
      reference.clear();
    },
    async select(fj, visibleInMotion, reveal) {
      if (!reference.available) return;
      selected = fj;
      if (!reveal) return;
      if (visibleInMotion && mode.value !== "static") return;
      if (mode.value === "dynamic") mode.value = "static";
      const layer = reference.layer(fj);
      for (const input of layers.querySelectorAll("input")) if (input.value === layer) input.checked = true;
      await update(false);
    },
    mode: () => mode.value,
    selected: () => selected,
    view: () => reference.available && (mode.value !== "dynamic" || selected) ? state() : undefined,
  };
}
