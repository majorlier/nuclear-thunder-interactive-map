import argparse
import json
import math
import os
import re

from build_map_data import (
    TemplateRegistry, apply_rank_tables, imported_documents, launcher_spawn_area_name,
    mission_site_category, trigger_objects_exist,
)


def matrix_position(matrix):
    return [float(value) for value in matrix[3][:3]]


def matrix_radius(matrix):
    return math.sqrt(sum(float(value) ** 2 for value in matrix[0][:3]))


def contains_target_tag(value):
    if isinstance(value, dict):
        if value.get("nuclear_escalation_target__tag") == "mlrs_tbm_target":
            return True
        return any(contains_target_tag(child) for child in value.values())
    if isinstance(value, list):
        return any(contains_target_tag(child) for child in value)
    return False


def nearest_links(factories, assemblies, count=3):
    links = []
    for factory in factories:
        candidates = [
            assembly
            for assembly in assemblies
            if assembly["team"] == factory["team"]
        ]
        candidates.sort(
            key=lambda assembly: math.dist(
                (factory["world_pos"][0], factory["world_pos"][2]),
                (assembly["world_pos"][0], assembly["world_pos"][2]),
            )
        )
        for rank, assembly in enumerate(candidates[:count], start=1):
            links.append(
                {
                    "factory": factory["name"],
                    "assembly": assembly["name"],
                    "team": factory["team"],
                    "resource": factory["category"].removesuffix("_factory"),
                    "rank_by_distance": rank,
                    "distance": round(
                        math.dist(
                            (factory["world_pos"][0], factory["world_pos"][2]),
                            (assembly["world_pos"][0], assembly["world_pos"][2]),
                        ),
                        1,
                    ),
                    "from": factory["world_pos"],
                    "to": assembly["world_pos"],
                }
            )
    return links


def nearest_armored_links(assemblies, sites, count=3):
    """Initial tank-column candidates from the mission's three-nearest rule.

    The runtime can also target a friendly strongpoint after all of its spawned
    defenders are gone. That state is not knowable from the static mission, so
    this overlay deliberately represents the initially eligible enemy sites.
    """
    links = []
    # nuclear_escalation.das (for_each_tank_column_target) accepts every
    # enemy equip_factory entity (fuel/ammo factories and the tank factory at
    # an assembly area), enemy strongpoints and enemy airfields.
    eligible_categories = {
        "assembly_area", "fuel_factory", "ammo_factory", "strongpoint", "airfield"
    }
    for assembly in assemblies:
        candidates = [
            site
            for site in sites
            if (
                site["team"] != assembly["team"]
                and site["category"] in eligible_categories
            )
        ]
        candidates.sort(
            key=lambda site: math.dist(
                (assembly["world_pos"][0], assembly["world_pos"][2]),
                (site["world_pos"][0], site["world_pos"][2]),
            )
        )
        for rank, target in enumerate(candidates[:count], start=1):
            links.append(
                {
                    "assembly": assembly["name"],
                    "target": target["name"],
                    "team": assembly["team"],
                    "target_team": target["team"],
                    "target_category": target["category"],
                    "rank_by_distance": rank,
                    "distance": round(
                        math.dist(
                            (
                                assembly["world_pos"][0],
                                assembly["world_pos"][2],
                            ),
                            (target["world_pos"][0], target["world_pos"][2]),
                        ),
                        1,
                    ),
                    "from": assembly["world_pos"],
                    "to": target["world_pos"],
                }
            )
    return links


def deep_merge(base, overlay):
    """Merge BLKX template dictionaries, preserving inherited arrays."""
    result = dict(base or {})
    for key, value in (overlay or {}).items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def resolve_template(name, templates, cache=None, stack=None):
    cache = cache if cache is not None else {}
    stack = stack if stack is not None else set()
    if name in cache:
        return cache[name]
    if name in stack or name not in templates:
        return templates.get(name, {})
    stack.add(name)
    raw = templates[name]
    uses = raw.get("_use", []) if isinstance(raw, dict) else []
    if isinstance(uses, str):
        uses = [uses]
    merged = {}
    for parent in uses:
        merged = deep_merge(merged, resolve_template(parent, templates, cache, stack))
    merged = deep_merge(merged, raw)
    stack.remove(name)
    cache[name] = merged
    return merged


