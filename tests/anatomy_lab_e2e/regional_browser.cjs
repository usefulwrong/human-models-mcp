/** Exercise the actual viewer and measure point parity, load and animation performance. */
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");

const [origin, output, clip, variant, blender] = process.argv.slice(2);
const hardware = process.env.HMM_BROWSER_GPU === "1";
const gpuArgs = ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--disable-vulkan-surface"];
const softwareArgs = ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"];
const frames = [0, 27, 55, 83, 110];
const groups = { FMA7088: ["FJ2421", "FJ2433", "FJ2439"], FMA7309: ["FJ2453", "FJ2454", "FJ2458"],
  FMA7310: ["FJ2443", "FJ2444", "FJ2447"] };
const read = async path => JSON.parse(await fs.readFile(path));
const write = (path, data) => fs.writeFile(path, JSON.stringify(data, null, 2) + "\n");

async function memory(browser) {
  const cdp = await browser.newBrowserCDPSession();
  try {
    const { processInfo } = await cdp.send("SystemInfo.getProcessInfo");
    return await Promise.all(processInfo.map(async ({ id, type }) => {
      const status = await fs.readFile(`/proc/${id}/status`, "utf8").catch(() => "");
      return { id, type, rss_kib: Number(status.match(/^VmRSS:\s+(\d+)/m)?.[1]) || null };
    }));
  } finally {
    await cdp.detach();
  }
}

