/** Capture the release reel and muscle evidence from a provisioned local Anatomy Lab. */
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { createHash } = require("node:crypto");
const { chromium, devices } = require("playwright");
const plan = require("./full_anatomy_views.json");

const [origin, clip, output] = process.argv.slice(2);
const digest = bytes => createHash("sha256").update(bytes).digest("hex");
const layers = ["BODY", "SKELETON", "BP3D_BONES", "BP3D_MUSCLES", "ORGANS"];
const args = ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--disable-vulkan-surface"];
const paint = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => {
  window.hmmViewer.render();
  requestAnimationFrame(resolve);
})));

async function main() {
  const motionBytes = await fs.readFile(clip + "/motion.json");
  const motion = JSON.parse(motionBytes);
  const gate = { pushup_palms: "PASS", pushup_flat_palm: "FAIL" }[motion.scenario_id];
  assert.equal(motion.acceptance.full_pushup, gate);
  assert.equal(motion.acceptance.external_control, "USED");
  const shown = layers.filter(layer => motion.layers[layer]?.available);
  const view = { position: [1.40, 0.71, 1.98], target: [0.83, 0.28, 0], fov: 33, layers: shown };
  const browser = await chromium.launch({ args });
  const errors = [];
  const records = [];
  async function pageIn(options) {
    const page = await browser.newPage(options);
    page.on("pageerror", error => errors.push(error.message));
    page.on("requestfailed", request => errors.push(request.failure().errorText));
    page.on("response", response => { if (response.status() >= 400) errors.push(response.status()); });
    page.on("request", request => {
      if (!request.url().startsWith(origin + "/") && !request.url().startsWith("blob:")) errors.push("external request");
    });
    return page;
  }
  async function seek(page, frame) {
    await page.evaluate(index => window.hmmViewer.whole.seek(index), frame.state_index);
    await paint(page);
    assert.deepEqual(await page.evaluate(() => window.hmmViewer.whole.status().frame), frame);
  }
  async function capture(target, file, detail) {
    const bytes = await target.screenshot({ path: output + "/" + file });
    records.push({ file, bytes: bytes.length, sha256: digest(bytes), ...detail });
  }
  async function openMotion(page) {
    await page.goto(origin + "/?motion=whole");
    await page.waitForFunction(() => window.hmmViewer?.whole.status()?.frame.state_index === 0);
    assert.match(await page.locator("#viewport-title").innerText(), new RegExp(gate));
    assert.equal(await page.evaluate(() => window.hmmViewer.getScene().motion_sha256), digest(motionBytes));
  }
  try {
    await fs.mkdir(output, { recursive: true });
    const page = await pageIn({ viewport: { width: 1920, height: 1080 } });
    await openMotion(page);
    await page.evaluate(shown => {
      Object.assign(document.querySelector(".stage").style, {
        position: "fixed", inset: "0", height: "100vh", zIndex: "9",
      });
      for (const element of document.querySelectorAll(".stage-actions, .stage-footer, #whole-controls")) {
        element.style.visibility = "hidden";
      }
      for (const input of document.querySelectorAll("#whole-layer-options input:enabled")) {
        input.checked = shown.includes(input.value);
        input.dispatchEvent(new Event("change"));
      }
    }, shown);
    const canvas = page.locator("#view");
    const renderer = await canvas.evaluate(node => {
      const gl = node.getContext("webgl2");
      return gl.getParameter(gl.getExtension("WEBGL_debug_renderer_info").UNMASKED_RENDERER_WEBGL);
    });
    assert.match(renderer, /NVIDIA.*Vulkan/i);
    await page.evaluate(camera => window.hmmViewer.whole.setCamera(camera), view);
    assert.deepEqual((await page.evaluate(() => window.hmmViewer.whole.status().layers)).sort(), [...shown].sort());
    for (const frame of motion.frames) {
      await seek(page, frame);
      await capture(canvas, "state-" + String(frame.state_index).padStart(3, "0") + ".png",
        { state: frame.state_index, state_sha256: frame.state_sha256, time_s: frame.frame_time });
    }
    if (motion.layers.ORGANS.available) {
      await page.evaluate(() => {
        for (const input of document.querySelectorAll("#whole-layer-options input:enabled")) {
          input.checked = input.value === "ORGANS";
          input.dispatchEvent(new Event("change"));
        }
      });
      await page.evaluate(camera => window.hmmViewer.whole.setCamera(camera), plan.motion.thorax);
      await seek(page, motion.frames[55]);
      await capture(canvas, "thorax-055.png",
        { state: 55, state_sha256: motion.frames[55].state_sha256, presentation: "isolated illustrative components" });
    }
    await page.close();

    const staticPage = await pageIn({ viewport: { width: 1440, height: 900 } });
    await staticPage.goto(origin + "/?data=full");
    await staticPage.waitForFunction(() => Boolean(window.hmmViewer?.getScene()?.source_sha256));
    const ids = await staticPage.evaluate(async () => {
      const metadata = await (await fetch("./full/site/scenes.json")).json();
      const skin = Object.entries(metadata.parts).filter(([, part]) => part.layer === "skin").map(([fj]) => fj).sort();
      const scene = window.hmmViewer.getScene();
      window.hmmViewer.setScene({ ...scene, scene: "whole-anterior", visible_parts: skin, visible_layers: ["skin"],
        skin_opacity: 1 });
      return skin;
    });
    assert.equal(ids.length, 3);
    await paint(staticPage);
    assert.deepEqual((await staticPage.evaluate(() => window.hmmViewer.visibleFjIds())).sort(), ids);
    await capture(staticPage.locator("#view"), "reference-skin.png", { fj_ids: ids, presentation: "static-reference" });
    await staticPage.close();

    const scientific = {};
    for (const [key, options] of [["desktop", { viewport: { width: 1440, height: 900 } }], ["mobile", devices["Pixel 7"]]]) {
      const inspector = await pageIn(options);
      await openMotion(inspector);
      await seek(inspector, motion.frames[55]);
      await inspector.locator("#muscle-browser summary").click();
      await inspector.locator("#muscle-query").fill("PECM1_r");
      await inspector.locator("#muscle-search").evaluate(form => form.requestSubmit());
      await inspector.locator("#muscle-results").getByRole("button", { name: /PECM1_r/i }).first().click();
      const response = inspector.waitForResponse(async res => res.url().endsWith("/api/query") &&
        res.request().postDataJSON()?.operation === "muscle.timeseries" &&
        res.request().postDataJSON()?.metric === "force_N");
      await inspector.locator("#muscle-metric").selectOption("force_N");
      const receipt = await (await response).json();
      assert.equal(receipt.scientific_quantity.acceptance.full_pushup, gate);
      assert.deepEqual(receipt.state_indices, motion.frames.map(frame => frame.state_index));
      await inspector.waitForFunction(() => document.querySelector("#muscle-axes").textContent.includes("111 states"));
      assert.match(await inspector.locator("#muscle-value").innerText(), /#55.*2\.20 s.*exact pose/);
      await inspector.locator("#muscle-browser summary").click();
      await inspector.evaluate(() => window.scrollTo(0, 0));
      assert.equal(await inspector.evaluate(() => document.documentElement.scrollWidth), options.viewport.width);
      await paint(inspector);
      await capture(key === "mobile" ? inspector.locator("#muscle-inspector") : inspector, key + "-muscle.png",
        { state: 55, state_sha256: motion.frames[55].state_sha256, time_s: motion.frames[55].frame_time });
      scientific[key] = receipt;
      await inspector.close();
    }
    assert.deepEqual(scientific.desktop, scientific.mobile);
    assert.deepEqual(errors, []);
    await fs.writeFile(output + "/RELEASE_CAPTURE.json", JSON.stringify({
      renderer, motion_sha256: digest(motionBytes), run_id: motion.run_id,
      acceptance: motion.acceptance, view, records, scientific_quantity: scientific.desktop
    }, null, 2) + "\n");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
