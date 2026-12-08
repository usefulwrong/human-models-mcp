/** Capture the actual local Anatomy Lab at exact saved states. */
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium, devices } = require("playwright");
const plan = require("./full_anatomy_views.json");

const [origin, clip, output] = process.argv.slice(2);
const gpu = process.env.HMM_BROWSER_GPU === "1";
const gallery = process.env.HMM_BROWSER_MODE === "gallery";
const quick = gallery || ["probe", "positive"].includes(process.env.HMM_BROWSER_MODE);
const viewport = { width: 1440, height: 900 };
const args = gpu ? ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--disable-vulkan-surface"] :
  ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"];
const sha = bytes => createHash("sha256").update(bytes).digest("hex");
const saved = async file => {
  const bytes = await fs.readFile(path.join(output, file));
  return { file, bytes: bytes.length, sha256: sha(bytes) };
};

function frameCamera(view, state) {
  const { target_by_state: targets, ...camera } = view;
  const target = targets?.[state];
  if (!target) return camera;
  return { ...camera, target, position: camera.position.map((x, i) => x - camera.target[i] + target[i]) };
}

async function main() {
  const motionBytes = await fs.readFile(path.join(clip, "motion.json"));
  const motion = JSON.parse(motionBytes);
  const motionSha = sha(motionBytes);
  const reopened = await fs.readFile(path.join(clip, "render", "full-atlas-parity.json"))
    .then(bytes => JSON.parse(bytes)).catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
  await fs.mkdir(output, { recursive: true });
  const browser = await chromium.launch({ args });
  const records = [], pageErrors = [], externalRequests = [];
  const paint = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => {
    window.hmmViewer.render();
    requestAnimationFrame(resolve);
  })));
  const pageIn = async options => {
    const context = await browser.newContext({ viewport, ...options });
    const page = await context.newPage();
    page.on("pageerror", error => pageErrors.push(error.message));
    page.on("request", request => {
      const url = request.url();
      if (!url.startsWith(origin + "/") && !url.startsWith("blob:")) externalRequests.push(url);
    });
    return [page, context];
  };
  const go = async (page, mode) => {
    const start = performance.now();
    await page.goto(origin + (mode === "motion" ? "/?motion=whole" : "/?data=full"), { timeout: 30000 });
    await page.waitForFunction(mode => mode === "motion" ?
      window.hmmViewer?.whole.status()?.frame?.state_index === 0 :
      window.hmmViewer !== undefined && Boolean(window.hmmViewer.getScene()?.source_sha256), mode);
    await paint(page);
    return performance.now() - start;
  };
  const capture = async (page, tag, details, fullPage = false) => {
    await paint(page);
    const file = tag + ".png";
    const canvas = page.locator("#view");
    assert.ok(await canvas.evaluate(canvas => {
      const gl = canvas.getContext("webgl2");
      const pixels = new Uint8Array(canvas.width * canvas.height * 4);
      gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      return gl.getError() === gl.NO_ERROR && new Set(pixels).size >= 24;
    }), tag);
    await (fullPage ? page : canvas).screenshot({ path: path.join(output, file) });
    records.push({ ...details, ...await saved(file) });
  };
  async function useMotionView(page, view) {
    const shown = gallery ? ["BODY", "SKELETON", "BP3D_BONES", "BP3D_MUSCLES", "ORGANS"] : view.layers;
    for (const input of await page.locator("#whole-layers input").all()) {
      const layer = await input.getAttribute("value");
      if (motion.layers[layer]?.available && await input.isEnabled()) await input.setChecked(shown.includes(layer));
    }
    await page.getByLabel("Skeleton and muscle opacity").evaluate((input, opacity) => {
      input.value = opacity;
      input.dispatchEvent(new Event("input"));
    }, view.base_anatomy_opacity ?? 1);
    await page.evaluate(camera => window.hmmViewer.whole.setCamera(camera), view);
  }
  async function showFullAtlas(page) {
    const mode = page.locator("#whole-atlas-mode");
    if (!(await mode.count()) || !(await mode.isVisible())) return false;
    await mode.selectOption("all");
    for (const input of await page.locator("#whole-atlas-layers input").all()) await input.check();
    await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length === 3210);
    return true;
  }
  try {
    const [page, motionContext] = await pageIn();
    const firstFrameMs = await go(page, "motion");
    const renderer = await page.locator("#view").evaluate(canvas => {
      const context = canvas.getContext("webgl2");
      return context.getParameter(context.getExtension("WEBGL_debug_renderer_info").UNMASKED_RENDERER_WEBGL);
    });
    assert.match(renderer, gpu ? /NVIDIA.*Vulkan/i : /SwiftShader/i);
    assert.equal((await page.evaluate(() => window.hmmViewer.getScene())).motion_sha256, motionSha);
    const opened = await page.evaluate(async run_id => {
      const result = await fetch("/api/query", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ operation: "whole.open", run_id }) });
      return result.json();
    }, motion.run_id);
    assert.equal(opened.status, "ok");
    const skinned = Object.values(opened.skinning_bindings?.objects ?? {});
    const parity = [];
    const blenderParity = [];
    if (reopened) {
      assert.equal(reopened.motion_sha256, motionSha);
      assert.equal(reopened.probes.length, opened.source_coverage.counts.rigged_fj ?? opened.source_coverage.counts.animated_fj);
      for (const {state_index: frame} of motion.frames) {
        const samples = reopened.frames[frame];
        assert.equal(samples.state_sha256, motion.frames[frame].state_sha256);
        const error = await page.evaluate(({frame, probes, expected}) => {
          const viewer = window.hmmViewer.whole;
          viewer.seek(frame);
          let maximum = 0;
          for (const [i, {node, indices}] of probes.entries()) {
            for (const [j, [x, y, z]] of viewer.sample(node, indices).entries()) {
              const [a, b, c] = expected[i][j];
              maximum = Math.max(maximum, Math.hypot(x - a, -z - b, y - c));
            }
          }
          return maximum;
        }, {frame, probes: reopened.probes, expected: samples.dynamic});
        assert.ok(error < reopened.tolerance_m, [frame, error]);
        blenderParity.push({frame, max_m: error, source_fj: reopened.probes.length});
      }
    }
    for (const frame of plan.states) {
      const error = await page.evaluate(async ({frame, objects, runId}) => {
        const viewer = window.hmmViewer.whole;
        viewer.seek(frame);
        let maximum = 0;
        for (const object of objects) {
          const response = await fetch("/api/query", {method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({operation: "whole.binding", run_id: runId, anatomy_id: object.fj_id, state_index: frame})});
          const receipt = await response.json();
          if (receipt.frame.state_index !== frame || receipt.moving_position.status !== "AVAILABLE" ||
              receipt.scientific_quantities.status !== "UNAVAILABLE") throw new Error("Invalid source visualization evidence");
          const points = viewer.sample(object.node, object.indices);
          for (const [[x, y, z], [a, b, c]] of points.map((p, i) => [p, receipt.moving_position.values_m[i]])) {
            maximum = Math.max(maximum, Math.hypot(x - a, -z - b, y - c));
          }
        }
        return maximum;
      }, {frame, objects: skinned, runId: motion.run_id});
      assert.ok(error < .0001, [frame, error]);
      parity.push({frame, max_m: error, source_fj: skinned.length});
    }
    for (const [name, view] of Object.entries(plan.motion)) {
      if (quick && name !== "full-anatomy") continue;
      await useMotionView(page, view);
      for (const state of plan.states) {
        const positioned = frameCamera(view, state);
        await page.evaluate(camera => window.hmmViewer.whole.setCamera(camera), positioned);
        const scene = await page.evaluate(state => {
          window.hmmViewer.whole.seek(state);
          return window.hmmViewer.whole.status();
        }, state);
        assert.equal(scene.frame.state_sha256, motion.frames[state].state_sha256);
        if (!gallery) assert.deepEqual([...scene.layers].sort(), view.layers.filter(layer => motion.layers[layer]?.available).sort());
        else assert.ok(!scene.layers.includes("MUSCLES") && scene.layers.includes("BP3D_MUSCLES"));
        await capture(page, `motion-${name}-${String(state).padStart(3, "0")}`,
          { view: { ...positioned, layers: scene.layers }, state, state_sha256: scene.frame.state_sha256,
            presentation: "saved-motion" });
      }
    }
    await useMotionView(page, plan.motion["full-anatomy"]);
    if (!quick && await showFullAtlas(page)) {
      await page.evaluate(() => window.hmmViewer.whole.seek(55));
      await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length === 3210);
      const ids = await page.evaluate(() => window.hmmViewer.visibleFjIds().sort());
      await capture(page, "motion-and-reference-055", { presentation: "saved-motion-and-static-reference",
        state: 55, state_sha256: motion.frames[55].state_sha256, full_atlas_ids_sha256: sha(JSON.stringify(ids)),
        atlas_count: ids.length, view: await page.evaluate(() => window.hmmViewer.getScene()) }, true);
      if (opened.source_coverage && motion.layers.BP3D_BONES?.available) {
        await page.locator("#whole-coverage summary").click();
        await page.locator("#whole-coverage-search input[name=query]").fill("FJ3159");
        await page.locator("#whole-coverage-search button[type=submit]").click();
        await page.locator('#whole-coverage-results button[data-fj="FJ3159"]').click();
        await page.waitForFunction(() => /RIGID_FOLLOW_ILLUSTRATIVE/.test(
          document.getElementById("constituent-info").textContent));
        const detail = await page.locator("#constituent-info").innerText();
        assert.match(detail, /FJ3159/);
        assert.match(detail, /lumbar2/);
        await page.locator("#mesh-panel").scrollIntoViewIfNeeded();
        await capture(page, "original-fj3159-055", { presentation: "original-source-inspection",
          state: 55, state_sha256: motion.frames[55].state_sha256, original_fj: "FJ3159", detail }, true);
        await page.locator("#whole-atlas-mode").selectOption("dynamic");
        await page.locator("#whole-coverage-search input[name=query]").fill("FJ2810");
        await page.locator("#whole-coverage-search button[type=submit]").click();
        await page.locator('#whole-coverage-results button[data-fj="FJ2810"]').click();
        await page.waitForFunction(() => window.hmmViewer.whole.status().mode === "static" &&
          window.hmmViewer.visibleFjIds().includes("FJ2810"));
        await capture(page, "selected-reference-only-skin", {presentation: "static-source-inspection", original_fj: "FJ2810"}, true);
      }
    }
    await motionContext.close();

    if (!quick) {
      const [reference, staticContext] = await pageIn();
      await go(reference, "static");
      const metadata = await reference.evaluate(async () => (await fetch("./full/site/scenes.json")).json());
      assert.equal(Object.keys(metadata.parts).length, 3210);
      const referenceScene = await reference.evaluate(() => window.hmmViewer.getScene());
      for (const [name, view] of Object.entries(plan.static)) {
        const ids = Object.entries(metadata.parts).filter(([, part]) => view.layers.includes(part.layer))
          .map(([fj]) => fj).sort();
        const camera = { ...referenceScene.camera, position: view.position, target: view.target, fov_degrees: view.fov };
        await reference.evaluate(scene => window.hmmViewer.setScene(scene), { ...referenceScene,
          scene: "whole-anterior", visible_parts: ids, visible_layers: view.layers, camera, skin_opacity: .16 });
        const visible = await reference.evaluate(() => window.hmmViewer.visibleFjIds().sort());
        assert.deepEqual(visible, ids);
        await capture(reference, "reference-" + name, { view, state: null, presentation: "static-reference",
          visible_fj_sha256: sha(JSON.stringify(ids)), visible_fj_count: ids.length });
      }
      await staticContext.close();

      const [mobile, phone] = await pageIn(devices["Pixel 7"]);
      await go(mobile, "motion");
      await mobile.evaluate(() => window.hmmViewer.whole.seek(55));
      assert.equal(await mobile.evaluate(() => window.hmmViewer.whole.status().mode), "dynamic");
      await capture(mobile, "mobile-motion-055", {state: 55, presentation: "mobile-emulation"}, true);
      await phone.close();
    }

    const [sweep, videoContext] = await pageIn({ recordVideo: {
      dir: output, size: { width: 1280, height: 800 } } });
    await go(sweep, "motion");
    await useMotionView(sweep, plan.motion["full-anatomy"]);
    assert.equal(await sweep.evaluate(() => window.hmmViewer.whole.status().mode), "dynamic");
    await sweep.locator("#whole-play").click();
    await sweep.waitForFunction(() => window.hmmViewer.whole.status().frame.state_index === 110, null, { timeout: 30000 });
    await videoContext.close();
    const raw = await sweep.video().path();
    await fs.rename(raw, path.join(output, "browser-sweep.webm"));
    assert.deepEqual(pageErrors, []);
    assert.deepEqual(externalRequests, []);
    const report = { renderer, viewport, first_frame_ms: firstFrameMs, motion_sha256: motionSha,
      source_coverage_sha256: opened.source_coverage?.ledger_sha256 ?? null,
      run_id: motion.run_id, acceptance: motion.acceptance, states: plan.states, records, browser_mcp_parity: parity,
      browser_blender_parity: blenderParity,
      video: { ...await saved("browser-sweep.webm"), static_atlas_visible: false },
      page_errors: pageErrors, external_requests: externalRequests };
    await fs.writeFile(path.join(output, "BROWSER_VISUAL.json"), JSON.stringify(report, null, 2) + "\n");
    console.log(JSON.stringify({ renderer, firstFrameMs, screenshots: records.length, video: report.video }));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