def unit_entries(template, key):
    group = template.get("_group", {}) if isinstance(template, dict) else {}
    container = group.get(key, {})
    if isinstance(container, dict):
        entries = container.get("unit:object", [])
    else:
        entries = container
    if isinstance(entries, dict):
        entries = [entries]
    return entries if isinstance(entries, list) else []


def compact_convoy_entries(entries):
    result = []
    spaa_tokens = (
        "zsu", "zprk", "9a33", "flarak", "m163", "vulcan", "crotale",
        "gepard", "otomatic", "chaparral", "shilka"
    )
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        count = entry.get("count", 1)
        if isinstance(count, list):
            count = max((int(value) for value in count if str(value).isdigit()), default=1)
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 1
        result.append({
            "name": entry["name"],
            "count": count,
            "role": (
                "SPAA escort"
                if (
                    "spaa" in str(entry.get("templateName", "")).lower()
                    or any(token in str(entry["name"]).lower() for token in spaa_tokens)
                )
                else "vehicle"
            ),
        })
    return result


def extract_convoy_compositions(templates_dir):
    """Extract resource and armoured-column orders from reusable templates."""
    if not templates_dir:
        return {}
    templates_dir = os.path.abspath(templates_dir)
    all_templates = {}
    for filename in ("factory_equip.blkx", "factory_tank.blkx"):
        path = os.path.join(templates_dir, filename)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as source:
            document = json.load(source)
        all_templates.update(
            {name: value for name, value in document.items() if isinstance(value, dict)}
        )
    if not all_templates:
        return {}

    cache = {}
    # Every era the factory templates define (2.62: 1970 early/mid/late,
    # 1980 early/mid/full, 2010 and 2018); "_common" bases are not eras.
    prefixes = ("fuel_factory_", "ammo_factory_", "tank_factory_")
    era_names = {
        name[len(prefix):]
        for name in all_templates
        for prefix in prefixes
        if name.startswith(prefix) and not name.endswith("_common")
    }
    phase_order = {"early": 0, "mid": 1, "late": 2}
    eras = sorted(
        (era for era in era_names if re.fullmatch(r"\d{4}(?:_(?:early|mid|late))?", era)),
        key=lambda era: (era[:4], phase_order.get(era[5:], 3)),
    )
    output = {"resource": {}, "armored": {}}
    for era in eras:
        fuel_name = f"fuel_factory_{era}"
        ammo_name = f"ammo_factory_{era}"
        resource = {}
        for resource_name, template_name in (("fuel", fuel_name), ("ammo", ammo_name)):
            template = resolve_template(template_name, all_templates, cache)
            resource[resource_name] = {
                "redfor": compact_convoy_entries(
                    unit_entries(template, "equip_factory__columnUnitsSettings1:array")
                ),
                "blufor": compact_convoy_entries(
                    unit_entries(template, "equip_factory__columnUnitsSettings2:array")
                ),
            }
        if any(resource[item][side] for item in resource for side in ("redfor", "blufor")):
            output["resource"][era] = resource

        template = resolve_template(f"tank_factory_{era}", all_templates, cache)
        if template:
            output["armored"][era] = {
                "standard": {
                    "redfor": compact_convoy_entries(
                        unit_entries(template, "equip_factory__columnUnitsSettings1:array")
                    ),
                    "blufor": compact_convoy_entries(
                        unit_entries(template, "equip_factory__columnUnitsSettings2:array")
                    ),
                },
                "spg": {
                    "redfor": compact_convoy_entries(
                        unit_entries(template, "tank_factory__spgColumnUnitsSettings1:array")
                    ),
                    "blufor": compact_convoy_entries(
                        unit_entries(template, "tank_factory__spgColumnUnitsSettings2:array")
                    ),
                },
                "spg_probability": template.get("_group", {}).get(
                    "tank_factory__spgColummProbability"
                ),
            }
    return output


