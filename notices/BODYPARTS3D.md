# BodyParts3D attribution and asset boundaries

The optional regional rendering recipe uses three pinned BodyParts3D 4.3 objects.
BodyParts3D, © The Database Center for Life Science (DBCLS).

| Object | Representation | Concept | Anatomy |
| --- | --- | --- | --- |
| FJ1447 | BP23304 | FMA34690 | Clavicular part of right pectoralis major |
| FJ3362 | BP23174 | FMA13322 | Right clavicle |
| FJ3368 | BP23164 | FMA23130 | Right humerus |

The local importer takes the asset-specific license of the pinned download
copies, CC BY-SA 2.1 Japan. The current archive license page separately offers
CC BY 4.0 with DBCLS attribution. This project follows the ShareAlike terms
stated for the verified copies. Preserve the notice and license on distribution
of these objects and adapted meshes in the Blender scene and scene archive.
[DBCLS license page](https://dbarchive.biosciencedbc.jp/en/bodyparts3d/lic.html) ·
[Pinned mirror's data notice](https://github.com/olivercase/body_parts_3d_api/blob/fd527e6f4daf732fd814314d9257df5877b844bc/LICENSE) ·
[CC BY-SA 2.1 Japan](https://creativecommons.org/licenses/by-sa/2.1/jp/)

The OBJ files remain in the local cache. The project ships an asset lock
with object URLs, IDs, sizes and SHA-256. The original simulation archive
keeps the scientific input files. Each atlas render ships the source notice
in `anatomy_registration.json`, the scene metadata and the Evidence Contract.
The MIT license covers the wrapper code.

The current Explorer screenshot and static layer sheet use geometry from the
pinned BodyParts3D 4.3 mirror under CC BY-SA 2.1 Japan. The browser renders
the adapted display packs, including visibility, color and context settings.
[Screenshots, credits and exact source receipt](../docs/demo/README.md#anatomy-explorer)

The [0.9.1 assisted replay](../docs/demo/assisted/README.md) uses
selected, transformed original FJ and native MS-Human-700 geometry. The
still and short replay carry the mirror's CC BY-SA 2.1 Japan terms and the
native model credit. The archive license for its current downloads does
not establish a uniform license across the historical mirror and tables.

## Whole-body reference preview

`scripts/atlas_reference.py` uses pinned light and full-resolution MyoSuite
assets distributed under CC BY 4.0. The full-resolution option uses
`muscles/fullbody_atlas.glb` at revision
`afa8427188c8bd054925200c70db6757908dee45`, SHA-256
`11303157ba7bae54a865c58966e7e0a45b0dc07dccb7ca323a1b2f4a5748068b`.
BodyParts3D © The Database Center for Life Science (DBCLS), adapted and
rigged by MyoSuite. MyoSuite documents the fitting, weight assignment and
decimation. This project applies a procedural fibre material and smooth shading
and hides identifiable papillary cardiac objects in the preview. The
reference rig stays in its source pose. The moving preview rebinds the
named geometry to saved model poses and applies the documented local fits.
[Myosuite asset terms](https://huggingface.co/datasets/myohub/myosuite-assets/blob/afa8427188c8bd054925200c70db6757908dee45/README.md)

## Rectus abdominis supplement

Z-Anatomy, *The libre 3D atlas of anatomy*, CC BY-SA 4.0. Gauthier Kervyn
(design, 3D and anatomy), based on BodyParts3D by Kousaku Okubo and DBCLS.
The pinned source is `Z-Anatomy.zip` at revision
`0a849e8acf7080f8da3251a926fbc160d2bc3f7a`, SHA-256
`e029688545627bd0214b269e1063143abb580aad72b2c2445d6d8a9a0d9da736`.
The experiment extracts the named right and left rectus geometry and adapts
its position, longitudinal display scale and material. The source face
assignments distinguish muscle from the light tendon regions. The adapted meshes
and associated inspection renders carry the CC BY-SA 4.0 attribution.
The archive and full source .blend stay in the local cache.
[Pinned Z-Anatomy source and credits](https://github.com/Z-Anatomy/Models-of-human-anatomy/tree/0a849e8acf7080f8da3251a926fbc160d2bc3f7a) ·
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)

The `pushup_rectus` recipe extracts only the bilateral rectus objects and checks
the portable NPZ against its pinned digest. It fits the meshes to the saved
model's pubic and costal sites and applies geometric axial scale and fibre
shading. Public stills and video containing these adapted surfaces carry
CC BY-SA 4.0. [Reproduction and evidence](../docs/PREVIEW_WORKFLOW.md)
