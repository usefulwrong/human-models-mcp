# Human Models MCP 0.9.1 Research Preview

The Linux Research Preview includes an assisted palm replay with 43
illustratively moving original objects and all 3,210 original FJ objects
in the provisioned reference atlas. Source identity, saved-state fingerprints, the model and
engineering QA determine which components can appear in that replay.
The scientific scenarios, acceptance gates and model inputs retain their
existing definitions. Earlier
[release notes](RELEASE_090.md) retain their historical version.

- The [experimental flat-palm replay and visual passport](demo/v0.9.1/README.md) link the
  original run to the static atlas, the partial moving scene, model signals
  and a matched frame in Chromium and Blender.
- The primary setup targets Linux x86-64 with Python 3.12 and Docker Compose.
  The source archive includes the local workflows. The wheel contains the
  Python core. The sdist contains compact build inputs.
- Windows launchers remain a preview with real Windows execution untested
  for this version. Offline operation requires provisioned images and
  source data. Installation on a clean air-gapped host is untested.
- Human experimental validation remains `NOT_VALIDATED`. In
  `pushup_flat_palm` distributed palm-and-digit contact passes and
  the full-push-up, four-support, stationary-support and numerical-bound
  checks fail.
- The `pushup_palms` result passes the model-specific full-push-up check with
  prescribed supports and external assistance. Its actuator signals describe
  the model. Original skin, unbound organs, and unavailable tissue
  deformation remain outside the moving scene. [Assisted replay and source receipt](demo/assisted/README.md)

[Linux setup](GETTING_STARTED.md) · [Scientific scope](SCIENTIFIC_SCOPE.md) ·
[Asset terms](../notices/THIRD_PARTY.md) · [Publication checks](PUBLICATION.md)