def extract_template_restore_metadata(templates_dir):
    """Describe timer-based restoration inherited by reusable unit templates.

    The mission gives explicit timers to MLRS, TBMs and long-range radar
    squads. Other spawned defenders can inherit the shared restore component.
    The component itself lives in the generic units template, so it must be
    fetched and locked with the event templates instead of being guessed in
    the browser.
    """
    if not templates_dir:
        return {
            "templates": [], "components": [], "restore_seconds": None,
            "depot_repair_seconds": None,
        }
    templates_dir = os.path.abspath(templates_dir)
    all_templates = {}
    for filename in (
        "common.blkx", "factory_equip.blkx", "factory_tank.blkx",
        "sam_sites.blkx", "units.blkx",
    ):
        path = os.path.join(templates_dir, filename)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as source:
            document = json.load(source)
        all_templates.update(
            {name: value for name, value in document.items() if isinstance(value, dict)}
        )
    if not all_templates:
        return {
            "templates": [], "components": [], "restore_seconds": None,
            "depot_repair_seconds": None,
        }

    cache = {}
    restoring_components = ["restore_unit_by_timer"] if "restore_unit_by_timer" in all_templates else []

    def inherits_restore(name, stack=None):
        stack = set() if stack is None else stack
        if name in stack or name not in all_templates:
            return False
        stack.add(name)
        raw = all_templates[name]
        uses = raw.get("_use", []) if isinstance(raw, dict) else []
        if isinstance(uses, str):
            uses = [uses]
        result = "restore_unit_by_timer" in uses or any(
            inherits_restore(parent, stack) for parent in uses
        )
        stack.remove(name)
        return result

    # Record templates that contain the restore component directly or through
    # a parent.  Unit template strings often look like ``tank+template``;
    # the UI checks each component against this list.
    restoring_templates = []
    for name in all_templates:
        if inherits_restore(name):
            restoring_templates.append(name)

    depot_repair_seconds = None
    equip_storage = resolve_template("equip_storage", all_templates, cache)
    if isinstance(equip_storage, dict):
        value = equip_storage.get("equip_storage__repairTime")
        try:
            depot_repair_seconds = float(value) if value is not None else None
        except (TypeError, ValueError):
            depot_repair_seconds = None
    restore_seconds = None
    restore_component = resolve_template("restore_unit_by_timer", all_templates, cache)
    if isinstance(restore_component, dict):
        value = restore_component.get("restore_unit_by_timer__restoreTime")
        try:
            restore_seconds = float(value) if value is not None else None
        except (TypeError, ValueError):
            restore_seconds = None
    # The converted generic template has appeared both as a top-level block
    # and wrapped in a document node across datamine revisions. Keep the
    # source value authoritative in either representation.
    if restore_seconds is None:
        units_path = os.path.join(templates_dir, "units.blkx")
        if os.path.exists(units_path):
            units_text = open(units_path, "r", encoding="utf-8", errors="ignore").read()
            match = re.search(
                r'"restore_unit_by_timer__restoreTime"\s*:\s*([0-9]+(?:\.[0-9]+)?)',
                units_text,
            )
            if match:
                restore_seconds = float(match.group(1))
    return {
        "templates": sorted(restoring_templates),
        "components": sorted(restoring_components),
        "restore_seconds": restore_seconds,
        "depot_repair_seconds": depot_repair_seconds,
    }


def extract_runtime_constants(templates_dir):
    """Read small, displayable runtime constants from the checked source.

    DAS is intentionally not treated as BLKX. We only expose values with a
    clear static assignment, leaving state-dependent behaviour documented in
    the mission report rather than fabricating a number.
    """
    result = {"mobile_fire_rearm_seconds": None}
    if not templates_dir:
        return result
    path = os.path.join(os.path.abspath(templates_dir), "mission_custom_logic.das")
    if not os.path.exists(path):
        return result
    source = open(path, "r", encoding="utf-8", errors="ignore").read()
    match = re.search(r"\bREARM_TIME\s*=\s*([0-9]+(?:\.[0-9]+)?)", source)
    if match:
        result["mobile_fire_rearm_seconds"] = float(match.group(1))
    return result


def load_template_documents(templates_dir, filenames):
    templates = {}
    if not templates_dir:
        return templates
    for filename in filenames:
        path = os.path.join(os.path.abspath(templates_dir), filename)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as source:
            document = json.load(source)
        templates.update(
            {name: value for name, value in document.items() if isinstance(value, dict)}
        )
    return templates


