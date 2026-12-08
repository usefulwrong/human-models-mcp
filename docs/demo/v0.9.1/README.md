# Experimental flat-palm visual passport

The static reference and the moving scene are separate views. The recorded
motion uses the saved `pushup_flat_palm` experiment
`23945f13-419c-4ce4-b12d-c08458cd9ad2` with external joint assistance.
Its distributed palm-and-digit check passed. **Full push-up, four supports,
stationary supports and numerical bounds failed.** Muscle-only movement
remains `NOT_ACHIEVED` and human experimental validation `NOT_VALIDATED`.
[Original run passport](../scientific_manifest.json) · [Contact model](../../CONTACT_MODEL_AND_LIMITATIONS.md)

## Static atlas

[![Six separate static views of the skeleton, muscles, organs, vessels, nervous system and skin.](static-layers.jpg)](static-layers.jpg)

BodyParts3D 4.3 provides 3,210 original FJ surfaces in the local reference
atlas. The layer views show subsets. The skin display layer contains three
reference objects: skin (FJ2810), hair of head (FJ2813) and skin of umbilicus
(FJ7443). The complete authored 4.3i inference
graph remains unverified. [Provision and open the Explorer](../../V09_ANATOMY_LAB.md#install-the-atlas)

## Experimental flat-palm replay

[Watch or download the 25 Hz WebM](flat-palm.webm) ·
[Right hand with contact overlays](../hand-right.png) ·
[Left hand with contact overlays](../hand-left.png)

The video displays all 111 saved states once each, from time 0 to 4.4 s.
The one-frame hold gives an encoded duration of 4.44 s. The camera is
fixed while the saved model moves. The 43 moving original BodyParts3D
surfaces comprise 13 bones, 11 illustratively skinned muscles, six organ
components, 10 nervous components and three venous components. The
model-native skeleton is a separate layer. The original pectoralis and
whole heart and lung surfaces stay in the static reference. Optional
MyoSuite and Z-Anatomy display surfaces are hidden in this reel. Two
illustrative extensor indicis surfaces that penetrated the floor were
already excluded in the scene. The model states, floor and acceptance
flags retain their saved values. [Coverage and exclusions](../../MOVING_ATLAS.md) ·
[Contact close-up evidence](../README.md#visible-geometry-and-contact)

## Muscle and contact evidence

[![Anatomy Explorer at state 55 with the right pectoralis actuator selected, a transmission force plot and the saved-state timeline.](muscle-inspector.jpg)](muscle-inspector.jpg)

The selection is the native `PECM1_r` actuator. Its signed transmission
force trace and selected sample come from the same run as the video.
The [quantity receipt](muscle-quantity.json) records the clock, units,
source hashes and the original acceptance map. These 700 native model
channels describe computational transmission paths. [Scientific quantity contract](../../SCIENTIFIC_QUANTITY_CONTRACT.md) ·
[Contact receipt at state 55](../contact-frame-055.json)

## Matched state

[![Separate Chromium and Blender views of the same illustrative flat-palm pose at saved state 55, using the same camera recipe and source layer selection.](matched-state.jpg)](matched-state.jpg)

Both views use saved state 55 at 2.20 s, the same position, target and
nominal field of view, and matched layers. Shading, raster framing and
the capture crop differ. The transfer check compares saved-state hashes
and sampled original geometry in metres, with a 0.1 mm tolerance.
[Transfer receipt and object IDs](matched-receipt.json) ·
[Replay and Blender export commands](../../PREVIEW_WORKFLOW.md)

## Reproduce these assets

Install the pinned local atlas and an Anatomy Lab stage with the saved-run
crosswalk. The [moving atlas guide](../../MOVING_ATLAS.md) identifies required
inputs and the [Explorer guide](../../V09_ANATOMY_LAB.md) gives the staged
launch and source-coverage commands. Use the motion and catalog digests
listed in [the asset manifest](assets.json). The saved run and the prepared
atlas are inputs to the commands below. Use the original prepared cache to
reuse these exact scene and crosswalk receipts. The upstream 4.3 and 4.3i
membership ZIPs can have different envelope hashes with identical verified
membership text. A new online install can therefore produce a different
catalog receipt even when the original meshes, membership rows and display
packs agree. Build new scene and crosswalk receipts against that catalog.
Capture to fresh directories.

```sh
# origin: the local Lab HTTP origin, clip: MotionScene, atlas: provisioned atlas
# capture, gallery and stills: fresh output directories
HMM_BROWSER_GPU=1 node tests/anatomy_lab_e2e/full_anatomy_browser.cjs "$origin" "$clip" "$gallery"
node tests/anatomy_lab_e2e/release_media.cjs "$origin" "$clip" "$capture"
blender -b "$clip/render/scene.blend" --disable-autoexec --python-exit-code 1 \
  -P tests/anatomy_lab_e2e/full_anatomy_render.py -- \
  "$clip" "$atlas" "$stills" motion CUDA --probe --source-only
python scripts/release_demo_media.py "$capture" "$gallery" \
  "$stills/motion-full-anatomy-055.png" "$out" "$font"
```

The browser scripts use Playwright 1.64.1 with Chromium and local Three.js
0.180.0. Use the Docker NVIDIA runtime for the CUDA and hardware WebGL
captures. On CPU, Cycles and SwiftShader can render the scene. The composition
uses Pillow, FFmpeg with libvpx-vp9 and a DejaVu Sans font file. It crops and
labels the original frames without editing the anatomy or its trajectory.
Render bytes may vary with driver, browser or encoder. The exact packaged
bytes have their own checksums.

## Credits

- BodyParts3D © The Database Center for Life Science (DBCLS). These static
  atlas renders and original mesh adaptations retain
  [CC BY-SA 2.1 Japan](https://creativecommons.org/licenses/by-sa/2.1/jp/)
  for the pinned 4.3 mirror. Adaptations include display colors, visual
  transforms, transferred weights and composition.
- Native model geometry is from MS-Human-700, LNS Group and MuJoCo Menagerie,
  under [Apache-2.0](../../../notices/MS-Human-700-LICENSE).
- The optional moving layer visible in the muscle inspector derives from
  MyoSuite's CC BY 4.0 BodyParts3D adaptations and Z-Anatomy's CC BY-SA 4.0
  rectus abdominis supplement by Gauthier Kervyn, based on BodyParts3D © DBCLS.
  That screenshot retains both sources' attributions and the Z-Anatomy
  ShareAlike terms. The original BodyParts3D layer's terms apply to the
  original meshes wherever visible.
- The [source-specific notices](../../../notices/BODYPARTS3D.md) record
  upstream pins and terms. The project code uses MIT.
