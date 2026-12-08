"""Present installed batch evidence through the existing whole-body query API."""

import numpy as np

from batch_validation import METRES_TO_MM


def group_parts(group, regions):
    old = {row.fj_id: row for region in regions for row in region.organs}
    return sorted([*group.organs, *(old[fj] for fj in group.inherited_fj)], key=lambda row: row.fj_id)


def group_summary(census_group, group, regions):
    concept = census_group["concept"]
    return {"composite_fma": f"FMA{concept['fma_id']}", "region": census_group["region"],
            "composite_label": group.composite_label if group else concept["label"], "side": concept["side"],
            "coverage": census_group["coverage"], "recorded_fj_count": len(census_group["records"]),
            "accepted_fj": census_group["accepted_fj"], "accepted_count": len(census_group["accepted_fj"]),
            "counts": census_group["counts"], "organs": [row.model_dump(mode="json", exclude_none=True)
                                                         for row in group_parts(group, regions)] if group else [],
            "track_id": group.track_id if group else None,
            "source_membership_basis": group.source_membership_basis if group else None}


def batch_summary(packet, census, regions):
    groups = {group.composite_fma: group for group in packet.groups}
    return {**packet.model_dump(mode="json", exclude={"tracks", "groups", "state_sha256"}),
            "tracks": {key: row.model_dump(mode="json", exclude={"body_to_world_m"})
                       for key, row in packet.tracks.items()},
            "groups": [group_summary(group, groups.get(fma), regions) for fma, group in census["groups"].items()]}


def binding_query(request, motion_sha, scene, packet, census, regions):
    anatomy_id = request.anatomy_id
    index = request.state_index
    groups = {group.composite_fma: group for group in packet.groups}
    matching = []
    for fma, entry in census["groups"].items():
        rows = {fj: row for fj, row in entry["records"].items() if anatomy_id in (
            fj, row.get("obj_header", {}).get("Concept ID"), f"FMA{row.get('catalog', {}).get('fma_id')}")}
        if fma == anatomy_id or rows:
            group = groups.get(fma)
            summary = group_summary(entry, group, regions)
            selected = entry["records"] if fma == anatomy_id else rows
            organs = [row for row in summary["organs"] if row["fj_id"] in selected]
            display = (packet.display_status if organs else "CONFLICT" if any(
                row["motion_status"] == "CONFLICT" for row in selected.values()) and anatomy_id != fma
                else "NOT_ANIMATED")
            frame = scene["frames"][index]
            common = {"status": "ok", "anatomy_id": anatomy_id, "motion_sha256": motion_sha,
                      "trajectory_sha256": scene["trajectory_sha256"], "catalog_sha256": packet.catalog_sha256,
                      "binding_sha256": scene["artifacts"]["anatomy-batch.json"]["sha256"],
                      "coverage_sha256": packet.coverage_sha256, "scientific_status": packet.scientific_status,
                      "human_validation": packet.human_validation, "limitations": packet.limitations,
                      "format": packet.format, "frame": {k: frame[k] for k in
                                                        ("state_index", "state_sha256", "frame_time")}}
            details = {fj: row if anatomy_id != fma else {key: row[key] for key in (
                "fj_id", "source_sha256", "identity_status", "motion_status", "evidence_class", "confidence",
                "membership", "catalog", "obj_header", "motion_reason", "reason") if key in row}
                       for fj, row in selected.items()}
            hit = {**common, **summary, "organs": organs, "display_status": display,
                   "parts": details, "static_reference": True, "run_id": str(packet.run_id)}
            if organs:
                track = packet.tracks[group.track_id]
                local = np.asarray(group.rest_registration.source_mm_to_anchor_m) @ METRES_TO_MM
                hit["frame"]["source_m_to_world_m"] = (np.asarray(track.body_to_world_m[index]) @ local).tolist()
                hit["anchor_geom"] = track.geom
                hit["anchor_body"] = group.track_id
            matching.append(hit)
    if matching:
        moving = [hit for hit in matching if hit["organs"]]
        if len(matching) == 1 or len(moving) == 1:
            return (moving or matching)[0]
        return {"status": "ok", "motion_sha256": motion_sha, "anatomy_id": anatomy_id,
                "display_status": "CONFLICT" if any(row["display_status"] == "CONFLICT" for row in matching)
                else "NOT_ANIMATED", "bindings": matching}
    return None