def load_mission_documents(templates_dir):
    """Every converted BLKX in ``templates_dir``, keyed like mission imports."""
    documents = {}
    if not templates_dir:
        return documents
    root = os.path.abspath(templates_dir)
    for filename in sorted(os.listdir(root)):
        stem, extension = os.path.splitext(filename)
        if extension.lower() not in (".blkx", ".blk"):
            continue
        try:
            with open(os.path.join(root, filename), "r", encoding="utf-8") as source:
                document = json.load(source)
        except (OSError, ValueError):
            continue
        if isinstance(document, dict):
            documents[stem.lower()] = document
    return documents


def template_value(template, key):
    """Read an ECS component from a resolved template or its ``_group``."""
    if not isinstance(template, dict):
        return None
    if key in template:
        return template[key]
    group = template.get("_group")
    return group.get(key) if isinstance(group, dict) else None


def number_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def das_number(source, pattern):
    match = re.search(pattern, source or "")
    return float(match.group(1)) if match else None


def read_text(templates_dir, filename):
    if not templates_dir:
        return ""
    path = os.path.join(os.path.abspath(templates_dir), filename)
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8", errors="ignore") as source:
        return source.read()


def extract_rule_constants(templates_dir, convoys):
    """Read logistics constants from the datamined templates and DAS source.

    Values that cannot be found stay ``None`` (and are reported) instead of
    being replaced by remembered numbers.
    """
    templates = load_template_documents(
        templates_dir,
        ("factory_equip.blkx", "factory_tank.blkx", "strongpoints.blkx", "airfields.blkx"),
    )
    cache = {}
    storage = resolve_template("equip_storage", templates, cache)
    factory = resolve_template("equip_factory", templates, cache)
    tank_factory = resolve_template("tank_factory", templates, cache)
    strongpoint = resolve_template("strongpoint", templates, cache)
    airfield = resolve_template("nuclear_escalation_airfield", templates, cache)
    das = read_text(templates_dir, "nuclear_escalation.das")
    custom_logic = read_text(templates_dir, "mission_custom_logic.das")

    arrived_dist = das_number(das, r"\blet\s+arrivedDist\s*=\s*([0-9.]+)")
    column_speed = das_number(das, r"\blet\s+columnTanksSpeed\s*=\s*([0-9.]+)")
    # tank_column_capture_check_es compares against arrivedDistSq * 4,
    # i.e. twice the arrival distance, for factories and assembly areas.
    depot_capture = arrived_dist * 2 if arrived_dist else None
    airfield_capture = das_number(
        das,
        r"capture_blocked\(transform\[3\],\s*column_unit__ref\.unit\.army,\s*([0-9.]+)\)",
    )
    storage_fraction = re.search(
        r"equip_storage__current\s*=\s*rnd_float\(equip_storage__capacity\s*\*\s*([0-9.]+),"
        r"\s*equip_storage__capacity\s*\*\s*([0-9.]+)\)",
        das,
    )
    tank_fraction = re.search(
        r"tank_factory__spawnPoints\s*=\s*rnd_float\(tank_factory__spawnThreshold\s*\*\s*([0-9.]+),"
        r"\s*tank_factory__spawnThreshold\s*\*\s*([0-9.]+)\)",
        das,
    )
    mobile_speed = das_number(
        custom_logic,
        r"set_destination_way_point\(unit__ref\.unit,\s*\"USE_SPLINE\",\s*targetPos,\s*([0-9.]+)\)",
    )

    dispatch = number_or_none(template_value(factory, "equip_factory__equipForSendColumn"))
    column_counts = sorted({
        sum(entry.get("count", 1) for entry in entries)
        for era in (convoys.get("resource") or {}).values()
        for resource in era.values()
        for entries in resource.values()
        if entries
    })
    column_count = column_counts[0] if len(column_counts) == 1 else None

    constants = {
        "capture_radii": {
            "fuel_factory": depot_capture,
            "ammo_factory": depot_capture,
            "assembly_area": depot_capture,
            "strongpoint": number_or_none(template_value(strongpoint, "strongpoint__radius")),
            "airfield": airfield_capture,
        },
        "tickets_by_capture": {
            "depot": template_value(tank_factory, "equip_storage__ticketsByCapture"),
            "strongpoint": template_value(strongpoint, "strongpoint__ticketsByCapture"),
            "airfield": template_value(airfield, "airfield__ticketsByCapture"),
        },
        "resource_factory": {
            "capacity": number_or_none(template_value(storage, "equip_storage__capacity")),
            "initial_fraction": (
                [float(storage_fraction.group(1)), float(storage_fraction.group(2))]
                if storage_fraction else None
            ),
            "production_per_second": number_or_none(
                template_value(factory, "equip_factory__productionRate")
            ),
            "dispatch_threshold": dispatch,
            "max_column_units": template_value(factory, "equip_factory__maxUnitsCount"),
            "column_vehicle_count": column_count,
            "column_vehicle_counts": column_counts,
            "resource_per_vehicle": (
                dispatch / column_count if dispatch and column_count else None
            ),
            "delivery_radius": arrived_dist,
            # select_supply_column_target: sort non-full friendly storages by
            # distance, then take the one with the most free capacity among
            # the three nearest. No random choice is involved.
            "destination_choice": "most free capacity among the 3 nearest non-full friendly storages",
            "travel_speed": column_speed,
        },
        "tank_factory": {
            "spawn_threshold": number_or_none(
                template_value(tank_factory, "tank_factory__spawnThreshold")
            ),
            "initial_fraction": (
                [float(tank_fraction.group(1)), float(tank_fraction.group(2))]
                if tank_fraction else None
            ),
            "base_production_per_second": number_or_none(
                template_value(tank_factory, "tank_factory__baseProductionRate")
            ),
            "fuel_per_second": number_or_none(
                template_value(tank_factory, "tank_factory__fuelConsumeRate")
            ),
            "ammo_per_second": number_or_none(
                template_value(tank_factory, "tank_factory__ammoConsumeRate")
            ),
            # The component name is misspelled in the game templates.
            "spg_probability": number_or_none(
                template_value(tank_factory, "tank_factory__spgColummProbability")
            ),
            "target_choice": (
                "random among the 3 nearest eligible targets: enemy factories, "
                "assembly areas, strongpoints and airfields, plus friendly "
                "strongpoints that have lost garrison units"
            ),
            "travel_speed": column_speed,
        },
        "mobile_fire_travel_speed": mobile_speed,
    }
    missing = []

    def collect(prefix, value):
        if isinstance(value, dict):
            for key, child in value.items():
                collect(f"{prefix}.{key}" if prefix else key, child)
        elif value is None and not prefix.endswith("column_vehicle_count"):
            missing.append(prefix)

    collect("", constants)
    for name in missing:
        print(f"WARNING: rule constant not found in datamine inputs: {name}")
    return constants


