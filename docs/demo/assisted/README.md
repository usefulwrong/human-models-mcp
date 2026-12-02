# Assisted palm replay · 0.9.1 Research Preview

[Watch the 7 s WebM](assisted-loop.webm) · [Still at saved state 55](assisted-hero.jpg) ·
[Exact source and acceptance receipt](passport.json)

The still and loop retain the original saved-state capture bytes. The video shows `pushup_palms` run
`bbcc81cc-72dd-411e-b23a-ad326ea0274a`. The model uses external joint
assistance and prescribed horizontal supports. Its model-specific
`full_pushup` check passed. Muscle-only control is `NOT_ACHIEVED` and
human experimental validation is `NOT_VALIDATED`.

The scientific clock has 111 states over 0.00 to 4.40 s at 25 Hz. The
seven-second video slows the replay by repeating frames. The scientific
timestamps and mesh positions retain their saved values. Visible geometry
includes the native skeleton and a subset of originally sourced
BodyParts3D bones, muscles and cranial and thoracic components. All 3,210
original FJ are available in the separately provisioned reference atlas.

The thoracic selection includes a right atrial wall, two tricuspid leaflets
and three proximal bronchial parts per side. These are illustrative
attachments. Full-body skin and components without a screened binding
remain reference-only. The clip shows the fixed-support workflow with its
own acceptance record. The [separate flat-palm contact experiment](../v0.9.1/README.md)
has a failed full-push-up check.

## Credits and changes

BodyParts3D, © The Database Center for Life Science, from the pinned
4.3 mirror, [CC BY-SA 2.1 Japan](https://creativecommons.org/licenses/by-sa/2.1/jp/).
The render uses illustrative saved-state registrations, a selected subset,
display materials and an editorial frame clock. These two render files
are shared under the same ShareAlike terms. Native MS-Human-700 model
geometry is from the pinned MuJoCo Menagerie revision under Apache 2.0.
No MyoSuite or Z-Anatomy display meshes appear in these two assets.

[Third-party notices](../../../notices/THIRD_PARTY.md) ·
[Motion workflow](../../V09_ANATOMY_LAB.md) ·
[Scientific scope](../../SCIENTIFIC_SCOPE.md)