async function main() {
  await fs.mkdir(output, { recursive: true });
  const motion = await read(clip + "/motion.json");
  const reopen = await read(clip + "/render/organ-reopen.json");
  const cuda = await read(blender);
  const parts = Object.entries(cuda.parts).map(([fj, row]) => ({ fj, node: row.node, vertices: row.vertex_indices }));
  assert.equal(parts.length, variant === "batch" ? 19 : 11);
  const browser = await chromium.launch({ args: hardware ? gpuArgs : softwareArgs });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
  const page = await context.newPage();
  const pageErrors = [], external = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  page.on("request", req => {
    if (!req.url().startsWith(origin) && !req.url().startsWith("blob:")) external.push(req.url());
  });
  const paint = () => page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const seek = index => page.evaluate(i => window.hmmViewer.whole.seek(i), index);
  const layer = name => page.locator(`#whole-layers input[value="${name}"]`);
  const selector = page.getByLabel("Moving organ component");
  const capture = async name => {
    if (!hardware) return;
    await paint();
    await page.screenshot({ path: `${output}/${name}.png` });
  };
  const query = (operation, fields) => page.evaluate(async ({ operation, fields }) => {
    const response = await fetch("/api/query", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operation, ...fields }) });
    return response.json();
  }, { operation, fields });
  try {
    const start = performance.now();
    await page.goto(origin + "/?motion=whole");
    await selector.waitFor();
    await paint();
    const coldLoadMs = performance.now() - start;
    const renderer = await page.locator("#view").evaluate(canvas => {
      const gl = canvas.getContext("webgl2"), ext = gl.getExtension("WEBGL_debug_renderer_info");
      window.hmmViewer.render();
      const pixels = new Uint8Array(canvas.width * canvas.height * 4);
      gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      if (new Set(pixels).size < 32 || gl.getError() !== 0) throw Error("No visible WebGL frame");
      return gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
    });
    assert.match(renderer, hardware ? /NVIDIA.*Vulkan/i : /SwiftShader/i);
    assert.equal(await layer("SKIN").isDisabled(), true);
    assert.equal(await page.locator("#muscle-browser").isVisible(), true);
    assert.ok((await query("muscle.search", { run_id: motion.run_id, query: "PEC" })).count > 0);
    await layer("ORGANS").check();
    await layer("MUSCLES").uncheck();
    await page.getByLabel("Skeleton and muscle opacity").evaluate(input => {
      input.value = .24;
      input.dispatchEvent(new Event("input"));
    });
    const sample = await page.evaluate(async parts => {
      const whole = window.hmmViewer.whole;
      const poses = [];
      for (let i = 0; i <= 110; i++) {
        whole.seek(i);
        const frame = whole.status().frame;
        poses.push({ index: frame.state_index, sha: frame.state_sha256,
          parts: Object.fromEntries(parts.map(({ fj, node, vertices }) =>
            [fj, { matrix: whole.matrix(node), points: whole.sample(node, vertices) }])) });
        if (i % 25 === 0) await new Promise(requestAnimationFrame);
      }
      return poses;
    }, parts);
    const errorByPart = Object.fromEntries(parts.map(({ fj }) => [fj, { point_max_m: 0, matrix_max: 0 }]));
    const worldToGltf = ([x, y, z]) => [x, z, -y];
    for (const [i, saved] of sample.entries()) {
      const reopened = reopen.frames[i];
      assert.equal(saved.index, i);
      assert.equal(saved.sha, motion.frames[i].state_sha256);
      assert.equal(saved.sha, reopened.state_sha256);
      for (const [fj, row] of Object.entries(saved.parts)) {
        const errors = errorByPart[fj];
        for (const [j, actual] of row.points.entries()) {
          const expected = worldToGltf(reopened.world_points_m[fj][j]);
          errors.point_max_m = Math.max(errors.point_max_m, Math.hypot(...actual.map((x, k) => x - expected[k])));
        }
        for (let col = 0; col < 4; col++) {
          const m = reopened.world_matrices[fj];
          const expected = [...worldToGltf([m[0][col], m[1][col], m[2][col]]), m[3][col]];
          errors.matrix_max = Math.max(errors.matrix_max,
            ...expected.map((x, j) => Math.abs(x - row.matrix[col * 4 + j])));
        }
        assert.ok(errors.point_max_m < .0001 && errors.matrix_max < .0001, fj);
      }
    }
    const fps = await page.evaluate(async () => {
      const api = window.hmmViewer;
      const samples = [];
      let last;
      for (let frame = 0; frame <= 85; frame++) {
        const time = await new Promise(requestAnimationFrame);
        api.whole.seek(frame);
        if (frame > 5) samples.push(time - last);
        last = time;
      }
      const sorted = samples.toSorted((a, b) => a - b);
      return { fps: 1000 * samples.length / samples.reduce((a, b) => a + b),
        median_interval_ms: sorted[sorted.length >> 1], p95_interval_ms: sorted[Math.floor(.95 * sorted.length)],
        samples: sorted.length };
    });
    const mem = await memory(browser);
    for (const state of frames) {
      await seek(state);
      await capture(`aligned-${String(state).padStart(3, "0")}`);
    }
    const groupsCompared = {};
    if (variant === "batch") {
      await seek(55);
      for (const [fma, accepted] of Object.entries(groups)) {
        await selector.selectOption(fma);
        assert.match(await page.getByRole("region", { name: "Illustrative organ motion" }).innerText(),
          new RegExp(`${fma}.*PARTIAL.*3/.*static-only.*conflicts.*NOT_VALIDATED`, "s"));
        const batch = await query("whole.binding", { run_id: motion.run_id, state_index: 55, anatomy_id: fma });
        assert.deepEqual(batch.accepted_fj, accepted);
        assert.deepEqual(batch.organs.map(row => row.fj_id), accepted);
        assert.equal(batch.frame.state_sha256, sample[55].sha);
        const pose = batch.frame.source_m_to_world_m;
        for (const fj of accepted) for (let col = 0; col < 4; col++) {
          const expected = [...worldToGltf([pose[0][col], pose[1][col], pose[2][col]]), pose[3][col]];
          assert.ok(expected.every((x, row) => Math.abs(x - sample[55].parts[fj].matrix[col * 4 + row]) < .0001));
        }
        const details = page.getByText("Inspect catalog parts", { exact: true });
        if (await details.locator("..").getAttribute("open") === null) await details.click();
        await page.getByLabel("Catalog part").locator(`option[value="${accepted[0]}"]`).waitFor({ state: "attached" });
        await page.getByLabel("Catalog part").selectOption(accepted[0]);
        assert.match(await page.getByLabel("Catalog part").locator("..").innerText(), /EXACT_SOURCE_MATCH.*FMA.*BP/s);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        await page.evaluate(view => window.hmmViewer.whole.setCamera(view), cuda.closeups[fma].view);
        await capture(`${fma}-055`);
        groupsCompared[fma] = { accepted, total: batch.recorded_fj_count, frame: batch.frame, counts: batch.counts };
      }
      await selector.selectOption("FMA7088");
      await page.getByLabel("Catalog part").locator('option[value="FJ2438"]').waitFor({ state: "attached" });
      await page.getByLabel("Catalog part").selectOption("FJ2438");
      assert.match(await page.getByLabel("Catalog part").locator("..").innerText(), /CONFLICT.*BP21455.*BP22747/s);
    } else {
      await seek(55);
      await selector.selectOption("FMA7088");
      assert.match(await page.getByRole("region", { name: "Illustrative organ motion" }).innerText(), /PARTIAL.*1\/92/s);
    }
    const download = page.waitForEvent("download");
    await page.locator("#export").click();
    await (await download).saveAs(output + "/saved-view.json");
    const saved = await read(output + "/saved-view.json");
    assert.equal(saved.selected_fma, "FMA7088");
    assert.equal(saved.state_index, 55);
    await layer("ORGANS").uncheck();
    await capture("organs-hidden-055");
    await layer("SKELETON").uncheck();
    await layer("MUSCLES").check();
    await capture("muscles-055");
    await page.getByRole("button", { name: "Return to static atlas" }).click();
    await page.waitForFunction(() => window.hmmViewer.getScene().scene === "whole-anterior");
    if (await page.locator("#display").getAttribute("open") === null) await page.locator("#display summary").click();
    const overview = page.getByRole("button", { name: "Open atlas overview" });
    if (await overview.isVisible()) await overview.click();
    const skin = page.getByRole("checkbox", { name: "Skin", exact: true });
    await skin.waitFor();
    await skin.uncheck();
    await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length === 0);
    await skin.check();
    await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length > 0);
    await capture("static-skin");
    await page.locator("#import").setInputFiles(output + "/saved-view.json");
    await page.waitForFunction(() => window.hmmViewer.getScene().state_index === 55);
    const restored = await page.evaluate(() => window.hmmViewer.getScene());
    assert.deepEqual({ ...restored, camera: saved.camera }, saved);
    if (variant === "batch") {
      await page.setViewportSize({ width: 390, height: 844 });
      await selector.selectOption("FMA7310");
      const details = page.getByText("Inspect catalog parts", { exact: true });
      if (await details.locator("..").getAttribute("open") === null) await details.click();
      await page.getByLabel("Catalog part").locator('option[value="FJ2443"]').waitFor({ state: "attached" });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await capture("mobile-left-lung");
    }
    assert.deepEqual(external, []);
    assert.deepEqual(pageErrors, []);
    if (hardware && variant === "batch") {
      const movie = await browser.newContext({ viewport: { width: 1280, height: 800 },
        recordVideo: { dir: output, size: { width: 1280, height: 800 } } });
      const visible = await movie.newPage();
      await visible.goto(origin + "/?motion=whole");
      await visible.getByLabel("Moving organ component").waitFor();
      await visible.locator('#whole-layers input[value="ORGANS"]').check();
      await visible.locator('#whole-layers input[value="MUSCLES"]').uncheck();
      await visible.getByLabel("Skeleton and muscle opacity").evaluate(input => {
        input.value = .25;
        input.dispatchEvent(new Event("input"));
      });
      await visible.getByRole("button", { name: "Play", exact: true }).click();
      await visible.waitForFunction(() => window.hmmViewer.whole.status().frame.state_index === 110);
      await movie.close();
      await visible.video().saveAs(output + "/browser-session.webm");
    }
    const report = { renderer, coldLoadMs, fps, memory_processes_at_motion_rss: mem,
      summed_process_rss_kib: mem.reduce((total, row) => total + (row.rss_kib ?? 0), 0),
      frames: sample.length, organ_fj: parts.map(p => p.fj), error_by_part: errorByPart,
      max_point_error_m: Math.max(...Object.values(errorByPart).map(x => x.point_max_m)),
      groups: groupsCompared, glb_size: motion.artifacts["motion.glb"].bytes, external_requests: external.length,
      network_context: "Playwright shares the isolated server loopback namespace", saved_view: saved };
    await write(output + "/browser-qa.json", report);
    console.log(JSON.stringify(report));
  } finally {
    await context.close();
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
