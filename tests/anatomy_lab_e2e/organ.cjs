/** Playwright parity for published BodyParts3D nodes, including a static round trip. */
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");

const [origin, output, clip, selected = "FJ1759"] = process.argv.slice(2);
const gpu = process.env.HMM_BROWSER_GPU === "1";
const args = gpu ? ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--disable-vulkan-surface"]
  : ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"];

async function main() {
  await fs.mkdir(output, { recursive: true });
  const binding = JSON.parse(await fs.readFile(clip + "/bindings.json"));
  const regional = selected === "FJ1759" ? null : JSON.parse(await fs.readFile(clip + "/anatomy-regions.json"));
  const regions = [binding, ...(regional?.regions ?? [])];
  const parts = regions.flatMap(region => region.organs);
  const poses = new Map(regions.flatMap(region => region.organs.map(row => [row.fj_id, region.frames])));
  const chosen = parts.find(row => row.fj_id === selected);
  const reopened = JSON.parse(await fs.readFile(clip + "/render/organ-reopen.json"));
  const asset = await fs.readFile(clip + "/motion.glb");
  const jsonSize = asset.readUInt32LE(12);
  const doc = JSON.parse(asset.subarray(20, 20 + jsonSize));
  const checks = parts.map(row => {
    const primitive = doc.meshes[doc.nodes[row.node].mesh].primitives[0];
    const indices = doc.accessors[primitive.indices], view = doc.bufferViews[indices.bufferView];
    const offset = 28 + jsonSize + view.byteOffset;
    const read = indices.componentType === 5123 ? i => asset.readUInt16LE(offset + i * 2)
      : i => asset.readUInt32LE(offset + i * 4);
    const used = [...new Set(Array.from({ length: indices.count }, (_, i) => read(i)))].sort((a, b) => a - b);
    return { ...row, controls: Array.from({ length: 7 }, (_, i) => used[Math.floor(i * (used.length - 1) / 6)]) };
  });
  const browser = await chromium.launch({ args, headless: process.env.HMM_HEADED !== "1" });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true,
    ...(gpu ? { recordVideo: { dir: output, size: { width: 1280, height: 800 } } } : {}) });
  const page = await context.newPage();
  const faults = [], external = [];
  page.on("pageerror", error => faults.push(error.message));
  page.on("request", request => {
    if (!request.url().startsWith(origin) && !request.url().startsWith("blob:")) external.push(request.url());
  });
  const painted = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const capture = async name => {
    if (gpu) {
      await painted();
      await page.screenshot({ path: output + "/" + name + ".png" });
    }
  };
  const seek = i => page.evaluate(i => {
    const input = document.getElementById("whole-timeline");
    input.value = i;
    input.dispatchEvent(new Event("input"));
  }, i);
  const layer = name => page.locator('#whole-layers input[value="' + name + '"]');
  const organ = page.getByLabel("Moving organ component");
  const panel = page.getByRole("region", { name: "Illustrative organ motion" });
  try {
    const start = Date.now();
    await page.goto(origin + "/?motion=whole");
    await organ.waitFor();
    await painted();
    const firstMs = Date.now() - start;
    const renderer = await page.locator("#view").evaluate(canvas => {
      const gl = canvas.getContext("webgl2"), ext = gl.getExtension("WEBGL_debug_renderer_info");
      window.hmmViewer.render();
      const pixels = new Uint8Array(canvas.width * canvas.height * 4);
      gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      if (new Set(pixels).size < 32 || gl.getError() !== 0) throw Error("No visible rendered WebGL frame");
      return gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
    });
    assert.match(renderer, gpu ? /NVIDIA.*Vulkan/i : /SwiftShader/i);
    assert.equal(await layer("SKIN").isDisabled(), true);
    await seek(55);
    await capture("side-baseline-organ-layer-off");
    const organShowStarted = Date.now();
    await layer("ORGANS").check();
    await painted();
    const organShowMs = Date.now() - organShowStarted;
    await capture("side-rigid-organ-layer-on");
    if (regional) {
      await organ.selectOption(chosen.composite_fma);
      assert.match(await panel.innerText(), /Heart.*FMA7088.*PARTIAL.*1\/92/s);
      assert.equal((await page.evaluate(() => window.hmmViewer.getScene())).selected_fma, chosen.composite_fma);
      assert.equal(await page.locator("#muscle-browser").isVisible(), true);
      const matched = await page.evaluate(async () => {
        const run_id = window.hmmViewer.getScene().run_id;
        const response = await fetch("/api/query", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({operation: "muscle.search", query: "PEC", run_id})});
        return response.json();
      });
      assert.equal(matched.status, "ok");
      await layer("MUSCLES").uncheck();
      await layer("SKELETON").uncheck();
      assert.ok(!(await page.evaluate(() => window.hmmViewer.getScene())).layers.includes("SKELETON"));
      await layer("SKELETON").check();
      await page.getByLabel("Only selected organ").check();
      for (const index of [0, 27, 55, 83, 110]) {
        await seek(index);
        await capture(`matched-state-${String(index).padStart(3, "0")}`);
      }
      await seek(55);
      await layer("MUSCLES").check();
    }
    await organ.selectOption(selected);
    assert.match(await panel.innerText(), new RegExp(`${selected}.*${chosen.fma_id}.*RIGID_FOLLOW_ILLUSTRATIVE.*NOT_VALIDATED`, "s"));
    if (regional) await layer("MUSCLES").uncheck();
    await page.getByLabel("Only selected organ").check();
    await page.getByRole("button", { name: "Focus selected organ" }).click();
    if (!regional) await page.getByLabel("Only selected organ").uncheck();
    await page.getByLabel("Skeleton and muscle opacity").evaluate(slider => {
      slider.value = .2;
      slider.dispatchEvent(new Event("input"));
    });
    await capture(regional ? "thorax-bottom-faded" : "head-lateral-bottom-faded");
    const fixed = await page.evaluate(() => window.hmmViewer.getScene().camera);
    const seekMs = [];
    for (const index of [0, 27, 55, 83, 110]) {
      const start = Date.now();
      await seek(index);
      await painted();
      seekMs.push(Date.now() - start);
      assert.deepEqual(await page.evaluate(() => window.hmmViewer.getScene().camera), fixed);
    }
    const actual = await page.evaluate(({ checks, count }) => {
      const api = window.hmmViewer.whole;
      return Array.from({ length: count }, (_, i) => {
        api.seek(i);
        return { frame: api.status().frame, parts: checks.map(row => ({
          matrix: api.matrix(row.node), points: api.sample(row.node, row.controls)
        })) };
      });
    }, { checks, count: binding.frames.length });
    let maxPointM = 0, maxMatrixComponent = 0;
    for (const [i, result] of actual.entries()) {
      assert.equal(result.frame.state_index, i);
      assert.equal(result.frame.state_sha256, binding.frames[i].state_sha256);
      const b = reopened.frames[i];
      for (const [j, part] of result.parts.entries()) {
        const fj = checks[j].fj_id;
        const axis = [0, 2, 1, 3], sign = [1, 1, -1, 1];
        for (let row = 0; row < 4; row++) for (let column = 0; column < 4; column++) {
          const expected = poses.get(fj)[i].source_m_to_world_m[axis[row]][column] * sign[row];
          maxMatrixComponent = Math.max(maxMatrixComponent, Math.abs(part.matrix[column * 4 + row] - expected),
            Math.abs(b.world_matrices[fj][axis[row]][column] * sign[row] - expected));
        }
        for (const [k, p] of part.points.entries()) {
          const [x, y, z] = b.world_points_m[fj][k];
          maxPointM = Math.max(maxPointM, Math.hypot(p[0] - x, p[1] - z, p[2] + y));
        }
      }
    }
    assert.ok(maxPointM < .0001 && maxMatrixComponent < .0001, JSON.stringify({ maxPointM, maxMatrixComponent }));
    await seek(55);
    const oblique = { ...fixed, position: fixed.target.map((x, i) => x + [.19, .09, .33][i]) };
    await page.evaluate(view => window.hmmViewer.whole.setCamera(view), oblique);
    await capture(regional ? "thorax-oblique-bottom-faded" : "head-oblique-bottom-faded");
    await page.evaluate(view => window.hmmViewer.whole.setCamera(view), fixed);
    const download = page.waitForEvent("download");
    await page.locator("#export").click();
    await (await download).saveAs(output + "/saved-view.json");
    const saved = JSON.parse(await fs.readFile(output + "/saved-view.json"));
    assert.equal(saved.state_index, 55);
    assert.equal(saved.selected_fj, selected);
    if (regional) assert.equal(saved.selected_fma, chosen.composite_fma);
    await layer("ORGANS").uncheck();
    assert.ok(!(await page.evaluate(() => window.hmmViewer.getScene())).layers.includes("ORGANS"));
    await capture(regional ? "thorax-bottom-organ-layer-off" : "head-lateral-bottom-organ-layer-off");
    await page.getByRole("button", { name: "Return to static atlas" }).click();
    await page.waitForFunction(() => window.hmmViewer.getScene().scene === "whole-anterior");
    assert.equal(await panel.isVisible(), false);
    await capture("same-session-static-atlas");
    if (regional) {
      if (await page.locator("#display").getAttribute("open") === null) await page.locator("#display summary").click();
      const overview = page.getByRole("button", {name: "Open atlas overview"});
      if (await overview.isVisible()) await overview.click();
      const skin = page.getByRole("checkbox", {name: "Skin", exact: true});
      await skin.waitFor();
      await skin.uncheck();
      await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length === 0);
      await skin.check();
      await page.waitForFunction(() => window.hmmViewer.visibleFjIds().length > 0);
      await painted();
      await capture("static-atlas-skin");
    }
    await page.locator("#import").setInputFiles(output + "/saved-view.json");
    await page.waitForFunction(() => window.hmmViewer.getScene().state_index === 55);
    const restored = await page.evaluate(() => window.hmmViewer.getScene());
    assert.deepEqual({ ...restored, camera: saved.camera }, saved);
    assert.equal(restored.camera.fov, saved.camera.fov);
    for (const key of ["position", "target"]) for (let i = 0; i < 3; i++) {
      assert.ok(Math.abs(restored.camera[key][i] - saved.camera[key][i]) < 1e-8);
    }
    await page.locator("#whole-camera").selectOption("side");
    await seek(0);
    await page.getByLabel("Skeleton and muscle opacity").evaluate(slider => {
      slider.value = .35;
      slider.dispatchEvent(new Event("input"));
    });
    await page.getByRole("button", { name: "Play", exact: true }).click();
    await page.waitForFunction(() => window.hmmViewer.whole.status().frame.state_index === 110);
    await capture("side-rigid-final");
    assert.deepEqual(external, []);
    assert.deepEqual(faults, []);
    const peakCgroupBytes = await fs.readFile("/sys/fs/cgroup/memory.peak", "utf8")
      .then(Number).catch(() => null);
    const receipt = { status: "PASS", renderer, firstMs, organShowMs, seekMs, maxPointM, maxMatrixComponent,
      frames: binding.frames.length, externalRequests: external.length, saved, oblique, peakCgroupBytes,
      controls: checks };
    await fs.writeFile(output + "/browser-organ.json", JSON.stringify(receipt, null, 2) + "\n");
    console.log(JSON.stringify(receipt));
  } finally {
    await context.close();
    if (gpu && page.video()) await page.video().saveAs(output + "/browser-session.webm");
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
