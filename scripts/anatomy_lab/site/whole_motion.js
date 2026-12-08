import * as THREE from "three";
import { request } from "./lab_bridge.js";
import { wholeAtlas } from "./whole_atlas.js";

export function wholeMotion({ loader, group, camera, orbit, invalidate, enter, reference, inspect }) {
  const el = id => document.getElementById(id);
  const timeline = el("whole-timeline");
  const layerPanel = el("whole-layers");
  const controls = el("whole-controls");
  loader.register(parser => ({
    name: "HMM_default_motion_scene",
    beforeRoot() {
      const doc = parser.json;
      if (doc.asset.generator === "Human Models MCP MotionScene" && doc.scenes.length > 1) {
        doc.scenes = [doc.scenes[doc.scene ?? 0]];
        doc.scene = 0;
      }
    },
  }));
  const organPanel = document.createElement("section");
  organPanel.setAttribute("aria-label", "Illustrative organ motion");
  organPanel.hidden = true;
  const organSelect = document.createElement("select");
  organSelect.id = "whole-organ";
  organSelect.setAttribute("aria-label", "Moving organ component");
  const organStatus = document.createElement("p");
  organStatus.setAttribute("role", "status");
  const organRun = document.createElement("p");
  const coveragePanel = document.createElement("details");
  const coverageTitle = document.createElement("summary");
  coverageTitle.textContent = "Inspect catalog parts";
  const coveragePart = document.createElement("select");
  coveragePart.id = "whole-catalog-part";
  coveragePart.setAttribute("aria-label", "Catalog part");
  const coverageStatus = document.createElement("p");
  coverageStatus.setAttribute("role", "status");
  coveragePanel.append(coverageTitle, coveragePart, coverageStatus);
  coveragePanel.hidden = true;
  const focusOrgan = document.createElement("button");
  focusOrgan.type = "button";
  focusOrgan.textContent = "Focus selected organ";
  const isolateOrgan = document.createElement("input");
  isolateOrgan.type = "checkbox";
  const isolateLabel = document.createElement("label");
  isolateLabel.style.display = "block";
  isolateLabel.append(isolateOrgan, " Only selected organ");
  const fadeAnatomy = document.createElement("input");
  fadeAnatomy.type = "range";
  fadeAnatomy.min = .05;
  fadeAnatomy.max = 1;
  fadeAnatomy.step = .05;
  const fadeLabel = document.createElement("label");
  fadeLabel.style.display = "block";
  fadeLabel.append("Skeleton and muscle opacity ", fadeAnatomy);
  organPanel.append(organStatus, organSelect, focusOrgan, isolateLabel, fadeLabel, organRun);
  organPanel.append(coveragePanel);
  layerPanel.after(organPanel);
  const contact = document.createElement("details");
  contact.hidden = true;
  const contactTitle = document.createElement("summary");
  contactTitle.textContent = "Experimental contact evidence";
  const contactGate = document.createElement("p");
  const contactMethod = document.createElement("details");
  const contactMethodTitle = document.createElement("summary");
  contactMethodTitle.textContent = "Interpretation and better estimates";
  const contactInterpretation = document.createElement("p");
  contactMethod.append(contactMethodTitle, contactInterpretation);
  const contactPart = document.createElement("select");
  contactPart.setAttribute("aria-label", "Contact part");
  contactPart.append(new Option("Right hand", "hand_r"), new Option("Left hand", "hand_l"));
  const contactButton = document.createElement("button");
  contactButton.type = "button";
  contactButton.textContent = "Read saved contact";
  const contactValue = document.createElement("p");
  contactValue.setAttribute("role", "status");
  contactValue.style.overflowWrap = "anywhere";
  contact.append(contactTitle, contactGate, contactPart, contactButton, contactValue, contactMethod);
  layerPanel.after(contact);
  contactButton.addEventListener("click", async () => {
    const clipRun = run, frame = run.frames[index], part = contactPart.value;
    contactValue.textContent = "Reading saved contact…";
    try {
      const result = await request("whole.contact", { run_id: clipRun.run_id, part, sample: frame.state_index });
      if (run !== clipRun || run.frames[index] !== frame || contactPart.value !== part) return;
      const info = result.scientific_quantity;
      const d = result.scenario_diagnostics;
      const force = info.quantities.total_normal_force_N;
      const pressure = info.quantities.skin_contact_pressure;
      contactValue.textContent = [
        `Saved state #${result.sample} · ${result.time_s.toFixed(3)} s · ${result.measurement_status}`,
        `Proxy normal-force sum ${result.total_normal_force_N.toPrecision(6)} ${force.unit}`,
        `Skin pressure: ${result.skin_contact_pressure.status}`,
        d.max_support_slip_m && `Run maximum support drift ${(1000 * d.max_support_slip_m.value).toFixed(2)} mm`,
        d.max_hinge_limit_violation_rad && `Maximum hinge-limit violation ${d.max_hinge_limit_violation_rad.value.toPrecision(4)} rad`,
        d.external_work_J && `External work ${d.external_work_J.value.toFixed(2)} J`,
      ].filter(Boolean).join(" · ");
      contactInterpretation.textContent = [
        force.definition, force.improve_estimate, pressure.improve_estimate,
        `Human experimental validation: ${info.human_validation}.`,
        `Run ${result.run_id} · State SHA-256 ${result.state_sha256} · Contact manifest SHA-256 ${info.sources_sha256["contact_manifest.json"]}`,
      ].join(" ");
    } catch (error) {
      if (run === clipRun && run.frames[index] === frame) contactValue.textContent = error.message;
    }
  });
  function clearContact() {
    contactValue.textContent = contactInterpretation.textContent = "";
    contactMethod.open = false;
  }
  let batchBindings, coverageRequest, coverageData;
  contactPart.addEventListener("change", clearContact);
  let clip, mixer, action, rig, run, layers, index, cameraName, motionSha;
  let organBinding, organGroups = [], savedFma;
  let pending = 0;
  let started, offset, clock = 0;
  const nodes = new Map();
  const fjNodes = new Map();
  const scratch = new THREE.Vector3();
  const atlas = wholeAtlas({ reference, select: inspectFj, frame: resetCamera, show: mode => {
    rig.visible = mode !== "static";
    invalidate();
  } });

  function currentView() {
    const selection = organSelect.value;
    const atlasContext = atlas.view();
    return {
      schema_version: "hmm.anatomy.motion-view/1", run_id: run.run_id, motion_sha256: motionSha,
      state_index: run.frames[index].state_index, layers: [...layers],
      camera: { position: camera.position.toArray(), target: orbit.target.toArray(), fov: camera.fov },
      ...(selection.startsWith("FJ") ? { selected_fj: selection } : {}),
      ...(savedFma ? { selected_fma: savedFma } : {}),
      ...(atlasContext ? { atlas_context: atlasContext } : {}),
    };
  }

  function pose(time) {
    clock = time;
    action.paused = false;
    action.enabled = true;
    mixer.setTime(time);
    rig.updateMatrixWorld(true);
    invalidate();
  }

  function readout(exact) {
    const frame = run.frames[index];
    if (contactValue.dataset.sample !== String(index)) {
      clearContact();
      contactValue.dataset.sample = index;
    }
    timeline.value = index;
    el("whole-time").textContent = exact ?
      `#${frame.state_index} · ${frame.frame_time.toFixed(2)} s · ${frame.phase}` :
      `${(clock + run.frames[0].frame_time).toFixed(2)} s · interpolated pose · saved sample #${frame.state_index}`;
    if (run.contact && layers.has("OVERLAYS")) {
      const distances = Object.entries(frame.min_surface_distance_m).map(([part, value]) =>
        `${part} ${(1000 * value).toFixed(2)} mm`);
      el("whole-time").textContent += ` · ${frame.floor_contact_count} loaded contacts · ${distances.join(" · ")}`;
    }
    const fj = atlas.selected();
    const object = fjNodes.get(fj);
    el("source-motion-frame").textContent = object && atlas.mode() !== "static" ?
      `${fj} · sampled saved state #${frame.state_index}` : "";
  }

  function pause() {
    cancelAnimationFrame(pending);
    pending = 0;
    el("whole-play").textContent = "Play";
  }

  function seek(next) {
    if (!Number.isInteger(next) || !run?.frames[next]) throw new Error("Saved frame unavailable");
    pause();
    index = next;
    pose(run.frames[index].frame_time - run.frames[0].frame_time);
    readout(true);
  }

  function animate(now) {
    started ??= now;
    const seconds = offset + (now - started) / 1000 * Number(el("whole-speed").value);
    if (seconds >= run.frames.at(-1).frame_time - run.frames[0].frame_time) {
      seek(run.frames.length - 1);
      return;
    }
    while (index + 1 < run.frames.length &&
           run.frames[index + 1].frame_time - run.frames[0].frame_time <= seconds) index++;
    pose(run.contact ? run.frames[index].frame_time - run.frames[0].frame_time : seconds);
    readout(Boolean(run.contact));
    pending = requestAnimationFrame(animate);
  }

  function setCamera(value) {
    camera.position.fromArray(value.position);
    orbit.target.fromArray(value.target);
    camera.up.set(0, 1, 0);
    camera.fov = value.fov;
    camera.near = .015;
    camera.far = 30;
    orbit.enabled = true;
    orbit.update();
    invalidate();
  }

  function resetCamera(mode = atlas.mode()) {
    if (mode === "dynamic") return setCamera(run.cameras[cameraName]);
    const position = mode === "all" ? [.52, 1.00, 4.30] : [-.55, 1.07, 2.98];
    const target = mode === "all" ? [.52, .78, 0] : [-.55, .85, 0];
    setCamera({ position, target, fov: 40 });
  }

  function selectComposite(fma) {
    if (!organGroups.some(group => group.composite_fma === fma)) return false;
    organSelect.value = fma;
    selectOrgan(true);
    return true;
  }

  async function inspectFj(id, reveal = false) {
    if (!rig) return;
    const active = rig;
    const node = fjNodes.get(id);
    const moving = node && atlas.mode() !== "static";
    if (moving && reveal) {
      const layer = node.userData.layer;
      const check = [...el("whole-layer-options").querySelectorAll("input")].find(input => input.value === layer);
      if (check && !check.checked) {
        check.checked = true;
        check.dispatchEvent(new Event("change"));
      }
      if (layer === "ORGANS" && isolateOrgan.checked) {
        organSelect.value = id;
        selectOrgan(true);
      }
    }
    inspect(id);
    await atlas.select(id, Boolean(node), reveal);
    if (active !== rig || atlas.selected() !== id) return;
    readout(!pending || Boolean(run.contact));
    if (reveal) {
      const box = moving ? new THREE.Box3().setFromObject(node) : reference.box(id);
      const sphere = box.getBoundingSphere(new THREE.Sphere());
      if (sphere.radius > 0) {
        const dir = camera.position.clone().sub(orbit.target).normalize();
        setCamera({ position: sphere.center.clone().addScaledVector(dir, Math.max(.036, 5 * sphere.radius)).toArray(),
          target: sphere.center.toArray(), fov: camera.fov });
      }
    }
  }

  function pick(ray) {
    const moving = [];
    rig.traverseVisible(o => {
      if (o.isMesh && o.userData.fj_id && o.userData.source_sha256) moving.push(o);
    });
    const hits = ray.intersectObjects([...reference.pick(), ...(rig.visible ? moving : [])], false);
    const ids = hits.map(hit => hit.object.userData.fj_id ?? hit.object.name);
    return [...new Set(ids.filter(id => reference.layer(id) !== "skin")
      .concat(ids.filter(id => reference.layer(id) === "skin")))];
  }

  function showLayers() {
    rig.traverse(o => {
      const layer = o.userData.layer;
      if (layer) o.visible = layers.has(layer);
      if (layer === "ORGANS" && o.userData.fj_id && isolateOrgan.checked && organSelect.value) {
        o.visible &&= [o.userData.fj_id, o.userData.composite_fma].includes(organSelect.value);
      }
      if (organBinding && ["SKELETON", "MUSCLES", "BP3D_MUSCLES"].includes(layer) && o.material) {
        for (const material of [o.material].flat()) {
          const opacity = Number(fadeAnatomy.value);
          const transparent = opacity < 1;
          material.opacity = opacity;
          if (material.transparent !== transparent) {
            material.transparent = transparent;
            material.depthWrite = !transparent;
            material.needsUpdate = true;
          }
        }
      }
    });
    invalidate();
  }

  function inspectPart() {
    const row = coverageData?.parts[coveragePart.value];
    if (!row) return;
    const wanted = row.catalog;
    const source = row.obj_header;
    coverageStatus.textContent = [
      row.motion_status, row.identity_status, wanted && `${wanted.label} · FMA${wanted.fma_id} · ${wanted.bp_id}`,
      source && `OBJ ${source["File ID"]} · ${source["Concept ID"]} · ${source["Representation ID"]}`,
      ...row.membership.map(link => `${link.version} ${link.mapping}`), row.reason ?? row.motion_reason,
    ].filter(Boolean).join(" · ");
    coverageStatus.title = row.source_sha256 ? `Source SHA-256 ${row.source_sha256}` : "";
  }

  async function loadCoverage() {
    const composite = coverageRequest;
    if (!coveragePanel.open || !composite || coverageData?.composite_fma === composite) return;
    const sha = motionSha;
    const selected = organSelect.value;
    coverageStatus.textContent = "Reading catalog coverage…";
    try {
      const data = await request("whole.binding", { run_id: run.run_id, anatomy_id: composite, state_index: index });
      if (composite !== coverageRequest || sha !== motionSha) return;
      if (data.motion_sha256 !== sha || data.coverage_sha256 !== batchBindings.coverage_sha256) {
        throw new Error("Organ coverage differs from the installed motion");
      }
      coverageData = data;
      coveragePart.replaceChildren(...Object.values(data.parts).map(row =>
        new Option(`${row.fj_id} · ${row.catalog?.label ?? row.identity_status} · ${row.motion_status}`, row.fj_id)));
      if (data.parts[selected]) coveragePart.value = selected;
      inspectPart();
    } catch (error) {
      if (composite === coverageRequest && sha === motionSha) coverageStatus.textContent = error.message;
    }
  }

  coveragePart.addEventListener("change", inspectPart);
  coveragePanel.addEventListener("toggle", loadCoverage);

  function selectOrgan(reveal = false) {
    const row = organBinding.organs.find(part => part.fj_id === organSelect.value);
    const group = organGroups.find(region => region.composite_fma === (row?.composite_fma ?? organSelect.value));
    if (reveal) savedFma = group ? group.composite_fma : undefined;
    const identity = row ? [row.label, row.fj_id, row.fma_id, row.bp_id].filter(Boolean).join(" · ")
      : group ? `${group.composite_label} · ${group.composite_fma}` : "Bound organ components";
    const overlap = row?.existing_source_overlap_fj?.length
      ? ` · Source overlaps ${row.existing_source_overlap_fj.join(", ")}` : "";
    const coverage = group ? `${group.coverage} · ${group.organs.length}/${group.recorded_fj_count} catalog FJ` : "PARTIAL";
    const motionCounts = group?.counts?.motion_status;
    const counts = motionCounts
      ? ` · ${motionCounts.NOT_ANIMATED ?? 0} static-only · ${motionCounts.CONFLICT ?? 0} conflicts` : "";
    const available = Boolean(row || group?.organs.length);
    const display = group && !available ? "NOT_ANIMATED" : organBinding.display_status;
    organStatus.textContent = `${identity} · ${coverage}${counts} · ${display} · ${organBinding.human_validation}${overlap}`;
    organStatus.title = [group?.source_membership_basis, ...(group?.limitations ?? organBinding.limitations),
      ...(row ? [`Source SHA-256 ${row.source_sha256}`] : [])].filter(Boolean).join(" ");
    if (batchBindings && (reveal || organSelect.value)) isolateOrgan.checked = Boolean(organSelect.value);
    const nextCoverage = group?.counts ? group.composite_fma : undefined;
    if (nextCoverage !== coverageRequest) {
      coverageRequest = nextCoverage;
      coverageData = undefined;
      coveragePart.replaceChildren();
      coverageStatus.textContent = "";
    }
    coveragePanel.hidden = !nextCoverage;
    if (nextCoverage) {
      if (coverageData?.parts[organSelect.value]) {
        coveragePart.value = organSelect.value;
        inspectPart();
      }
      void loadCoverage();
    }
    focusOrgan.disabled = !available;
    if (reveal && available && !layers.has("ORGANS")) {
      const check = el("whole-layer-options").querySelector('input[value="ORGANS"]');
      check.checked = true;
      check.dispatchEvent(new Event("change"));
    } else showLayers();
  }

  organSelect.addEventListener("change", () => selectOrgan(true));
  isolateOrgan.addEventListener("change", showLayers);
  fadeAnatomy.addEventListener("input", showLayers);
  focusOrgan.addEventListener("click", () => {
    const rows = organBinding.organs.filter(part => [part.fj_id, part.composite_fma].includes(organSelect.value));
    if (!rows.length) return;
    const box = new THREE.Box3();
    for (const row of rows) box.expandByObject(nodes.get(row.node));
    const sphere = box.getBoundingSphere(new THREE.Sphere());
    const direction = camera.position.clone().sub(orbit.target).normalize();
    setCamera({ position: sphere.center.clone().addScaledVector(direction, Math.max(.38, 9 * sphere.radius)).toArray(),
      target: sphere.center.toArray(), fov: camera.fov });
  });

  function dispose() {
    pause();
    controls.hidden = true;
    contact.hidden = true;
    contactValue.textContent = "";
    layerPanel.hidden = true;
    organPanel.hidden = true;
    organSelect.replaceChildren();
    organBinding = undefined;
    organGroups = [];
    batchBindings = coverageRequest = coverageData = undefined;
    coveragePanel.open = false;
    coveragePart.replaceChildren();
    savedFma = undefined;
    atlas.dispose();
    el("source-motion-frame").textContent = "";
    if (rig) {
      mixer?.stopAllAction();
      mixer?.uncacheRoot(rig);
      const disposed = new Set();
      rig.traverse(o => {
        for (const item of [o.geometry, o.material, o.skeleton]) {
          if (item && !disposed.has(item)) {
            item.dispose();
            disposed.add(item);
          }
        }
      });
      group.remove(rig);
      rig = mixer = undefined;
      nodes.clear();
      fjNodes.clear();
    }
  }

  async function open(runId, view, isCurrent) {
    const result = await request("whole.open", { run_id: runId });
    if (result.source_coverage && reference.available && result.source_coverage.source_mesh_inventory_sha256 !== reference.sha256) {
      throw new Error("Coverage ledger and packed static atlas differ");
    }
    const candidate = result.motion;
    let chosen;
    if (view) chosen = (await request("whole.set_view", { run_id: runId, view })).view;
    const artifact = candidate.artifacts["motion.glb"];
    const response = await fetch(`/api/whole/motion.glb/${artifact.sha256}`);
    if (!response.ok) throw new Error("Verified whole-body asset unavailable");
    const bytes = await response.arrayBuffer();
    if (bytes.byteLength !== artifact.bytes) throw new Error("Motion asset size mismatch");
    // Plain LAN HTTP has no Web Crypto. The server hashes the stream before sending this header.
    const hash = crypto.subtle
      ? Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
        b => b.toString(16).padStart(2, "0")).join("")
      : response.headers.get("X-HMM-SHA256");
    if (hash !== artifact.sha256) throw new Error("Motion asset SHA-256 mismatch");
    if (!isCurrent()) return;
    const gltf = await loader.parseAsync(bytes, "");
    if (!isCurrent()) {
      gltf.scene.traverse(o => {
        o.geometry?.dispose();
        o.material?.dispose();
        o.skeleton?.dispose();
      });
      return;
    }
    dispose();
    enter();
    run = candidate;
    organBinding = result.organ_binding;
    organGroups = result.regional_bindings?.regions ?? [];
    batchBindings = result.batch_bindings;
    if (batchBindings) {
      const groups = new Map(organGroups.map(group => [group.composite_fma, group]));
      for (const group of batchBindings.groups) groups.set(group.composite_fma, group);
      organGroups = [...groups.values()];
    }
    if (organGroups.length) {
      organBinding = { display_status: "RIGID_FOLLOW_ILLUSTRATIVE", human_validation: "NOT_VALIDATED",
        limitations: organGroups.flatMap(region => region.limitations), ...organBinding,
        organs: [...(organBinding?.organs ?? []), ...organGroups.flatMap(region => region.organs)] };
    }
    motionSha = result.motion_sha256;
    rig = gltf.scene;
    group.add(rig);
    rig.traverse(o => {
      const id = gltf.parser.associations.get(o)?.nodes;
      if (id !== undefined) nodes.set(id, o);
      if (o.isMesh && o.userData.fj_id && o.userData.source_sha256) fjNodes.set(o.userData.fj_id, o);
      if (o.isSkinnedMesh) o.frustumCulled = false;
    });
    clip = gltf.animations[0];
    mixer = new THREE.AnimationMixer(rig);
    if (organBinding?.organs.some(row => {
      const data = nodes.get(row.node)?.userData;
      return data?.layer !== "ORGANS" || data.fj_id !== row.fj_id || data.source_sha256 !== row.source_sha256;
    })) {
      dispose();
      throw new Error("Motion GLB organ identity differs from verified bindings");
    }
    if (Object.values(result.anchor_bindings?.objects ?? {}).some(row => {
      const node = nodes.get(row.node);
      return node !== fjNodes.get(row.fj_id) || node?.userData.source_sha256 !== row.source_sha256 ||
        node.parent?.userData.anatomy_track_id !== row.anchor_body;
    })) {
      dispose();
      throw new Error("Motion GLB object identities or tracks differ from verified anchors");
    }
    if (Object.values(result.skinning_bindings?.objects ?? {}).some(row => {
      const node = nodes.get(row.node);
      return !node?.isSkinnedMesh || node !== fjNodes.get(row.fj_id) || node.userData.source_sha256 !== row.source_sha256;
    })) {
      dispose();
      throw new Error("Motion GLB original-mesh skinning differs from verified bindings");
    }
    action = mixer.clipAction(clip);
    action.setLoop(THREE.LoopOnce, 0);
    action.clampWhenFinished = true;
    action.play();
    timeline.max = run.frames.length - 1;
    layers = new Set(chosen?.layers ?? run.default_layers);
    el("whole-layer-options").replaceChildren(...Object.entries(run.layers).filter(([name]) => name !== "BODY")
      .map(([name, layer]) => {
        const label = document.createElement("label");
        const check = document.createElement("input");
        check.type = "checkbox";
        check.value = name;
        check.disabled = !layer.available;
        check.checked = layers.has(name);
        check.addEventListener("change", () => {
          if (check.checked) layers.add(name);
          else layers.delete(name);
          showLayers();
          readout(!pending || Boolean(run.contact));
        });
        const title = { SKELETON: "Native skeleton · MuJoCo", BP3D_BONES: "BodyParts3D bones · illustrative",
          MUSCLES: "Derived muscles · illustrative", BP3D_MUSCLES: "BodyParts3D muscles · VISUAL_APPROXIMATION",
          ORGANS: organBinding ? "Organs · illustrative" : "Organs · static atlas",
          SKIN: "Skin · static atlas only", OVERLAYS: candidate.contact ? "Debug contacts" : "Contact pads" }[name];
        label.append(check, " " + (title ?? name));
        label.title = layer.description;
        return label;
      }));
    if (organBinding) {
      organPanel.hidden = false;
      isolateOrgan.checked = false;
      fadeAnatomy.value = 1;
      organRun.textContent = `Source run ${run.run_id}`;
      organSelect.append(new Option("All bound components", ""), ...organGroups.map(group =>
        new Option(`${group.composite_label} · ${group.composite_fma} · ${group.coverage}`, group.composite_fma)),
      ...organBinding.organs.map(row =>
        new Option(`${row.label} · ${row.fj_id} · ${row.composite_fma}`, row.fj_id)));
      savedFma = chosen?.selected_fma;
      organSelect.value = chosen?.selected_fj ?? savedFma ?? "";
      if (organSelect.selectedIndex < 0) {
        organSelect.value = organBinding.organs.find(row => row.fma_id === savedFma)?.fj_id ?? "";
      }
      selectOrgan();
    }
    cameraName = run.default_camera;
    el("whole-camera").value = cameraName;
    setCamera(chosen?.camera ?? run.cameras[cameraName]);
    controls.hidden = false;
    contact.hidden = !run.contact;
    clearContact();
    el("viewport-title").textContent = run.scenario_id === "pushup_palms"
      ? `Assisted replay · prescribed supports · ${run.acceptance.full_pushup}`
      : `Saved model replay · ${run.acceptance.full_pushup}`;
    contactTitle.textContent = run.contact ? `Experimental contact evidence · ${run.acceptance.full_pushup}` :
      "Experimental contact evidence";
    if (run.contact) {
      const label = run.scenario_id === "pushup_flat_palm" ? "Experimental flat-palm contact" : "Experimental palm contact";
      el("viewport-title").textContent = `${label} · ${run.acceptance.full_pushup}`;
    }
    if (run.contact) contactGate.textContent = [
      run.contact.profile, `Full push-up: ${run.acceptance.full_pushup}`,
      `Muscle-driven: ${run.acceptance.muscle_driven}`, `External control: ${run.acceptance.external_control}`,
      "Skin pressure: NOT_MODELED",
      ...(run.excluded_display_surfaces?.length ?
        [`Illustrative surfaces excluded after floor-crossing checks: ${run.excluded_display_surfaces.map(row => row.name).join(", ")}`] : []),
    ].join(" · ");
    layerPanel.hidden = false;
    showLayers();
    seek(chosen ? run.frames.findIndex(f => f.state_index === chosen.state_index) : 0);
    await atlas.open(run.run_id, result.source_coverage, chosen?.atlas_context);
    if (isCurrent() && chosen?.atlas_context?.selected_fj) await inspectFj(chosen.atlas_context.selected_fj);
  }

  el("whole-play").addEventListener("click", () => {
    if (pending) return seek(index);
    if (index === run.frames.length - 1) seek(0);
    started = undefined;
    offset = clock;
    el("whole-play").textContent = "Pause";
    pending = requestAnimationFrame(animate);
  });
  el("whole-restart").addEventListener("click", () => seek(0));
  el("whole-speed").addEventListener("change", () => {
    offset = clock;
    started = undefined;
  });
  timeline.addEventListener("input", () => seek(Number(timeline.value)));
  el("whole-camera").addEventListener("change", event => {
    cameraName = event.target.value;
    resetCamera();
  });

  return {
    open, dispose, seek, currentView, setCamera, active: () => !!rig, reset: resetCamera,
    selectComposite, inspectFj, pick,
    status: () => rig && layers && clip && { frame: run.frames[index], duration: clip.duration, clock, playing: !!pending,
      layers: [...layers], nodeCount: nodes.size, mode: atlas.mode(), movingFjIds: [...fjNodes.keys()].sort() },
    sample: (node, vertices) => {
      const object = nodes.get(node);
      return vertices.map(i => object.getVertexPosition(i, scratch).applyMatrix4(object.matrixWorld).toArray());
    },
    matrix: node => nodes.get(node).matrixWorld.toArray(),
    weights: node => nodes.get(node).geometry.attributes.skinWeight?.count,
    surfaceAudit: () => {
      const result = {};
      let floor = 0;
      rig.traverse(o => {
        if (o.name.replaceAll("_", " ") === "World floor" && o.isMesh) {
          floor = o.getVertexPosition(0, scratch).applyMatrix4(o.matrixWorld).y;
        }
      });
      rig.traverse(o => {
        if (!o.isMesh || !["SKELETON", "MUSCLES"].includes(o.userData.layer ?? o.parent.userData.layer)) return;
        const geom = o.geometry;
        const distances = new Float64Array(geom.attributes.position.count);
        let min = Infinity;
        for (let i = 0; i < distances.length; i++) {
          distances[i] = o.getVertexPosition(i, scratch).applyMatrix4(o.matrixWorld).y - floor;
          min = Math.min(min, distances[i]);
        }
        let crossing = 0, below = 0, overTarget = 0;
        for (let i = 0; i < (geom.index?.count ?? distances.length); i += 3) {
          const a = distances[geom.index ? geom.index.getX(i) : i];
          const b = distances[geom.index ? geom.index.getX(i + 1) : i + 1];
          const c = distances[geom.index ? geom.index.getX(i + 2) : i + 2];
          const lo = Math.min(a, b, c), hi = Math.max(a, b, c);
          if (lo < 0 && hi > 0) crossing++;
          if (hi < 0) below++;
          if (lo < -.002) overTarget++;
        }
        result[o.name] = { min, crossing, below, overTarget };
      });
      return { floor, surfaces: result };
    },
  };
}