def extract_respawn_rules(mission, imported=()):
    """Fixed respawn timers from the mission's triggers and its imports'.

    Since 2.61 the long-range radar, MLRS and TBM timers live in imported
    files. A trigger whose ``objectExists`` area is missing on this map never
    runs, so its timers are not reported.
    """
    rules = []

    def walk(value, triggers, trigger_name=""):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "unitRespawnAfterTime" and isinstance(child, list):
                    for item in child:
                        if not isinstance(item, dict) or "object_name" not in item:
                            continue
                        seconds = item.get("time_to_respawn")
                        if seconds is None:
                            continue
                        name = str(item["object_name"])
                        if "mlrs" in name:
                            system = "MLRS"
                        elif "tactical_missile" in name:
                            system = "TBM"
                        elif "longrange_radar" in name:
                            system = "long-range radar"
                        else:
                            system = "unit"
                        rules.append({
                            "object": name,
                            "system": system,
                            "seconds": float(seconds),
                            "mode": "restore" if item.get("just_restore") else "respawn",
                            "trigger": trigger_name,
                        })
                if key in triggers and not trigger_objects_exist(child, mission):
                    continue
                walk(child, triggers, key if key in triggers else trigger_name)
        elif isinstance(value, list):
            for child in value:
                walk(child, triggers, trigger_name)

    for document in (mission, *imported):
        triggers = document.get("triggers", {})
        if isinstance(triggers, dict):
            walk(triggers, triggers)
    unique = {}
    for rule in rules:
        unique[(rule["object"], rule["seconds"], rule["mode"])] = rule
    return sorted(unique.values(), key=lambda rule: rule["object"])


