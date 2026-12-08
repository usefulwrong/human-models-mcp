# Human Models MCP

Explore a local 3D anatomy atlas, replay saved MuJoCo experiments, and inspect
model measurements in a browser, over MCP, or in Blender.

**0.9.1 · Research Preview · Linux x86-64**

[UsefulWrong project repository](https://github.com/usefulwrong/human-models-mcp)

[![Bottom state of the assisted palm replay showing the native skeleton and selected original BodyParts3D surfaces.](docs/demo/assisted/assisted-hero.jpg)](docs/demo/assisted/README.md)

[Watch the 7-second replay](docs/demo/assisted/assisted-loop.webm) ·
[View the run passport and credits](docs/demo/assisted/README.md)

The replay shows `pushup_palms` with prescribed horizontal supports and external
assistance. It passes the model-specific full-push-up check. Human experimental
validation is `NOT_VALIDATED`.

- **Explore anatomy.** Search 3,210 original BodyParts3D 4.3 objects by
  structure, source ID or layer. [Install Anatomy Explorer](docs/V09_ANATOMY_LAB.md#install-the-atlas)
- **Inspect a saved movement.** Scrub 111 states over 4.4 seconds. This assisted
  replay moves 43 original source objects relative to the native pelvis.
  [Motion coverage and coordinate frames](docs/MOVING_ATLAS.md)
- **Read model signals.** Inspect 700 native actuator channels and trace
  activation, signed force or saved contact reactions to their units and
  run IDs. [Signal and contact examples](docs/demo/v0.9.1/README.md#muscle-and-contact-evidence)
- **Query and export.** Retrieve a saved state over MCP, then reopen an editable
  scene at the same frame in Blender 4.5.
  [Anatomy Lab export](docs/V09_ANATOMY_LAB.md#original-surface-motion-preview)

## Run an experiment on Linux

Install Docker Engine with Compose, GNU Make and Python 3.12 with `venv` and
pip. From the full source archive or checkout, run the following commands.
Initial provisioning requires internet access or a prepared cache.

```sh
make build
python3 scripts/experiment.py --scenario pushup_palms --output outputs/my-assisted-pushup
```

Open `outputs/my-assisted-pushup/index.html`. The adjacent `manifest.json`
contains the run ID, acceptance checks and output hashes. Use a fresh output
directory for each experiment. The atlas is provisioned separately.
[Linux setup and offline operation](docs/GETTING_STARTED.md)

## Read the saved result over MCP

Run `python3 scripts/print_client_config.py` to generate the core stdio
configuration. Call `get_result` with the run ID from your manifest. The
example uses the saved run in the replay passport.

```json
{
  "run_id": "bbcc81cc-72dd-411e-b23a-ad326ea0274a",
  "claim_id": "gate:full_pushup"
}
```

The UUID resolves when that run is present in your local result store.
`get_contact` retrieves contacts for a named part and saved sample. The optional
`anatomy_lab` tool serves source IDs, muscle time series and a hash-verified
Blender export. For the replay's bottom position, request `whole.frame` with
`state_index: 55` and open the editable export at Blender frame 55.
[Core MCP API](docs/MCP_API.md) · [Browser and Blender walkthrough](docs/PREVIEW_WORKFLOW.md)

## Research scope

| Capability | Status |
| --- | --- |
| Full static atlas | Working after provisioning. All 3,210 original FJ objects remain inspectable. |
| Moving source anatomy | Illustrative. Selected bones, muscles, cranial and thoracic components. |
| Model signals and contacts | Working. Quantities describe the pinned model and its boundary conditions. |
| Full skin, organ function and tissue mechanics | Unavailable. Unbound geometry remains in the reference atlas. |
| Human experimental validation | `NOT_VALIDATED`. The tool provides no clinical or exercise-safety conclusions. |

The separate `pushup_flat_palm` experiment failed `full_pushup`,
`four_supports`, `stationary_supports` and `numerical_bounds`.
[Experimental contact results](docs/demo/v0.9.1/README.md#experimental-flat-palm-replay)

[Scientific scope](docs/SCIENTIFIC_SCOPE.md) ·
[Reproducibility](docs/REPRODUCIBILITY.md) · [Release notes](docs/RELEASE_091.md) ·
[Windows preview](README-WINDOWS.md) · [MIT project code](LICENSE) ·
[Third-party terms](notices/THIRD_PARTY.md) · [Citation](CITATION.cff) ·
[Contributing](CONTRIBUTING.md)
