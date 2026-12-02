# Moving atlas and source geometry

[Provision Anatomy Explorer](V09_ANATOMY_LAB.md) to query static BodyParts3D
4.3 geometry and its source relationships. The complete authored 4.3i inference
graph remains unverified. All 3,210 original FJ are available in the upright
reference atlas.

The 0.9.1 Research Preview replays the native MS-Human-700 bones on the 111
saved states of `pushup_flat_palm`. The browser opens one moving figure. The
optional source attachments carry 32 original rigid-follow surfaces and 11
original muscle surfaces with transferred visual weights. The remaining 3,167
FJ use the separate reference view. All 43 moving original FJs show changes
relative to the native pelvis across the replay.

The donor GLB is pinned to MyoSuite assets revision
`afa8427188c8bd054925200c70db6757908dee45`. Its geometry derives from
BodyParts3D © DBCLS and is licensed CC BY 4.0. Bilateral Z-Anatomy rectus
surfaces have a separate CC BY-SA 4.0 attribution. The derived MyoSuite
comparison remains available as an alternate GLB scene and a hidden
Blender collection. [Source credits](../notices/BODYPARTS3D.md)

Skin, original pectoralis and whole heart and lung surfaces remain
reference-only. Selected heart wall and valve, bronchial and intracranial
components follow the screened segment poses. The original muscle layer
carries the label `VISUAL_APPROXIMATION`. The original flat-palm replay has
`full_pushup=FAIL`, with human experimental validation `NOT_VALIDATED`.
[Demo and scientific receipts](demo/README.md)

## Original muscle transfer

BodyParts3D source coordinates are right-handed millimetres with X patient-left,
Y posterior and Z superior. Divide by 1,000 and rotate to metre glTF axes with
`(x, z, -y)` before the held-out rigid rest alignment against an authored
MyoSuite donor with the same FJ, FMA, BP, label and patient side. The registered
rest-position matrix is recorded in `anatomy-skinning.json`.

For each original vertex, combine authored donor weights from four nearby donor
vertices. Retain up to four joint influences and use the recorded body-derived
pose and inverse bind for each named joint. In column-vector form the result is
`sum(weight[j] * jointWorldAtFrame[j] * inverseBind[j] * fittedRestPoint)`.
Convert glTF Y-up metres to MuJoCo and Blender Z-up metres as `(x, -z, y)`.
Rigid binding versions 1–4 keep their transform chain
`bodyWorldAtFrame * inverse(bodyWorldAtNeutral) * sourceRestRegistration`.

The screen checks held-out fits, deforming triangles, frame-to-frame
continuity, floor position and newly measured self, native-bone and
candidate-cohort intersections. All engineering bounds apply to the specified
visualization. They supply no measurements of tissue mechanics or attachment
sites. The browser, stdio MCP and editable Blender scene expose the original
FJ identities and sampled positions.

The identity ledger records original OBJ, LFS filename and filtered primary
table claims. It records 4.3 or 4.3i membership row hashes and retains
the 1,077 same-FMA BP disagreements and nine FMA disagreements as disputed
records. Every original remains selectable.
