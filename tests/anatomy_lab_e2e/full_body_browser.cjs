/** Real Chromium replay, coverage discovery, display and reopened Blender parity. */
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");

const [origin, output, motionPath, parityPath] = process.argv.slice(2);
const hardware = process.env.HMM_BROWSER_GPU !== "0";
const gpuArgs = ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--disable-vulkan-surface"];
const cpuArgs = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"];
const basis = ([x, y, z]) => [x, z, -y];
const read = async path => JSON.parse(await fs.readFile(path));
const report = {};

async function main() {
  await fs.mkdir(output, { recursive: true });
  const motion = await read(motionPath);
  const reference = parityPath ? await read(parityPath) : null;
  const browser = await chromium.launch({ args: hardware ? gpuArgs : cpuArgs });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
  const page = await context.newPage();
  const pageErrors = [], publicRequests = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  page.on("request", request => {
    if (!request.url().startsWith(origin + "/") && !request.url().startsWith("blob:")) publicRequests.push(request.url());
  });
  const stats = () => page.evaluate(() => window.hmmViewer.stats());
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const toggle = (layer, on) => page.locator(`#whole-layer-options input[value="${layer}"]`).setChecked(on);
  const atlasLayer = layer => page.locator(`#whole-atlas-layers input[value="${layer}"]`);
  const mode = page.locator("#whole-atlas-mode");
  const status = page.locator("#whole-atlas-status");
  const cdp = await browser.newBrowserCDPSession();
  const gpu = await cdp.send("SystemInfo.getInfo");
  async function memory() {
    const { processInfo } = await cdp.send("SystemInfo.getProcessInfo");
    return Promise.all(processInfo.map(async ({ id, type }) => {
      const status = await fs.readFile(`/proc/${id}/status`, "utf8").catch(() => "");
      return { id, type, peak_rss_kib: Number(status.match(/^VmHWM:\s+(\d+)/m)?.[1]) || null };
    }));
  }
  async function benchmark(synchronize = false) {
    return page.evaluate(async synchronize => {
      const intervals = [];
      let previous;
      const gl = document.querySelector("#view").getContext("webgl2");
      const viewer = window.hmmViewer;
      for (let frame = 0; frame <= (synchronize ? 35 : 90); frame++) {
        const next = await new Promise(requestAnimationFrame);
        viewer.whole.seek(frame);
        if (synchronize) {
          viewer.render();
          gl.finish();
        }
        if (frame > 5) intervals.push(next - previous);
        previous = next;
      }
      intervals.sort((a, b) => a - b);
      return { fps: 1000 * intervals.length / intervals.reduce((a, b) => a + b),
        p50_ms: intervals[intervals.length >> 1], p95_ms: intervals[Math.floor(intervals.length * .95)],
        sample_count: intervals.length };
    }, synchronize);
  }
  try {
    const before = performance.now();
    await page.goto(origin + "/?motion=whole");
    await page.waitForFunction(() => window.hmmViewer?.whole.status()?.frame.state_index === 0, undefined, { timeout: 90000 });
    await paint();
    report.time_to_first_frame_ms = performance.now() - before;
    report.renderer = await page.locator("#view").evaluate(canvas => {
      const gl = canvas.getContext("webgl2"), ext = gl.getExtension("WEBGL_debug_renderer_info");
      window.hmmViewer.render();
      const pixels = new Uint8Array(canvas.width * canvas.height * 4);
      gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      if (new Set(pixels).size < 32 || gl.getError() !== 0) throw new Error("No visible WebGL frame");
      return gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
    });
    assert.match(report.renderer, hardware ? /NVIDIA.*Vulkan/i : /SwiftShader/i);
    report.gpu = gpu.gpu;
    report.motion_glb_bytes = motion.artifacts["motion.glb"].bytes;
    report.run_id = motion.run_id;
    report.acceptance = motion.acceptance;
    for (const key of ["full_pushup", "four_supports", "stationary_supports", "numerical_bounds"]) {
      assert.equal(motion.acceptance[key], "FAIL");
    }
    report.dynamic = { ...await benchmark(), ...(hardware && { synchronized: await benchmark(true) }),
      render: await stats(), processes: await memory() };
    await page.evaluate(() => window.hmmViewer.whole.seek(55));
    await paint();
    await page.screenshot({ path: `${output}/dynamic-055.png` });
    if (reference) {
      if (motion.layers.BP3D_BONES?.available) await toggle("BP3D_BONES", true);
      await toggle("ORGANS", true);
      const { probes, static_probes: staticProbes, frames } = reference;
      const sourceIds = new Set(reference.static_fj);
      assert.equal(sourceIds.size, 3210);
      await mode.selectOption("all");
      for (const layer of new Set(staticProbes.map(row => row.layer))) await atlasLayer(layer).check();
      await status.filter({ hasText: "3210 static FJ visible" }).waitFor({ timeout: 180000 });
      const visible = await page.evaluate(() => window.hmmViewer.visibleFjIds());
      assert.deepEqual(new Set(visible), sourceIds);
      await paint();
      report.full = { ...await benchmark(), ...(hardware && { synchronized: await benchmark(true) }),
        render: await stats(), processes: await memory(), static_objects: visible.length };
      await page.evaluate(() => window.hmmViewer.whole.seek(55));
      await paint();
      await page.screenshot({ path: `${output}/all-055.png` });
      const browserFrames = await page.evaluate(({ probes, staticProbes }) => {
        const whole = window.hmmViewer.whole;
        const all = [];
        for (let frame = 0; frame < 111; frame++) {
          whole.seek(frame);
          all.push({ state_sha256: whole.status().frame.state_sha256,
            dynamic: probes.map(row => whole.sample(row.node, row.indices)),
            dynamic_matrices: probes.map(row => whole.matrix(row.node)),
            static: staticProbes.map(row => row.indices.map(index => whole.staticSample(row.fj_id, index))) });
        }
        return all;
      }, { probes, staticProbes });
      let maximum = 0, matrixMaximum = 0;
      for (const [i, frame] of browserFrames.entries()) {
        assert.equal(frame.state_sha256, frames[i].state_sha256);
        assert.equal(frame.state_sha256, motion.frames[i].state_sha256);
        for (const key of ["dynamic", "static"]) for (const [j, points] of frame[key].entries()) {
          for (const [k, point] of points.entries()) {
            maximum = Math.max(maximum, Math.hypot(...basis(frames[i][key][j][k]).map((n, axis) => n - point[axis])));
            assert.ok(maximum <= .0001, `points differ at frame ${i}, ${key} row ${j}`);
          }
        }
        for (const [j, actual] of frame.dynamic_matrices.entries()) {
          const source = frames[i].dynamic_matrices[j];
          for (let column = 0; column < 4; column++) {
            const expected = [...basis(source.map(row => row[column])), source[3][column]];
            matrixMaximum = Math.max(matrixMaximum,
              ...expected.map((value, row) => Math.abs(actual[column * 4 + row] - value)));
          }
          assert.ok(matrixMaximum <= .0001, `matrices differ at frame ${i}, row ${j}`);
        }
      }
      report.parity = { frames: browserFrames.length, static_layers: staticProbes.map(row => row.layer),
        dynamic_original_fj: probes.length, maximum_error_m: maximum, maximum_matrix_component_error: matrixMaximum,
        tolerance_m: .0001 };
      const staticRow = staticProbes.find(row => row.layer === "skin");
      const details = page.locator("#whole-coverage");
      await details.locator("summary").click();
      await details.locator('input[name="query"]').fill(staticRow.fj_id);
      await details.getByRole("button", { name: "Find source objects" }).click();
      const result = details.locator(`button[data-fj="${staticRow.fj_id}"]`);
      await result.click();
      await page.locator("#constituent-info").filter({ hasText: "STATIC_REFERENCE" }).waitFor();
      await mode.selectOption("static");
      await status.filter({ hasText: "3210 static FJ visible" }).waitFor();
      await paint();
      await page.screenshot({ path: `${output}/static-110.png` });
      const download = page.waitForEvent("download");
      await page.locator("#export").click();
      const viewPath = `${output}/saved-view.json`;
      await (await download).saveAs(viewPath);
      const saved = await read(viewPath);
      assert.equal(saved.state_index, 110);
      assert.equal(saved.atlas_context.mode, "static");
      assert.equal(saved.atlas_context.selected_fj, staticRow.fj_id);
      await mode.selectOption("dynamic");
      assert.deepEqual(await page.evaluate(() => window.hmmViewer.visibleFjIds()), []);
      await page.locator("#import").setInputFiles(viewPath);
      await status.filter({ hasText: "3210 static FJ visible" }).waitFor();
      const reopened = await page.evaluate(() => window.hmmViewer.getScene());
      assert.equal(reopened.motion_sha256, saved.motion_sha256);
      assert.equal(reopened.state_index, saved.state_index);
      assert.deepEqual(reopened.atlas_context, saved.atlas_context);
      report.full_saved_view_reopen = true;

      const stale = { ...saved, atlas_context: { ...saved.atlas_context, source_mesh_inventory_sha256: "0".repeat(64) } };
      await page.locator("#import").setInputFiles({ name: "stale.json", mimeType: "application/json",
        buffer: Buffer.from(JSON.stringify(stale)) });
      await page.locator("#message").filter({ hasText: /atlas|inventory/i }).waitFor();
      assert.deepEqual(await page.evaluate(() => window.hmmViewer.getScene().atlas_context), saved.atlas_context);
      const { atlas_context: ignored, ...legacyView } = saved;
      await page.locator("#import").setInputFiles({ name: "legacy.json", mimeType: "application/json",
        buffer: Buffer.from(JSON.stringify(legacyView)) });
      await page.waitForFunction(() => window.hmmViewer.getScene().state_index === 110 &&
        window.hmmViewer.whole.status().mode === "dynamic");
      report.rejects_stale_inventory = true;
      report.reopens_legacy_view = true;
    }
    if (process.env.HMM_BROWSER_FAULT_TEST === "1") {
      const manifestResponse = await page.request.get(`${origin}/full/site/packs/manifest.json`);
      const metadataResponse = await page.request.get(`${origin}/full/site/scenes.json`);
      const { packs } = await manifestResponse.json(), { parts } = await metadataResponse.json();
      const [name] = Object.entries(packs).find(([, row]) => row.parts.some(fj => parts[fj].layer === "bone"));
      const url = `${origin}/api/pack/${name}/${packs[name].sha256}`;
      await page.route(url, route => route.abort());
      await mode.selectOption("all");
      await status.filter({ hasText: `Atlas asset ${name} failed to load` }).waitFor({ timeout: 120000 });
      const surviving = await page.evaluate(() => window.hmmViewer.visibleFjIds());
      assert.ok(surviving.length > 0 && !surviving.some(id => packs[name].parts.includes(id)));
      await page.unroute(url);
      await mode.selectOption("dynamic");
      await mode.selectOption("all");
      const expected = Object.values(parts).filter(row => ["bone", "organ"].includes(row.layer)).length;
      await status.filter({ hasText: `${expected} static FJ visible` }).waitFor({ timeout: 120000 });
      report.pack_fault = { unavailable_pack: name, surviving_fj: surviving.length, recovered_fj: expected };
    }
    assert.deepEqual(pageErrors, []);
    assert.deepEqual(publicRequests, []);
    report.status = "PASS";
  } finally {
    report.page_errors = pageErrors;
    report.external_requests = publicRequests;
    await fs.writeFile(`${output}/browser-evidence.json`, JSON.stringify(report, null, 2) + "\n");
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