def extract_airfield_rules(mission):
    values = {}
    for action in mission.get("triggers", {}).get("init", {}).get("actions", {}).get("varSetReal", []):
        if isinstance(action, dict) and action.get("var") and action.get("value") is not None:
            values[action["var"]] = float(action["value"])
    output = {}
    actions = mission.get("triggers", {}).get("set_up_airfields", {}).get("actions", {})
    for item in actions.get("airfieldSetProperties", []):
        if not isinstance(item, dict):
            continue
        hp_var = item.get("bombing_zone", {}).get("hp_var")
        hp = values.get(hp_var)
        for name in item.get("object", []):
            output[name] = {
                "hp": hp,
                "hp_var": hp_var,
                "enemy_surrender_on_landing": bool(item.get("enemySurrenderOnLanding")),
            }
    return output


def main():
    parser = argparse.ArgumentParser(
        description="Extract Nuclear Escalation logistics and mobile-fire overlays"
    )
    parser.add_argument("mission", help="Path to nuclear_escalation_tdm.blkx")
    parser.add_argument(
        "--output",
        default="mission_logic.json",
        help="Output JSON path (default: mission_logic.json)",
    )
    parser.add_argument(
        "--templates-dir",
        help="Directory containing reusable nuclear escalation templates",
    )
    args = parser.parse_args()

    with open(args.mission, "r", encoding="utf-8") as source:
        mission = json.load(source)
    mission_documents = load_mission_documents(args.templates_dir)
    apply_rank_tables(mission, mission_documents)

    object_groups = mission.get("units", {}).get("objectGroups", [])
    registry = TemplateRegistry(load_template_documents(
        args.templates_dir,
        ("common.blkx", "factory_equip.blkx", "factory_tank.blkx",
         "strongpoints.blkx", "airfields.blkx", "sam_sites.blkx"),
    ))
    sites = []
    mlrs_tbm_targets = []
    for unit in object_groups:
        category = mission_site_category(unit, registry)
        if not category:
            continue
        site = {
            "name": unit["name"],
            "unit_class": unit["unit_class"],
            "team": unit.get("props", {}).get("army"),
            "category": category,
            "world_pos": matrix_position(unit["tm"]),
        }
        sites.append(site)
        if contains_target_tag(unit.get("additionalEcsTemplates", {})):
            mlrs_tbm_targets.append(site)

    area_definitions = mission.get("areas", {})
    # Since 2.61 the launchers are defined in imported ground-set files. Their
    # spawn and move areas stay in the mission, so a launcher whose spawn area
    # this map lacks is never spawned (its trigger checks objectExists). The
    # first definition is kept; the per-era vehicle is in map_data.
    imported = imported_documents(mission, mission_documents)
    tank_models = list(mission.get("units", {}).get("tankModels", []))
    mission_unit_names = {unit.get("name") for unit in tank_models}
    for document in imported:
        units = document.get("units", {})
        for unit in units.get("tankModels", []) if isinstance(units, dict) else []:
            name = unit.get("name") if isinstance(unit, dict) else None
            spawn_area_name = launcher_spawn_area_name(name or "")
            if (
                not spawn_area_name
                or name in mission_unit_names
                or spawn_area_name not in area_definitions
            ):
                continue
            mission_unit_names.add(name)
            tank_models.append(unit)
    mobile_fire_units = []
    for unit in tank_models:
        name = unit.get("name", "")
        spawn_area_name = launcher_spawn_area_name(name)
        # Coastal batteries are placed in map_data; the page has no coastal
        # spawn/move-area layer yet, and they are not MLRS or TBMs.
        if not spawn_area_name or "_coastal_battery_" in name:
            continue
        unit_type = "mlrs" if "_mlrs_" in name else "tbm"

        spawn_area = area_definitions.get(spawn_area_name)
        move_areas = []
        for index in range(1, 10):
            area_name = f"{name}__move_area_0{index}"
            area = area_definitions.get(area_name)
            if not area:
                break
            move_areas.append(
                {
                    "name": area_name,
                    "center": matrix_position(area["tm"]),
                    "radius": round(matrix_radius(area["tm"]), 2),
                }
            )

        mobile_fire_units.append(
            {
                "name": name,
                "unit_class": unit["unit_class"],
                "team": unit.get("props", {}).get("army"),
                "unit_type": unit_type,
                "spawn_area": (
                    {
                        "name": spawn_area_name,
                        "center": matrix_position(spawn_area["tm"]),
                        "radius": round(matrix_radius(spawn_area["tm"]), 2),
                    }
                    if spawn_area
                    else None
                ),
                "move_areas": move_areas,
            }
        )

    bomber_spawns = []
    bomber_pattern = re.compile(r"^t([12])_nuclear_strategic_bomber_spawn_(\d+)$")
    for area_name, area in area_definitions.items():
        match = bomber_pattern.match(area_name)
        if not match or not isinstance(area, dict) or "tm" not in area:
            continue
        team = int(match.group(1))
        bomber_spawns.append(
            {
                "name": area_name,
                "team": team,
                "aircraft": "tu_95m" if team == 1 else "b_52h",
                "world_pos": matrix_position(area["tm"]),
            }
        )

    factories = [
        site
        for site in sites
        if site["category"] in {"fuel_factory", "ammo_factory"}
    ]
    assemblies = [site for site in sites if site["category"] == "assembly_area"]

    convoys = extract_convoy_compositions(args.templates_dir)
    rule_constants = extract_rule_constants(args.templates_dir, convoys)
    capture_radii = rule_constants["capture_radii"]
    for site in sites:
        site["capture_radius"] = capture_radii.get(site["category"])

    mission_settings = mission.get("mission_settings", {}).get("mission", {})
    respawn_rules = extract_respawn_rules(mission, imported)
    airfield_rules = extract_airfield_rules(mission)
    template_restore = extract_template_restore_metadata(args.templates_dir)
    runtime_constants = extract_runtime_constants(args.templates_dir)
    static_no_respawn = [
        "SAM-site launchers and radars (tank+sam_site_unit)",
        "Airfield AA unless its selected template inherits a restore timer",
        "Strongpoint vehicles",
        "Airfields (destruction is a victory condition)",
        "Ships (no mission-level respawn timer found)",
        "Dynamically produced resource convoys and armoured columns",
    ]

    output = {
        "sites": sites,
        "likely_convoy_links": nearest_links(factories, assemblies),
        "likely_armored_links": nearest_armored_links(assemblies, sites),
        "mobile_fire_units": mobile_fire_units,
        "bomber_spawns": bomber_spawns,
        "mlrs_tbm_targets": mlrs_tbm_targets,
        "mission_settings": {
            "score_limit": mission_settings.get("scoreLimit"),
            "time_limit_seconds": mission_settings.get("timeLimit"),
            "escalation_thresholds": [
                mission_settings.get("nuclearEscalationStage1"),
                mission_settings.get("nuclearEscalationStage2"),
                mission_settings.get("nuclearEscalationStage3"),
            ],
            "allowed_unit_types": mission_settings.get("allowedUnitTypes", {}),
        },
        "airfield_rules": airfield_rules,
        "respawn_rules": respawn_rules,
        "template_restore": template_restore,
        "runtime_constants": runtime_constants,
        "no_fixed_respawn": static_no_respawn,
        "convoys": convoys,
        "rules": {
            "capture": {
                "radii": capture_radii,
                "tickets_by_capture": rule_constants["tickets_by_capture"],
            },
            "resource_factory": {
                **rule_constants["resource_factory"],
                "repair_seconds": template_restore.get("depot_repair_seconds"),
            },
            "tank_factory": rule_constants["tank_factory"],
            "mobile_fire": {
                "destination": "center of a randomly chosen non-repeating move area",
                "travel_speed": rule_constants["mobile_fire_travel_speed"],
                "rearm_seconds": runtime_constants.get("mobile_fire_rearm_seconds"),
                "target_choice": "nearest living enemy with mlrs_tbm_target tag",
            },
            "respawn": {
                "description": "Mission-level timers; dynamically produced columns have no fixed respawn timer",
                "fixed": respawn_rules,
                "no_fixed_timer": static_no_respawn,
            },
        },
    }

    output_path = os.path.abspath(args.output)
    with open(output_path, "w", encoding="utf-8") as destination:
        json.dump(output, destination, separators=(",", ":"))

    print(
        f"Saved {len(sites)} logistics/capture sites, "
        f"{len(mobile_fire_units)} MLRS/TBM units, "
        f"{len(bomber_spawns)} strategic-bomber spawns, "
        f"{len(mlrs_tbm_targets)} tagged targets, and "
        f"{len(output['likely_convoy_links'])} likely convoy links plus "
        f"{len(output['likely_armored_links'])} likely armored-column links "
        f"to {output_path}"
    )


if __name__ == "__main__":
    main()
