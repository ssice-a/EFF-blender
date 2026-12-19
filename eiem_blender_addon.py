bl_info = {
    "name": "EFF Resource Package",
    "author": "EFF",
    "version": (0, 50, 44),
    "blender": (5, 2, 0),
    "location": "File > Import/Export > EFF package",
    "category": "Import-Export",
}

import configparser
import base64
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import zlib
import math
import uuid
import importlib.util
import threading
import subprocess
import numpy as np
from pathlib import Path
from collections import defaultdict

import bpy
import bmesh
from bpy.props import StringProperty, BoolProperty, PointerProperty, FloatProperty, IntProperty, CollectionProperty, EnumProperty
from bpy_extras.io_utils import ImportHelper, ExportHelper
from mathutils import Matrix, Quaternion, Vector
try:
    from . import eiem_shared_resources as shared_resources
    from . import eiem_controls_import as controls_import
except ImportError:
    import eiem_shared_resources as shared_resources
    import eiem_controls_import as controls_import


# Blender does not expose a persistent revision number for every editable
# Mesh/Image field. Keep content revisions in this process so native snapshot
# reuse never crosses a Blender restart or enters a published Mod.
_EXPORT_DIRTY_SERIAL = defaultdict(int)
_EXPORT_IN_PROGRESS = False
_EXPORT_SKELETON_TOKENS = None


@bpy.app.handlers.persistent
def _eiem_export_dirty_depsgraph_update(_scene, depsgraph):
    """Record changed Blender IDs without doing work during an export."""
    if _EXPORT_IN_PROGRESS:
        return
    for update in depsgraph.updates:
        owner = getattr(update, "id", None)
        if owner is None or not hasattr(owner, "as_pointer"):
            continue
        # Depsgraph updates expose evaluated copies. Cache keys use the
        # authoring datablock, so always fold the update back to ``original``
        # when Blender provides it.
        original = getattr(owner, "original", None)
        if original is not None and hasattr(original, "as_pointer"):
            owner = original
        _EXPORT_DIRTY_SERIAL[int(owner.as_pointer())] += 1


@bpy.app.handlers.persistent
def _eiem_export_load_post(_filepath):
    # Blender removes non-persistent handlers when opening a project. Cache
    # state belongs to one author scene, including its datablock pointers.
    _EXPORT_DIRTY_SERIAL.clear()
    native_export._NATIVE_SNAPSHOT_CACHE.clear()
    native_export._NATIVE_MATERIAL_FIELDS_CACHE.clear()
    native_export._TEXTURE_PAYLOAD_CACHE.clear()
    native_export._PUBLISHED_MESH_INPUTS.clear()
    native_export._PHYSICS_PAYLOAD_CACHE.clear()


def _owner_property_digest(owner):
    """Hash ID properties that are not covered by depsgraph revisions."""
    if owner is None or not hasattr(owner, "keys"):
        return ""
    digest = hashlib.sha1()
    for key in sorted(str(key) for key in owner.keys()):
        digest.update(key.encode("utf-8", "replace"))
        digest.update(b"=")
        try:
            value = owner[key]
            # RNA wrappers' repr describes their type/extent, not contents.
            # Rest bindings can be edited in place without a depsgraph event.
            if hasattr(value, 'to_list'):
                value = value.to_list()
            elif hasattr(value, 'to_dict'):
                value = value.to_dict()
            value = repr(value)
        except (KeyError, RuntimeError, TypeError):
            value = "<unreadable>"
        digest.update(value.encode("utf-8", "replace"))
        digest.update(b";")
    return digest.hexdigest()


def _owner_revision(owner):
    if owner is None or not hasattr(owner, "as_pointer"):
        return ("", 0, "")
    return (
        type(owner).__name__,
        getattr(owner, 'session_uid', owner.as_pointer()),
        _EXPORT_DIRTY_SERIAL.get(int(owner.as_pointer()), 0),
        _owner_property_digest(owner),
    )


def _shape_key_digest(mesh):
    """Fingerprint shape-key payloads serialized into a Mesh resource."""
    shape_keys = getattr(mesh, "shape_keys", None)
    if shape_keys is None:
        return ""
    digest = hashlib.sha1()
    blocks = list(getattr(shape_keys, "key_blocks", ()))
    digest.update(struct.pack("<I", len(blocks)))
    for block in blocks:
        for value in (
                str(block.name),
                str(block.relative_key.name if block.relative_key else ""),
                str(block.vertex_group)):
            encoded = value.encode("utf-8", "replace")
            digest.update(struct.pack("<I", len(encoded)))
            digest.update(encoded)
        points = block.data
        digest.update(struct.pack("<I", len(points)))
        coordinates = np.empty(len(points) * 3, dtype='<f4')
        points.foreach_get('co', coordinates)
        digest.update(coordinates.tobytes())
    return digest.hexdigest()


def _mesh_slot_digest(obj):
    """Fingerprint material slots and polygon assignments used by write_mesh."""
    mesh = getattr(obj, "data", None)
    if mesh is None:
        return ""
    digest = hashlib.sha1()
    materials = list(mesh.materials)
    digest.update(struct.pack("<I", len(materials)))
    for material in materials:
        digest.update(struct.pack(
            "<Q", int(material.as_pointer()) if material else 0))
        encoded = str(material.name if material else "").encode(
            "utf-8", "replace")
        digest.update(struct.pack("<I", len(encoded)))
        digest.update(encoded)
    polygons = mesh.polygons
    digest.update(struct.pack("<I", len(polygons)))
    slots = np.empty(len(polygons), dtype='<i4')
    polygons.foreach_get('material_index', slots)
    digest.update(slots.tobytes())
    return digest.hexdigest()


def _skeleton_export_token(armature):
    """Fingerprint rest binding inputs, independently of pose evaluation."""
    if armature is None:
        return None
    cache = globals().get('_EXPORT_SKELETON_TOKENS')
    key = int(armature.as_pointer())
    if cache is not None and key in cache:
        return cache[key]
    digest = hashlib.sha1()
    for bone in armature.data.bones:
        for value in (bone.name, bone.parent.name if bone.parent else '',
                      _owner_property_digest(bone)):
            encoded = value.encode('utf-8', 'replace')
            digest.update(struct.pack('<I', len(encoded)))
            digest.update(encoded)
        digest.update(struct.pack('<16d', *(v for row in bone.matrix_local for v in row)))
    result = (int(armature.as_pointer()), int(armature.data.as_pointer()),
            _owner_property_digest(armature), _owner_property_digest(armature.data),
            digest.hexdigest())
    if cache is not None:
        cache[key] = result
    return result


def _mesh_resource_token(obj):
    if _eiem_export_dirty_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        native_export._NATIVE_SNAPSHOT_CACHE.clear()
        return None  # Reuse is unsafe without the edit revision tracker.
    if bpy.context.view_layer.objects.get(obj.name) != obj:
        return None  # Excluded collections may not emit evaluated Mesh updates.
    mesh = getattr(obj, "data", None)
    armature = next((modifier.object for modifier in obj.modifiers
                     if modifier.type == "ARMATURE" and modifier.object), None)
    shape_keys = getattr(mesh, "shape_keys", None)
    return (
        "mesh-v5",
        (obj.session_uid, _owner_property_digest(obj)),
        _owner_revision(mesh),
        _owner_revision(shape_keys),
        _skeleton_export_token(armature),
        tuple(group.name for group in obj.vertex_groups),
        _shape_key_digest(mesh),
        _mesh_slot_digest(obj),
    )


if __package__:
    from . import eiem_release as release_check
    from . import eiem_format as format_io
    from . import eiem_lod as lod
    from . import eiem_native_export as native_export
    from . import eiem_export_review as export_review
    from . import eiem_physics_authoring as physics_authoring
    from . import eiem_material_editor as material_editor
    from . import eiem_effect_editor as effect_editor
    from . import eiem_shortcut_ui as shortcut_ui
    from . import eiem_blender_controls as controls
    from . import eiem_shape_animation as shape_animation
    from . import eiem_animation_mod
    from . import eiem_material_animation as material_animation
    from . import eiem_bone_animation as bone_animation
    from . import eiem_animation as animation_io
    from . import eiem_face_rig as face_rig
    from . import eiem_face_ui as face_ui
else:
    face_rig = sys.modules.get("eiem_face_rig")
    if face_rig is None:
        _face_rig_spec = importlib.util.spec_from_file_location(
            "eiem_face_rig", Path(__file__).with_name("eiem_face_rig.py"))
        face_rig = importlib.util.module_from_spec(_face_rig_spec)
        sys.modules[_face_rig_spec.name] = face_rig
        _face_rig_spec.loader.exec_module(face_rig)
    import eiem_animation_mod
    import eiem_export_review as export_review
    _release_spec = importlib.util.spec_from_file_location(
        "eiem_release", Path(__file__).with_name("eiem_release.py"))
    release_check = importlib.util.module_from_spec(_release_spec)
    _release_spec.loader.exec_module(release_check)
    _format_spec = importlib.util.spec_from_file_location(
        "eiem_format", Path(__file__).with_name("eiem_format.py"))
    format_io = importlib.util.module_from_spec(_format_spec)
    _format_spec.loader.exec_module(format_io)
    _lod_spec = importlib.util.spec_from_file_location(
        "eiem_lod", Path(__file__).with_name("eiem_lod.py"))
    lod = importlib.util.module_from_spec(_lod_spec)
    _lod_spec.loader.exec_module(lod)
    _native_spec = importlib.util.spec_from_file_location(
        "eiem_native_export", Path(__file__).with_name("eiem_native_export.py"))
    native_export = importlib.util.module_from_spec(_native_spec)
    _native_spec.loader.exec_module(native_export)
    _physics_spec = importlib.util.spec_from_file_location(
        "eiem_physics_authoring", Path(__file__).with_name("eiem_physics_authoring.py"))
    physics_authoring = importlib.util.module_from_spec(_physics_spec)
    _physics_spec.loader.exec_module(physics_authoring)
    _material_spec = importlib.util.spec_from_file_location(
        "eiem_material_editor", Path(__file__).with_name("eiem_material_editor.py"))
    material_editor = importlib.util.module_from_spec(_material_spec)
    _material_spec.loader.exec_module(material_editor)
    import eiem_effect_editor as effect_editor
    import eiem_shortcut_ui as shortcut_ui
    _controls_spec = importlib.util.spec_from_file_location(
        "eiem_blender_controls", Path(__file__).with_name("eiem_blender_controls.py"))
    controls = importlib.util.module_from_spec(_controls_spec)
    _controls_spec.loader.exec_module(controls)


if not __package__:
    _shape_animation_spec = importlib.util.spec_from_file_location("eiem_shape_animation", Path(__file__).with_name("eiem_shape_animation.py"))
    shape_animation = importlib.util.module_from_spec(_shape_animation_spec)
    sys.modules[_shape_animation_spec.name] = shape_animation
    _shape_animation_spec.loader.exec_module(shape_animation)
    import eiem_material_animation as material_animation
    _bone_animation_spec = importlib.util.spec_from_file_location(
        "eiem_bone_animation", Path(__file__).with_name("eiem_bone_animation.py"))
    bone_animation = importlib.util.module_from_spec(_bone_animation_spec)
    _bone_animation_spec.loader.exec_module(bone_animation)
    _animation_spec = importlib.util.spec_from_file_location(
        "eiem_animation", Path(__file__).with_name("eiem_animation.py"))
    animation_io = importlib.util.module_from_spec(_animation_spec)
    _animation_spec.loader.exec_module(animation_io)
    face_ui = sys.modules.get("eiem_face_ui")
    if face_ui is None:
        _face_ui_spec = importlib.util.spec_from_file_location(
            "eiem_face_ui", Path(__file__).with_name("eiem_face_ui.py"))
        face_ui = importlib.util.module_from_spec(_face_ui_spec)
        sys.modules[_face_ui_spec.name] = face_ui
        _face_ui_spec.loader.exec_module(face_ui)


# Preserve the standalone add-on's public Python surface for authoring scripts
# while keeping control behavior in one focused module.
parse_json_property = controls.parse_json_property
author_identity = controls.author_identity
add_shape_control = controls.add_shape_control
sync_new_shape_controls = controls.sync_new_shape_controls
shape_channel_name = controls.shape_channel_name
switch_groups = controls.switch_groups
switch_states = controls.switch_states
switch_state_values = controls.switch_state_values
switch_meshes = controls.switch_meshes
switch_members = controls.switch_members
capture_switch_state = controls.capture_switch_state
validate_switch_key = controls.validate_switch_key
switch_key_from_event = controls.switch_key_from_event
classify_switch_key_event = controls.classify_switch_key_event
set_switch_group_key = controls.set_switch_group_key
material_switch_definition = controls.material_switch_definition
material_switch_export_options = controls.material_switch_export_options
set_shape_control_hotkey = controls.set_shape_control_hotkey
add_switch_state = controls.add_switch_state
set_switch_state_order = controls.set_switch_state_order
reorder_switch_state = controls.reorder_switch_state
set_switch_default = controls.set_switch_default
restore_switch_preview = controls.restore_switch_preview
preview_switch = controls.preview_switch
assign_switch_meshes = controls.assign_switch_meshes
add_switch_members = controls.add_switch_members
remove_switch_members = controls.remove_switch_members
create_switch_group = controls.create_switch_group
restore_mesh_source_binding = controls.restore_mesh_source_binding
delete_switch_group = controls.delete_switch_group
mesh_source_identity = controls.mesh_source_identity
plan_switch_export = controls.plan_switch_export
plan_shape_controls = controls.plan_shape_controls


# Keep the existing add-on scripting API while LOD policy lives in one module.
LOD_TOKEN_RE = lod.LOD_TOKEN_RE
mesh_lod_level = lod.mesh_lod_level
mesh_lod_family = lod.mesh_lod_family
mesh_export_template = lod.mesh_export_template


def _lod_candidates(objects):
    candidates = list(bpy.data.objects)
    packages = {str(obj.get('eiem_author_package', '')) for obj in objects}
    for package in sorted(packages - {''}):
        manifest = Path(package) / 'source/manifest.json'
        if manifest.is_file():
            source = json.loads(manifest.read_text('utf-8-sig'))
            candidates.extend(lod.source_mesh_candidates(
                package, source['resources'], source.get('rendererUses', ())))
    return candidates


def discover_mesh_lods(obj, candidates=None):
    return lod.discover_mesh_lods(
        obj, candidates if candidates is not None else _lod_candidates([obj]))


def expand_lod_plan(plan, target_levels, candidates=None):
    return lod.expand_lod_plan(
        plan, target_levels,
        candidates if candidates is not None else _lod_candidates(plan['objects']),
        mesh_source_identity)


def lod_levels_for_export(mesh_objects, selected_levels=None, all_levels=False):
    mesh_objects = list(mesh_objects)
    return lod.lod_levels_for_export(
        mesh_objects, _lod_candidates(mesh_objects), selected_levels, all_levels)


MAGIC_MESH = format_io.MAGIC_MESH
MAGIC_SKEL = format_io.MAGIC_SKEL

def is_unity_left_handed(coordinate):
    value = str(coordinate or "").lower()
    # model-z-up-left-handed was the experimental marker emitted by older
    # AnimeStudio builds. Those files still contain raw Unity buffers, so keep
    # it as a compatibility alias while new files use the explicit marker.
    return value in {"unity-y-up-left-handed", "model-z-up-left-handed"}


def unity_to_blender(value):
    """Convert Unity's left-handed Y-up vectors to Blender's right-handed space."""
    x, y, z = value
    return (-x, y, z)


def blender_to_unity(value):
    """Inverse of unity_to_blender for exported mesh channels."""
    x, y, z = value
    return (-x, y, z)


def unity_transform_matrix_to_blender_basis():
    return Matrix(((-1.0, 0.0, 0.0, 0.0),
                   (0.0, 0.0, -1.0, 0.0),
                   (0.0, 1.0, 0.0, 0.0),
                   (0.0, 0.0, 0.0, 1.0)))


def unity_transform_matrix_to_blender(matrix):
    """Move a Unity Y-up Transform matrix into the Z-up mesh editing space.

    Endfield's serialized Mesh buffers are already authored in Z-up model
    space, while prefab Transform TRS uses Unity's Y-up space.  The X flip
    changes handedness and the -Z/Y mapping puts both resources in the same
    Blender basis.  Conjugating the complete matrix preserves rotation and
    non-uniform scale instead of trying to remap quaternion components.
    """
    basis = unity_transform_matrix_to_blender_basis()
    return basis @ matrix @ basis.inverted()


# Re-export the stable scripting surface while the implementation lives in the
# Blender-independent format module.
Reader = format_io.Reader
Writer = format_io.Writer
parse_ini = format_io.parse_ini
safe_path = format_io.safe_path
read_mesh = format_io.read_mesh
read_skeleton = format_io.read_skeleton
validate_skeleton_nodes = format_io.validate_skeleton_nodes

def expand_material_defaults(material):
    """Expose inherited fields on an imported Mod Material, preserving its edits."""
    source = str(material.get("eiem_source", ""))
    if parse_json_property(material, "eiem_baseline_json", {}) != {"source": source}:
        return False
    asset = str(material.get("eiem_target_asset") or material.get("eiem_name", ""))
    baseline = format_io.material_import_defaults(source, asset, material.get("eff_material_import"))
    if not baseline:
        return False
    for name, value in list(baseline.items()):
        key = "eiem_" + name
        color_key = "eiem_color." + name[7:] if name.startswith("value4.") else ""
        if color_key and color_key in material:
            baseline["color." + name[7:]] = value
            del baseline[name]
            continue
        if key in material:
            # Preserve explicit overrides even if they match this snapshot's defaults.
            del baseline[name]
            continue
        material[key] = value
    baseline["source"] = source
    material["eiem_baseline_json"] = json.dumps(baseline, sort_keys=True, separators=(",", ":"))
    return True


def load_material(root, section, values, textures=None, material_import=None):
    # Material names and INI sections are local to their source package. Two
    # imported Mods can legitimately contain ``MaterialBody``; reusing the
    # global Blender name used to overwrite the first Mod's material silently.
    package = str(Path(root).resolve())
    material = next((item for item in bpy.data.materials
                     if str(item.get("eiem_author_package", "")) == package
                     and str(item.get("eiem_section", "")) == section), None)
    material = material or bpy.data.materials.new(section)
    material.use_nodes = True
    for key in list(material.keys()):
        if key.startswith("eiem_"):
            del material[key]
    # Put the paths users edit most often first in Blender's Custom Properties.
    # The original Texture section identity is retained separately so an
    # untouched material still round-trips to the same package resource.
    keys = list(values)
    ordered_keys = (
        [key for key in keys if key.startswith("texture.")] +
        [key for key in keys if key.startswith(("texture_scale.", "texture_offset."))] +
        [key for key in keys if not key.startswith(("texture.", "texture_scale.",
                                                    "texture_offset."))]
    )
    texture_bindings = {}
    for key in ordered_keys:
        value = values[key]
        if key in ("path", "target.path", "target.asset", "overrides", "_native_bindings"):
            continue
        if key.startswith("texture.") and textures and value in textures:
            texture_bindings[key] = str(textures[value].get("eiem_section", value))
            image_path = bpy.path.abspath(textures[value].filepath,
                                          library=textures[value].library)
            value = str(Path(image_path).resolve())
        material["eiem_" + key] = value
    material["eiem_section"] = section
    material["eiem_author_package"] = package
    if values.get("source"):
        material["eiem_source"] = values["source"]
    material["eiem_target_path"] = values.get("target.path", "")
    material["eiem_target_asset"] = values.get("target.asset", "")
    material["eiem_texture_sections_json"] = json.dumps(
        texture_bindings, separators=(",", ":"))
    # This authoring baseline is not a runtime setting. It lets a later export
    # write only properties changed in Blender while the Material payload still
    # clones the original game material for every property left untouched.
    baseline = {
        key: str(value) for key, value in values.items()
        if key not in ("path", "target.path", "target.asset", "overrides", "_native_bindings")
    }
    if "renderQueue" in baseline and "render_queue" not in baseline:
        baseline["render_queue"] = baseline["renderQueue"]
    for key, value in texture_bindings.items():
        baseline[key] = value
    if str(values.get("overrides", "false")).lower() == "true":
        baseline = {"source": values.get("source", "")}  # file is already an authored delta, not a game snapshot
    material["eiem_baseline_json"] = json.dumps(
        baseline, sort_keys=True, separators=(",", ":"))
    if values.get('_native_bindings'):
        material['eff_material_import'] = values['_native_bindings']
        if str(values.get("overrides", "false")).lower() == "true":
            expand_material_defaults(material)
    elif (Path(root) / 'source/manifest.json').is_file():
        from .eiem_effect_scene_material import Import
        material_import = material_import or Import()
        if material_import.available(root):
            record = material_import.capture(material)
            if (isinstance(record, dict) and
                    isinstance(record.get("value"), dict) and
                    "m_CustomRenderQueue" in record["value"] and
                    str(values.get("overrides", "false")).lower() != "true" and
                    "render_queue" not in baseline):
                baseline["render_queue"] = str(record["value"]["m_CustomRenderQueue"])
                material["eiem_baseline_json"] = json.dumps(
                    baseline, sort_keys=True, separators=(",", ":"))
    return material


def import_material_file(path, obj):
    """Import one EFFSOURCE .mat or Format 3 Material into the active slot."""
    path = Path(path).resolve()
    if obj is None or obj.type != "MESH":
        raise ValueError('请先选择要指定材质的网格')
    root = next((parent for parent in path.parents if (parent / "mod.ini").is_file()), None)
    if root is None:
        raise ValueError("所选材质不属于 EFFSOURCE 解包包或 Format 3 Mod；请保留配套 mod.ini。")
    parser = parse_ini(root)
    kind = format_io.package_kind(root, parser)
    if kind == "format2":
        raise ValueError("这是旧 Format 2 运行时 Mod；请在 Mod Manager 的修复页迁移后再导入。")
    if kind == "unknown":
        raise ValueError("材质目录既不是 AnimeStudio EFFSOURCE 解包包，也不是 Format 3 运行时 Mod。")
    resources = {section: dict(parser.items(section)) for section in parser.sections()}
    matches = [(section, values) for section, values in resources.items()
               if section.lower().startswith("material") and values.get("path") and
               safe_path(root, values["path"]) == path]
    if len(matches) != 1:
        raise ValueError("所选材质必须由 mod.ini 中唯一一个 Material 声明")
    section, declaration = matches[0]
    values = format_io.read_package_material(root, section, declaration, kind)
    textures = {}
    for key, texture_id in values.items():
        if not key.startswith("texture."):
            continue
        texture = resources.get(texture_id)
        if not texture or not texture_id.lower().startswith("texture"):
            raise ValueError("Material references an undeclared Texture: " + texture_id)
        if not texture.get("dds") and not texture.get("path"):
            continue
        textures[texture_id] = (
            format_io.package_texture_path(root, texture_id, texture, kind), texture)
    # Allocation happens only after reference validation. Failure leaves the
    # selected slot and every old Material/Image data block unchanged.
    created_images, material = [], None
    try:
        images = {}
        used = {str(i.get("eiem_section")): i for i in bpy.data.images if i.get("eiem_section")}
        for texture_id, (disk, texture_values) in textures.items():
            image = bpy.data.images.load(str(disk), check_existing=False)
            created_images.append(image)
            if image.size[0] <= 0 or image.size[1] <= 0:
                raise ValueError("无法解码贴图：" + str(disk))
            image_section = unique_texture_section(disk, used)
            image["eiem_section"] = image_section
            used[image_section] = image
            image["eiem_source_section"] = texture_id
            image["eiem_author_package"] = str(root)
            image["eiem_relative_path"] = texture_values.get(
                "path" if kind == "source" else "dds", "")
            image["eiem_native_resource_path"] = texture_values.get("path", "")
            image["eiem_source"] = texture_values.get("source", "")
            image["eiem_name"] = texture_values.get("name", disk.stem)
            image["eiem_target_path"] = texture_values.get("source.path") or texture_values.get("target.path", "")
            image["eiem_target_asset"] = texture_values.get("source.asset") or texture_values.get("target.asset", "")
            for key, default in (("linear", "false"), ("mipmaps", "true"), ("filter", "1"),
                                 ("wrap", "0"), ("aniso", "1"), ("mip_bias", "0")):
                if key == "linear" and kind == "format3" and key not in texture_values:
                    continue  # An omitted override inherits its logical template.
                image["eiem_" + key] = texture_values.get(key, default)
            image.colorspace_settings.name = "Non-Color" if image.get("eiem_linear", "false").lower() in ("true", "1") else "sRGB"
            images[texture_id] = image
        used_sections = {str(m.get("eiem_section", m.name)).lower() for m in bpy.data.materials}
        used_sections.update(m.name.lower() for m in bpy.data.materials)
        material_id = unique_export_section("Material" + path.stem, used_sections, "Material")
        material = load_material(root, material_id, values, images)
        material["eiem_material_file"] = declaration["path"]
        if obj.data.materials:
            obj.active_material = material
        else:
            obj.data.materials.append(material)
        return material
    except Exception:
        if material is not None:
            bpy.data.materials.remove(material)
        for image in created_images:
            bpy.data.images.remove(image)
        raise


def set_point_attribute(mesh, name, data_type, values, member):
    """Store one source value per Unity vertex in an editable Mesh attribute."""
    existing = mesh.attributes.get(name)
    if existing:
        mesh.attributes.remove(existing)
    attribute = mesh.attributes.new(name=name, type=data_type, domain="POINT")
    values = list(values)
    if hasattr(attribute.data, "foreach_set"):
        if member == "value":
            attribute.data.foreach_set(member, [float(value) for value in values])
        else:
            attribute.data.foreach_set(member, [component for value in values for component in value])
        return attribute
    for item, value in zip(attribute.data, values):
        setattr(item, member, value)
    return attribute


def get_point_attribute(mesh, name, member):
    attribute = mesh.attributes.get(name)
    if not attribute or attribute.domain != "POINT" or len(attribute.data) != len(mesh.vertices):
        return None
    if not attribute.data:
        return []
    if hasattr(attribute.data, "foreach_get"):
        if member == "value":
            values = [0.0] * len(attribute.data)
            attribute.data.foreach_get(member, values)
            return values
        width = len(getattr(attribute.data[0], member)) if attribute.data else 0
        values = [0.0] * (len(attribute.data) * width)
        attribute.data.foreach_get(member, values)
        return [tuple(values[index:index + width])
                for index in range(0, len(values), width)]
    return [tuple(getattr(item, member)) if member != "value" else float(item.value)
            for item in attribute.data]


# Blender's native UV layers are only two-dimensional.  EFF meshes may carry
# Z/W components and authored tangent frames, so those extra streams live in
# regular POINT attributes.  The mapping below is author data: it records
# which attribute belongs to which semantic/UV slot instead of making export
# depend on an attribute's display name.  Names are kept only for Blender's
# UI and for compatibility with older .blend files.
AUTHOR_ATTRIBUTE_MAP = "author_attribute_map_json"
UV_SLOT_MAP = "author_uv_slots_json"
LEGACY_ATTRIBUTE_MAP = "eff_attribute_map_json"
LEGACY_UV_SLOT_MAP = "eff_uv_slots_json"
AUTHOR_UV_DIMENSIONS = "author_uv_dimensions_json"
SOURCE_NORMAL_ATTRIBUTE = "SourceNormal"
TANGENT_ATTRIBUTE = "Tangent"
TANGENT_SIGN_ATTRIBUTE = "TangentSign"


def _attribute_map(mesh):
    value = parse_json_property(mesh, AUTHOR_ATTRIBUTE_MAP, None)
    if value is None:
        value = parse_json_property(mesh, LEGACY_ATTRIBUTE_MAP, {})
    return value if isinstance(value, dict) else {}


def _attribute_map_name(mesh, category, key):
    mapping = _attribute_map(mesh)
    values = mapping.get(category, {})
    if not isinstance(values, dict):
        return ""
    value = values.get(str(key), "")
    return str(value) if value else ""


def _attribute_is_point(mesh, name, data_type=None):
    attribute = mesh.attributes.get(name) if name else None
    if attribute is None or attribute.domain != "POINT":
        return False
    if len(attribute.data) != len(mesh.vertices):
        return False
    return data_type is None or attribute.data_type == data_type


def resolve_author_attribute(mesh, category, key, data_type=None):
    """Resolve an authored attribute through its semantic mapping.

    Imported meshes carry the mapping in ``author_attribute_map_json``.  When
    an older .blend has no map, use the semantic suffix only as a one-time
    compatibility fallback; the normal export path never requires a project
    prefix in the attribute name.
    """
    mapped = _attribute_map_name(mesh, category, key)
    if _attribute_is_point(mesh, mapped, data_type):
        return mapped

    if category == "uv_zw":
        channel = int(key)
        aliases = {
            "UV%d_ZW" % channel,
            "EFF_UV%d_ZW" % channel,
        }
        suffix = "_uv%d_zw" % channel
        candidates = [
            attribute.name for attribute in mesh.attributes
            if attribute.domain == "POINT"
            and (data_type is None or attribute.data_type == data_type)
            and (attribute.name in aliases
                 or attribute.name.casefold().endswith(suffix))
        ]
    else:
        aliases = {
            "source_normal": {"SourceNormal", "EFF_SourceNormal"},
            "tangent": {"Tangent", "EFF_Tangent"},
            "tangent_sign": {"TangentSign", "EFF_TangentSign"},
        }.get(str(key), set())
        candidates = [
            attribute.name for attribute in mesh.attributes
            if attribute.domain == "POINT"
            and (data_type is None or attribute.data_type == data_type)
            and attribute.name in aliases
        ]
    for candidate in candidates:
        if _attribute_is_point(mesh, candidate, data_type):
            return candidate
    return ""


def _set_author_attribute(mesh, category, key, name, data_type, values, member):
    attribute = set_point_attribute(mesh, name, data_type, values, member)
    mapping = _attribute_map(mesh)
    mapping.setdefault(category, {})[str(key)] = attribute.name
    mesh[AUTHOR_ATTRIBUTE_MAP] = json.dumps(mapping, separators=(",", ":"))
    return attribute


def _uv_slot_records(mesh):
    value = parse_json_property(mesh, UV_SLOT_MAP, None)
    if value is None:
        value = parse_json_property(mesh, LEGACY_UV_SLOT_MAP, [])
    return value if isinstance(value, list) else []


def normal_state_crc(mesh):
    """Fingerprint Blender's currently evaluated per-corner normals.

    Blender stores custom normals in an encoded split-normal space, so reading
    them back can introduce a small representation error. The fingerprint lets
    an untouched import export the exact source values while still making a
    real Blender normal edit observable to the writer.
    """
    if hasattr(mesh.loops, "foreach_get") and hasattr(mesh.corner_normals, "foreach_get"):
        # Preserve the original interleaved <I3f CRC, including saved .blend
        # baselines, while fetching RNA arrays only once. NumPy ships with Blender.
        count = min(len(mesh.loops), len(mesh.corner_normals))
        indices = np.empty(len(mesh.loops), dtype=np.int32)
        normals = np.empty(len(mesh.corner_normals) * 3, dtype=np.float32)
        mesh.loops.foreach_get("vertex_index", indices)
        mesh.corner_normals.foreach_get("vector", normals)
        records = np.empty(count, dtype=[("vertex", "<u4"), ("normal", "<f4", (3,))])
        records["vertex"] = indices[:count]
        records["normal"] = normals.reshape(-1, 3)[:count]
        return "%08x" % (zlib.crc32(records) & 0xFFFFFFFF)
    checksum = 0
    for loop, corner in zip(mesh.loops, mesh.corner_normals):
        checksum = zlib.crc32(
            struct.pack("<I3f", loop.vertex_index, *corner.vector), checksum)
    return "%08x" % (checksum & 0xFFFFFFFF)


def normal_state_matches_source(mesh, source_normals, minimum_alignment=0.9998):
    """Ignore Blender's harmless split-normal re-encoding after save/update.

    A real normal edit still changes direction beyond the same tolerance used
    by the import round-trip check. Undefined zero corner normals may use a
    valid source point normal; missing or invalid source values still mismatch.
    """
    if source_normals is None or len(source_normals) != len(mesh.vertices):
        return False
    for loop, corner in zip(mesh.loops, mesh.corner_normals):
        source = Vector(source_normals[loop.vertex_index])
        current = Vector(corner.vector)
        if not all(math.isfinite(value) for value in source) or not all(
                math.isfinite(value) for value in current):
            return False
        source_length_squared = source.length_squared
        current_length_squared = current.length_squared
        if source_length_squared <= 1e-20:
            return False
        if current_length_squared <= 1e-20:
            continue
        if source.normalized().dot(current.normalized()) < minimum_alignment:
            return False
    return True


def unique_shape_key_name(obj, requested):
    requested = requested or "Shape"
    if not obj.data.shape_keys or requested not in obj.data.shape_keys.key_blocks:
        return requested
    index = 2
    while "%s.%03d" % (requested, index) in obj.data.shape_keys.key_blocks:
        index += 1
    return "%s.%03d" % (requested, index)


def import_blend_shapes(obj, payload):
    channels = payload.get("blend_channels") or []
    frames = payload.get("blend_frames") or []
    vertices = payload.get("blend_vertices") or []
    weights = payload.get("blend_weights") or []
    if not channels:
        return

    basis = obj.shape_key_add(name="Basis", from_mix=False)
    metadata = []
    frame_serial = 0
    for channel_name, name_hash, frame_index, frame_count in channels:
        channel_metadata = {"name": channel_name, "hash": int(name_hash), "frames": []}
        for offset in range(frame_count):
            source_frame_index = frame_index + offset
            if source_frame_index >= len(frames):
                raise ValueError("blend-shape channel references a missing frame")
            frame_name, first_vertex, vertex_count, has_normals, has_tangents, has_additional = frames[source_frame_index]
            weight = float(weights[source_frame_index]) if source_frame_index < len(weights) else 100.0
            requested = channel_name if frame_count == 1 else "%s@%g" % (channel_name, weight)
            key_name = unique_shape_key_name(obj, requested)
            key = obj.shape_key_add(name=key_name, from_mix=False)
            normal_values = [(0.0, 0.0, 0.0)] * len(obj.data.vertices)
            tangent_values = [(0.0, 0.0, 0.0)] * len(obj.data.vertices)
            end = min(len(vertices), first_vertex + vertex_count)
            for vertex_index, delta_position, delta_normal, delta_tangent in vertices[first_vertex:end]:
                if vertex_index >= len(obj.data.vertices):
                    raise ValueError("blend-shape vertex index is outside the mesh")
                converted = unity_to_blender(delta_position) if is_unity_left_handed(payload["coordinate"]) else delta_position
                key.data[vertex_index].co = basis.data[vertex_index].co + Vector(converted)
                if has_normals:
                    normal_values[vertex_index] = (unity_to_blender(delta_normal)
                                                   if is_unity_left_handed(payload["coordinate"])
                                                   else delta_normal)
                if has_tangents:
                    tangent_values[vertex_index] = (unity_to_blender(delta_tangent)
                                                    if is_unity_left_handed(payload["coordinate"])
                                                    else delta_tangent)
            normal_attribute = ""
            tangent_attribute = ""
            if has_normals:
                normal_attribute = "EFF_MorphNormal_%03d" % frame_serial
                set_point_attribute(obj.data, normal_attribute, "FLOAT_VECTOR", normal_values, "vector")
            if has_tangents:
                tangent_attribute = "EFF_MorphTangent_%03d" % frame_serial
                set_point_attribute(obj.data, tangent_attribute, "FLOAT_VECTOR", tangent_values, "vector")
            channel_metadata["frames"].append({
                "key": key_name,
                "weight": weight,
                "source_name": frame_name,
                "normal_attribute": normal_attribute,
                "tangent_attribute": tangent_attribute,
                "has_additional_normals": bool(has_additional),
            })
            frame_serial += 1
        metadata.append(channel_metadata)
    obj.data["eiem_blend_shapes_json"] = json.dumps(metadata, separators=(",", ":"))
    obj.data["eiem_blend_additional_json"] = json.dumps(
        payload.get("additional") or [], separators=(",", ":"))


def make_mesh(section, payload):
    count = payload["vertex_count"]
    raw_vertices = [(payload["vertices"][i * 3], payload["vertices"][i * 3 + 1],
                     payload["vertices"][i * 3 + 2]) for i in range(count)]
    verts = [unity_to_blender(value) if is_unity_left_handed(payload["coordinate"])
             else value for value in raw_vertices]
    faces = []
    face_submesh = []
    reverse_winding = is_unity_left_handed(payload["coordinate"])
    for submesh_index, (_, start, length, *_rest) in enumerate(payload["submeshes"]):
        end = min(len(payload["indices"]), start + length)
        for index in range(start, end - 2, 3):
            tri = payload["indices"][index:index + 3]
            if len(tri) == 3 and all(value < count for value in tri):
                if reverse_winding:
                    tri = (tri[0], tri[2], tri[1])
                faces.append(tuple(tri))
                face_submesh.append(submesh_index)
    if not faces:
        for index in range(0, len(payload["indices"]) - 2, 3):
            tri = payload["indices"][index:index + 3]
            if all(value < count for value in tri):
                if reverse_winding:
                    tri = (tri[0], tri[2], tri[1])
                faces.append(tuple(tri)); face_submesh.append(0)
    mesh = bpy.data.meshes.new(section)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    loop_vertices = mesh_loop_vertex_indices(mesh)
    mesh["eiem_section"] = section
    mesh["eiem_source"] = payload["source"]
    mesh["eiem_coordinate_space"] = payload["coordinate"]
    mesh["eiem_asset"] = payload["name"]
    # EFF meshes store one authored normal per vertex. Put those values into
    # Blender's native custom split-normal channel so the viewport, modifiers
    # and normal-editing tools use the game normals rather than a hidden copy.
    # Smooth faces are required for custom normals to drive shading.
    if len(payload["normals"]) == count * 3:
        normals = [tuple(payload["normals"][index * 3:index * 3 + 3]) for index in range(count)]
        if is_unity_left_handed(payload["coordinate"]):
            normals = [unity_to_blender(value) for value in normals]
        if hasattr(mesh.polygons, "foreach_set"):
            mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
        else:
            for polygon in mesh.polygons:
                polygon.use_smooth = True
        mesh.normals_split_custom_set([normals[index] for index in loop_vertices])
        mesh.update()
        # Lossless round-trip backup only. Viewport shading and normal-editing
        # tools use the native custom split normals set above.
        _set_author_attribute(
            mesh, "point", "source_normal", SOURCE_NORMAL_ATTRIBUTE,
            "FLOAT_VECTOR", normals, "vector")
    if len(payload["tangents"]) == count * 4:
        tangents = []
        signs = []
        for index in range(count):
            tangent = tuple(payload["tangents"][index * 4:index * 4 + 3])
            if is_unity_left_handed(payload["coordinate"]):
                tangent = unity_to_blender(tangent)
            tangents.append(tangent)
            signs.append(float(payload["tangents"][index * 4 + 3]))
        _set_author_attribute(
            mesh, "point", "tangent", TANGENT_ATTRIBUTE,
            "FLOAT_VECTOR", tangents, "vector")
        _set_author_attribute(
            mesh, "point", "tangent_sign", TANGENT_SIGN_ATTRIBUTE,
            "FLOAT", signs, "value")

    uv_dimensions = []
    uv_slots = []
    for channel, values in enumerate(payload["uvs"]):
        if not values:
            uv_dimensions.append(0)
            continue
        if not count or len(values) % count:
            raise ValueError("UV%d has an invalid component count" % channel)
        dimension = len(values) // count
        if dimension < 2 or dimension > 4:
            raise ValueError("UV%d uses unsupported dimension %d" % (channel, dimension))
        uv_dimensions.append(dimension)
        layer = mesh.uv_layers.new(name="UV%d" % channel)
        loop_uvs = [component
                    for vertex in loop_vertices
                    for component in values[vertex * dimension:vertex * dimension + 2]]
        if hasattr(layer.data, "foreach_set"):
            layer.data.foreach_set("uv", loop_uvs)
        else:
            for loop_index, vertex in enumerate(loop_vertices):
                start = vertex * dimension
                layer.data[loop_index].uv = values[start:start + 2]
        if dimension > 2:
            extras = []
            for vertex in range(count):
                start = vertex * dimension
                extras.append((float(values[start + 2]),
                               float(values[start + 3]) if dimension == 4 else 0.0))
            attribute_name = "UV%d_ZW" % channel
            _set_author_attribute(
                mesh, "uv_zw", channel, attribute_name,
                "FLOAT2", extras, "vector")
        else:
            attribute_name = ""
        uv_slots.append({
            "channel": channel,
            "layer": layer.name,
            "dimension": dimension,
            "zw": attribute_name,
        })
    while len(uv_dimensions) < 8:
        uv_dimensions.append(0)
    mesh[AUTHOR_UV_DIMENSIONS] = json.dumps(uv_dimensions, separators=(",", ":"))
    # Keep the old key for .blend files and tools that still inspect it.
    mesh["eiem_uv_dimensions_json"] = json.dumps(uv_dimensions, separators=(",", ":"))
    mesh[UV_SLOT_MAP] = json.dumps(uv_slots, separators=(",", ":"))

    colors = payload["colors"]
    if len(colors) >= count * 4 and hasattr(mesh, "color_attributes"):
        values = [tuple(colors[index * 4:index * 4 + 4]) for index in range(count)]
        attr = mesh.color_attributes.new(name="Color", type="FLOAT_COLOR", domain="POINT")
        if hasattr(attr.data, "foreach_set"):
            attr.data.foreach_set("color", colors[:count * 4])
        else:
            for item, value in zip(attr.data, values):
                item.color = value
    if hasattr(mesh.polygons, "foreach_set"):
        mesh.polygons.foreach_set("material_index", face_submesh)
    else:
        for polygon, submesh in zip(mesh.polygons, face_submesh):
            polygon.material_index = submesh
    if resolve_author_attribute(mesh, "point", "source_normal", "FLOAT_VECTOR"):
        mesh["eiem_normal_baseline_crc"] = normal_state_crc(mesh)
    return mesh


def skeleton_hierarchy_key(payload, retargets=None):
    nodes = tuple(
        (path, parent, tuple(position), tuple(rotation), tuple(scale), bool(source))
        for (path, parent, position, rotation, scale), source in zip(
            payload["nodes"], payload.get("source_nodes", [True] * len(payload["nodes"])))
    )
    return nodes, tuple(sorted((retargets or {}).items()))


def armature_bone_hash_lookup(armature):
    """Map Unity CRC32 path hashes to the shared armature's node indices."""
    lookup = {}
    for index, bone in enumerate(armature.data.bones):
        path = str(bone.get("eiem_path", bone.name))
        parts = path.split("/")
        for start in range(len(parts)):
            suffix = "/".join(parts[start:])
            digest = zlib.crc32(suffix.encode("utf-8")) & 0xffffffff
            candidates = lookup.setdefault(digest, [])
            if index not in candidates:
                candidates.append(index)
    return lookup


def resolve_mesh_bone_palette(payload, armature, legacy_palette=None):
    hashes = payload.get("bone_hashes") or []
    bindposes = payload.get("bindposes") or []
    if not payload.get("skin"):
        return []
    if not hashes or len(hashes) != len(bindposes):
        raise ValueError(
            "%s has skin data but no complete bone hash palette" % payload.get("name", "Mesh"))
    paths = payload.get("bone_paths") or []
    if paths:
        if len(paths) != len(bindposes):
            raise ValueError("%s has an incomplete bone path palette" % payload.get("name", "Mesh"))
        by_path = {str(bone.get("eiem_path", bone.name)): index
                   for index, bone in enumerate(armature.data.bones)}
        missing = [path for path in paths if path not in by_path]
        if missing:
            raise ValueError("%s bone path is absent from the shared skeleton: %s" %
                             (payload.get("name", "Mesh"), missing[0]))
        return [by_path[path] for path in paths]
    if legacy_palette is not None:
        palette = [int(value) for value in legacy_palette]
        if len(palette) != len(bindposes) or any(
                value < 0 or value >= len(armature.data.bones) for value in palette):
            raise ValueError("%s has an invalid renderer bone palette" % payload.get("name", "Mesh"))
        return palette
    lookup = armature_bone_hash_lookup(armature)
    palette = []
    for value in hashes:
        candidates = lookup.get(int(value), [])
        if not candidates:
            raise ValueError(
                "%s bone hash %u is absent from the shared skeleton" %
                (payload.get("name", "Mesh"), int(value)))
        if len(candidates) != 1:
            raise ValueError(
                "%s bone hash %u is ambiguous in the shared skeleton" %
                (payload.get("name", "Mesh"), int(value)))
        palette.append(candidates[0])
    return palette


def bind_mesh_weights(obj, payload, armature, palette):
    """Create Blender vertex groups from the EFF bone-index palette."""
    if not obj or not armature or not payload.get("skin"):
        return
    bones = list(armature.data.bones)
    # BoneWeight indices address the Mesh's compact bone palette, not the
    # complete prefab hierarchy. The palette is resolved from Mesh bone hashes
    # and belongs to the Mesh/armature binding, never to the Armature resource.
    groups = {}
    for palette_index, node_index in enumerate(palette):
        if 0 <= node_index < len(bones):
            bone = bones[node_index]
            groups[palette_index] = obj.vertex_groups.get(bone.name) or obj.vertex_groups.new(name=bone.name)
    for vertex_index, (weights, indices) in enumerate(payload["skin"]):
        if vertex_index >= len(obj.data.vertices):
            break
        for weight, bone_index in zip(weights, indices):
            if weight <= 0.0 or bone_index not in groups:
                continue
            groups[bone_index].add([vertex_index], float(weight), "REPLACE")


def bind_mesh_weights_from_paths(obj, payload):
    """Restore editable weights when a Mod has no imported Skeleton resource."""
    skin = payload.get("skin") or []
    if not obj or not skin:
        return
    paths = payload.get("bone_paths") or []
    bindposes = payload.get("bindposes") or []
    if not paths or len(paths) != len(bindposes) or len(set(paths)) != len(paths):
        raise ValueError(
            "%s has skin data but no complete, unique bone path palette" % obj.name)

    used_slots = set()
    for weights, indices in skin:
        for weight, palette_index in zip(weights, indices):
            if weight <= 0.0:
                continue
            if not 0 <= palette_index < len(paths):
                raise ValueError("%s skin data references an invalid bone slot" % obj.name)
            used_slots.add(palette_index)

    groups = {}
    group_paths = {}
    for palette_index in sorted(used_slots):
        path = str(paths[palette_index])
        name = path.rsplit("/", 1)[-1] or "root"
        group = obj.vertex_groups.new(name=name)
        groups[palette_index] = group
        group_paths[group.name] = path

    for vertex_index, (weights, indices) in enumerate(skin):
        if vertex_index >= len(obj.data.vertices):
            raise ValueError("%s skin data has more vertices than its Mesh" % obj.name)
        for weight, palette_index in zip(weights, indices):
            if weight > 0.0:
                groups[palette_index].add(
                    [vertex_index], float(weight), "REPLACE")

    obj["eiem_vertex_group_bone_paths_json"] = json.dumps(
        group_paths, separators=(",", ":"))


def make_armature(section, payload, collection):
    armature = bpy.data.armatures.new(section)
    obj = bpy.data.objects.new(section, armature)
    collection.objects.link(obj)
    obj["eiem_section"] = section
    obj["eiem_coordinate_space"] = payload["coordinate"]
    obj["eiem_source"] = ""
    obj["eiem_root_bone_index"] = int(payload.get("root_bone", -1))
    edit = bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bones = []
    source_world_matrices = []
    edit_world_matrices = []
    for index, (path, parent, position, rotation, scale) in enumerate(payload["nodes"]):
        # Skeleton node transforms are local to their parent. Blender edit
        # bones use armature-space coordinates, so compose the hierarchy here
        # instead of placing every child at an unrelated local position.
        quaternion = Quaternion((rotation[3], rotation[0], rotation[1], rotation[2]))
        local = Matrix.LocRotScale(Vector(position), quaternion, Vector(scale))
        if 0 <= parent < len(source_world_matrices):
            local = source_world_matrices[parent] @ local
        source_world_matrices.append(local)
        edit_matrix = (unity_transform_matrix_to_blender(local)
                       if is_unity_left_handed(payload["coordinate"])
                       else local.copy())
        edit_world_matrices.append(edit_matrix)
        bone = armature.edit_bones.new(path.rsplit("/", 1)[-1] or "root")
        bone.head = edit_matrix.translation
        bone.tail = edit_matrix.translation + (edit_matrix.to_3x3() @ Vector((0.0, 0.05, 0.0)))
        if (bone.tail - bone.head).length < 0.0001:
            bone.tail = bone.head + Vector((0.0, 0.05, 0.0))
        bone["eiem_path"] = path
        bone["eiem_skeleton_source"] = bool(payload.get("source_nodes", [True] * len(payload["nodes"]))[index])
        if payload.get("version") == 2 and not bone["eiem_skeleton_source"] and payload.get("preserve_author_rest"):
            bone["eiem_preserve_author_rest"] = True
        bone["eiem_source_parent"] = payload["nodes"][parent][0] if parent >= 0 else ""
        # Edit bones expose head/tail/roll, which cannot reconstruct the
        # serialized local quaternion and scale. Preserve source TRS so an
        # unchanged round trip does not turn the armature into a T-pose.
        bone["eiem_local_position"] = list(position)
        bone["eiem_local_rotation"] = list(rotation)
        bone["eiem_local_scale"] = list(scale)
        bones.append(bone)
    for index, node in enumerate(payload["nodes"]):
        parent = node[1]
        if 0 <= parent < len(bones):
            bones[index].parent = bones[parent]
    # Apply the composed source rest matrices after parenting so the viewport
    # shows the same bone orientation as the game. The serialized local TRS
    # remains in custom properties for lossless export, including scale that
    # Blender's EditBone display cannot represent directly.
    for index, bone in enumerate(bones):
        bone.matrix = Matrix(edit_world_matrices[index])
    bpy.ops.object.mode_set(mode="OBJECT")
    for bone in armature.bones:
        bone["eiem_rest_display"] = [bone.matrix_local[r][c] for r in range(4) for c in range(4)]
    obj.select_set(False)
    return obj


def clear_collection_objects(collection):
    for obj in list(collection.all_objects):
        bpy.data.objects.remove(obj, do_unlink=True)


def remove_collection_tree(collection):
    """Remove an import subtree after its objects have been unlinked."""
    for child in list(collection.children):
        remove_collection_tree(child)
    bpy.data.collections.remove(collection)


def clear_eiem_imports(collection):
    """Clear imported package trees while retaining the stable EFF root."""
    import_ids = {child.get('eiem_import_id') for child in collection.children
                  if child.get('eiem_collection_role') == 'PACKAGE'}
    for group in controls.switch_groups(bpy.context.scene):
        if group.get('eiem_import_id') in import_ids:
            controls.delete_switch_group(group)
    commands = bpy.context.scene.eiem_shortcut_commands
    for index in reversed(range(len(commands))):
        if commands[index].scope in import_ids:
            commands.remove(index)
    clear_collection_objects(collection)
    for child in list(collection.children):
        remove_collection_tree(child)


def import_child_collection(parent, label, role, import_id):
    child = bpy.data.collections.new(parent.name + " " + label)
    child["eiem_collection_role"] = role
    child["eiem_import_id"] = import_id
    parent.children.link(child)
    return child


def package_import_collection(root_collection, root):
    source = str(Path(root).resolve())
    label = Path(root).name
    if label.lower().endswith(".eff"):
        label = label[:-5]
    import_id = uuid.uuid4().hex
    package = bpy.data.collections.new("EFF " + (label or "Package"))
    package.color_tag = "COLOR_04"
    package["eiem_collection_role"] = "PACKAGE"
    package["eiem_author_package"] = source
    package["eiem_import_id"] = import_id
    root_collection.children.link(package)
    return package, import_id


def mesh_resource_collection(root_collection, section, payload):
    identity = "%s %s %s" % (section, payload.get("name", ""), payload.get("source", ""))
    match = re.search(r"(?:^|[^a-z0-9])lod([0-9]+)(?:$|[^a-z0-9])", identity, re.IGNORECASE)
    name = "LOD%d" % int(match.group(1)) if match else "Other"
    collection = bpy.data.collections.get("%s %s" % (root_collection.name, name))
    if collection is None:
        collection = bpy.data.collections.new("%s %s" % (root_collection.name, name))
    if collection.name not in root_collection.children:
        root_collection.children.link(collection)
    return collection


def import_package(root, clean=False, include_physics=False, physics_file="",
                   include_face=True, face_avatar_file=""):
    root = Path(root).resolve()
    parser = parse_ini(root)
    kind = format_io.package_kind(root, parser)
    if kind == "format2":
        raise ValueError("这是旧 Format 2 运行时 Mod；请在 Mod Manager 的修复页迁移后再导入。")
    if kind == "unknown":
        raise ValueError("目录既不是 AnimeStudio EFFSOURCE 解包包，也不是 Format 3 运行时 Mod。")
    is_source_package = kind == "source"
    if not is_source_package:
        modules, _ = native_export.pack_modules()
        from importlib import import_module
        parser = import_module(modules['author_format3'].__package__ + '.effect_assembly').expand(root, parser)
    resources = {section: dict(parser.items(section)) for section in parser.sections()}
    physics_resources = []
    has_author_physics = any(values.get("type") == "physics" for values in resources.values())
    if include_physics or has_author_physics:
        if physics_file and not has_author_physics:
            physics_resources.append(("", Path(bpy.path.abspath(physics_file))))
        else:
            for section, values in resources.items():
                relative = values.get("path")
                if values.get("type") == "physics":
                    if not relative:
                        raise ValueError(f"物理资源 {section} 缺少 path")
                elif not relative or not section.lower().startswith(("physics", "resourcephysics")):
                    continue
                physics_resources.append((section, safe_path(root, relative)))
            if not physics_resources:
                candidate = root / "physics" / "components.json"
                if candidate.is_file():
                    physics_resources.append(("", candidate))
        for _, file in physics_resources:
            if not file.is_file():
                raise ValueError(f"找不到物理文件：{file}")
    control_state = None
    controls_mode = parser.get("Mod", "controls", fallback="resource" if "ResourceControls" in parser else "ini")
    if not is_source_package and controls_mode == "ini":
        modules, _ = native_export.pack_modules()
        library = shared_resources.native_tool_file('eff_author_assets.dll')
        control_state = modules["author_format3"].read_controls_ini(root, parser, library)
        control_state["key_switch_enabled"] = parser.getboolean(
            "Mod", "key_switch_enabled", fallback=True)
    effect_attachments = []
    for section, values in resources.items():
        if not section.startswith("EffectAttachment"):
            continue
        author_id = values.get("author", "")
        if not author_id or author_id not in resources or resources[author_id].get("type") != "effect-author":
            raise ValueError("Effect %s has no editable author resource; re-export it with the current Blender add-on" % section)
        effect_attachments.append((section, values, author_id))
    collection = bpy.data.collections.get("EFF") or bpy.data.collections.new("EFF")
    if collection.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(collection)
    if clean:
        clear_eiem_imports(collection)
        for material in [item for item in bpy.data.materials if item.get("eiem_section")]:
            bpy.data.materials.remove(material, do_unlink=True)
        for image in [item for item in bpy.data.images if item.get("eiem_section")]:
            bpy.data.images.remove(image, do_unlink=True)
    package_collection, import_id = package_import_collection(collection, root)
    mesh_collection = import_child_collection(package_collection, "Meshes", "MESHES", import_id)
    skeleton_collection = import_child_collection(package_collection, "Skeletons", "SKELETONS", import_id)
    targets_by_part = {}
    if is_source_package:
        from .nativepack.author_format3 import mesh_lod_targets
    else:
        mesh_lod_targets = modules['author_format3'].mesh_lod_targets
    for section, values in resources.items():
        if not section.lower().startswith("replace") or values.get("handling") == "skip" or not values.get('parts'):
            continue
        lods = mesh_lod_targets(values, section)
        targets = [(path, asset, level) for level, (path, asset) in sorted(lods.items())]
        for part in values.get("parts", "").split(","):
            part = part.strip()
            if part:
                targets_by_part.setdefault(part, []).extend(targets)
    render_owners = {}
    for section, values in resources.items():
        if not section.lower().startswith("prefab"):
            continue
        prefab_path = values.get("path", "").strip()
        if not prefab_path:
            raise ValueError("%s has no game Prefab path" % section)
        for key, render_section in values.items():
            if not key.lower().startswith("render."):
                continue
            if render_section not in resources or not render_section.lower().startswith("render"):
                raise ValueError("%s references missing Render section %s" %
                                 (section, render_section))
            if render_section in render_owners:
                raise ValueError("Render section %s belongs to more than one Prefab" %
                                 render_section)
            render_owners[render_section] = (section, prefab_path)
    textures = {}
    for section, values in resources.items():
        if not section.lower().startswith("texture") or not values.get("path" if is_source_package else "dds"):
            continue
        # Do not let Blender's global filepath cache alias two imported
        # Mod packages. Their section/source metadata is package-local,
        # even when both happen to point at the same DDS.
        image_path = values.get("path" if is_source_package else "dds", "")
        image_file = format_io.package_texture_path(root, section, values, kind)
        image = bpy.data.images.load(str(image_file), check_existing=False)
        if image.size[0] <= 0 or image.size[1] <= 0:
            bpy.data.images.remove(image)
            raise ValueError("无法解码贴图：" + str(image_file))
        used = {str(item.get("eiem_section")): item for item in bpy.data.images
                if item.get("eiem_section") and item is not image}
        image_section = section
        if section in used:
            image_section = unique_texture_section(image_file, used)
        image["eiem_section"] = image_section
        image["eiem_source_section"] = section
        image["eiem_author_package"] = str(Path(root).resolve())
        image["eiem_relative_path"] = image_path
        image["eiem_native_resource_path"] = values.get("path", "")
        image["eiem_source"] = values.get("source", "")
        image["eiem_name"] = values.get("name", image.name)
        image["eiem_target_path"] = values.get("source.path") or values.get("target.path", "")
        image["eiem_target_asset"] = values.get("source.asset") or values.get("target.asset", "")
        if is_source_package or "linear" in values:
            image["eiem_linear"] = values.get("linear", "false")
        image["eiem_mipmaps"] = values.get("mipmaps", "true")
        image["eiem_filter"] = values.get("filter", "1")
        image["eiem_wrap"] = values.get("wrap", "0")
        image["eiem_aniso"] = values.get("aniso", "1")
        image["eiem_mip_bias"] = values.get("mip_bias", "0")
        image.colorspace_settings.name = "Non-Color" if image.get("eiem_linear", "false").lower() in ("true", "1") else "sRGB"
        textures[section] = image
    materials = {}
    from .eiem_effect_scene_material import Import
    material_import = Import()
    for section, values in resources.items():
        if section.lower().startswith("material") and values.get("path"):
            material_values = format_io.read_package_material(root, section, values, kind)
            for key, texture_id in list(material_values.items()):
                if key.startswith("texture.") and texture_id not in textures:
                    declaration = resources.get(texture_id, {})
                    if declaration.get('source.path') and not declaration.get('dds'):
                        material_values[key] = declaration['source.path']
                        continue
                    raise ValueError("Material references a missing Texture: " + texture_id)
            material = load_material(root, section, material_values, textures, material_import)
            material["eiem_material_file"] = values["path"]
            materials[section] = material
    # A Format 3 Mod stores Mesh bindings independently from the shared
    # skeleton hierarchy. Create one Armature per unique hierarchy.
    skeletons = {}
    skeleton_payloads = {}
    armatures_by_hierarchy = {}
    for section, values in resources.items():
        if section.lower().startswith("skeleton") and values.get("path"):
            if is_source_package:
                payload = read_skeleton(safe_path(root, values["path"]))
            else:
                safe_path(root, values["path"])
                payload = bone_animation.decode_skeleton(modules["author_format3"].read_skeleton_resource(
                    root, values["path"], section))
                if not payload["source_nodes"]:
                    payload["source_nodes"] = [True] * len(payload["nodes"])
                payload["preserve_author_rest"] = True
            retargets = ({} if is_source_package else
                modules["author_format3"].read_skeleton_retargets(
                    values, {node[0]: source for node, source in
                             zip(payload["nodes"], payload["source_nodes"])}))
            hierarchy = skeleton_hierarchy_key(payload, retargets)
            armature = armatures_by_hierarchy.get(hierarchy)
            if armature is None:
                armature = make_armature(section, payload, skeleton_collection)
                if not is_source_package:
                    armature["eiem_skeleton_section"] = section
                restore_skeleton_retargets(armature, retargets)
                armature["eiem_source"] = values.get("source", "")
                armature["eiem_target_path"] = values.get("target.path", "")
                armature["eiem_target_asset"] = values.get("target.asset", "")
                armature["eiem_author_package"] = str(Path(root).resolve())
                armature["eiem_import_id"] = import_id
                armatures_by_hierarchy[hierarchy] = armature
            skeletons[section] = armature
            skeleton_payloads[section] = payload
    meshes = {}
    mesh_payloads = {}
    if not is_source_package:
        # A shared runtime Mesh still needs an independently editable object
        # per Part. Give extra consumers local import keys for the same file.
        by_mesh = {}
        for section, values in resources.items():
            if section.startswith('Part') and (mesh_id := values.get('mesh')):
                by_mesh.setdefault(mesh_id, []).append(section)
        mesh_owner = {}
        for mesh_id, sections in by_mesh.items():
            if mesh_id not in resources:
                raise ValueError("Format 3 Part references a missing Mesh: " + mesh_id)
            mesh_owner[mesh_id] = sections[0]
            for part in sections[1:]:
                key = 'Mesh_' + part
                while key in resources:
                    key += '_part'
                resources[key] = resources[mesh_id]
                resources[part]['mesh'] = key
                mesh_owner[key] = part
                if control_state is not None:
                    control_state['parts'][part]['mesh'] = key
    else:
        mesh_owner = {}
    payloads_by_path = {}
    rendered_meshes = {v.get('mesh') for s, v in resources.items()
                       if s.lower().startswith(('render', 'part')) and v.get('mesh')}
    for section, values in resources.items():
        if not section.lower().startswith("mesh") or not values.get("path"):
            continue
        mesh_path = safe_path(root, values["path"])
        if mesh_path not in payloads_by_path:
            payloads_by_path[mesh_path] = (format_io.read_mesh(mesh_path) if is_source_package else
                                          format_io.read_format3_mesh_resource(mesh_path))
        payload = payloads_by_path[mesh_path]
        mesh = make_mesh(section, payload)
        # Preserve offline identity for authoring and for the generated Render
        # selector. Resource declarations do not apply replacements themselves.
        part_targets = targets_by_part.get(mesh_owner.get(section, payload.get("part", "")), [])
        mesh["eiem_target_path"] = values.get(
            "target.path", part_targets[0][0] if part_targets else payload.get("source", ""))
        mesh["eiem_target_asset"] = values.get(
            "target.asset", part_targets[0][1] if part_targets else payload.get("name", ""))
        if part_targets:
            mesh["eiem_target_lods_json"] = json.dumps(
                [{"path": path, "asset": asset, "level": level}
                 for path, asset, level in part_targets], separators=(",", ":"))
        obj = bpy.data.objects.new(section, mesh)
        obj["eiem_author_package"] = str(Path(root).resolve())
        obj["eiem_import_id"] = import_id
        mesh_resource_collection(mesh_collection, section, payload).objects.link(obj)
        if effect_attachments and section not in rendered_meshes:
            # An effect's reusable Mesh is an asset, not an extra scene model.
            # The effect author restores its editable particle template below.
            obj.hide_render = True
            obj.hide_set(True)
        meshes[section] = obj
        mesh_payloads[section] = payload
        # Keep the source palette available for a lossless round trip. Vertex
        # groups remain the editable source of truth after the user changes a
        # mesh; these values preserve bindposes and hashes that Blender does
        # not derive from topology.
        obj["eiem_bindposes_json"] = json.dumps(payload["bindposes"], separators=(",", ":"))
        obj["eiem_bone_hashes_json"] = json.dumps(payload["bone_hashes"], separators=(",", ":"))
        obj["eiem_bone_paths_json"] = json.dumps(
            payload.get("bone_paths", []), separators=(",", ":"))
        obj["eiem_bone_index_paths_json"] = json.dumps(
            payload.get("bone_index_paths", []), separators=(",", ":"))
        obj["eiem_bone_sources_json"] = json.dumps(
            payload.get("bone_sources", []), separators=(",", ":"))
        obj["eiem_bone_source_candidates_json"] = json.dumps(
            payload.get("bone_source_candidates", []), separators=(",", ":"))
        obj.data["eiem_original_vertex_count"] = int(payload["vertex_count"])
        import_blend_shapes(obj, payload)
    meshes_with_armature_binding = set()
    for section, values in resources.items():
        if not section.lower().startswith("render") or not values.get("mesh"):
            continue
        obj = meshes.get(values["mesh"])
        if not obj:
            continue
        if section in render_owners:
            prefab_section, prefab_path = render_owners[section]
            obj["eiem_prefab_section"] = prefab_section
            obj["eiem_prefab_path"] = prefab_path
        obj["eiem_render_section"] = section
        obj["eiem_render_path"] = values.get("path", "")
        obj["eiem_render_asset"] = values.get("asset", "")
        original_materials = {}
        if values.get("skeleton") in skeletons:
            skeleton = skeletons[values["skeleton"]]
            obj["eiem_skeleton"] = skeleton["eiem_section"]
            skeleton_payload = skeleton_payloads[values["skeleton"]]
            palette = resolve_mesh_bone_palette(
                mesh_payloads.get(values["mesh"], {}), skeleton,
                skeleton_payload.get("bones") or None)
            obj["eiem_bone_palette_json"] = json.dumps(palette, separators=(",", ":"))
            paths = [str(skeleton.data.bones[index].get("eiem_path", skeleton.data.bones[index].name))
                     for index in palette]
            obj["eiem_bone_paths_json"] = json.dumps(paths, separators=(",", ":"))
            modifier = obj.modifiers.get("EFF Armature") or obj.modifiers.new("EFF Armature", "ARMATURE")
            modifier.object = skeleton
            bind_mesh_weights(obj, mesh_payloads.get(values["mesh"], {}), skeleton, palette)
            if mesh_payloads.get(values["mesh"], {}).get("skin"):
                meshes_with_armature_binding.add(values["mesh"])
        for key, material_section in values.items():
            if key.startswith("material.") and material_section in materials:
                try:
                    slot = int(key.split(".", 1)[1])
                    while len(obj.data.materials) <= slot:
                        obj.data.materials.append(None)
                    obj.data.materials[slot] = materials[material_section]
                    original_materials[str(slot)] = material_section
                except ValueError:
                    pass
        obj["eiem_original_material_sections_json"] = json.dumps(
            original_materials, sort_keys=True, separators=(",", ":"))
    for section, obj in meshes.items():
        skeleton_id = resources[section].get("skeleton", "") if not is_source_package else ""
        if skeleton_id:
            skeleton = skeletons["Skeleton" + skeleton_id]
            payload = mesh_payloads[section]
            palette = resolve_mesh_bone_palette(payload, skeleton)
            obj["eiem_skeleton"] = skeleton["eiem_section"]
            obj["eiem_bone_palette_json"] = json.dumps(palette, separators=(",", ":"))
            modifier = obj.modifiers.new("EFF Armature", "ARMATURE")
            modifier.object = skeleton
            bind_mesh_weights(obj, payload, skeleton, palette)
        elif section not in meshes_with_armature_binding:
            bind_mesh_weights_from_paths(obj, mesh_payloads.get(section, {}))
    source_slots = modules["author_format3"]._source_slots(parser) if not is_source_package else {}
    for section, values in resources.items():
        if not section.lower().startswith("part") or not values.get("mesh"):
            continue
        obj = meshes.get(values["mesh"])
        material_section = values.get("material", "")
        material = materials.get(material_section)
        if obj is None or (material_section and material is None):
            raise ValueError("Format 3 Part references a missing Mesh or Material: " + section)
        if material is not None:
            if len(obj.data.materials) == 0:
                obj.data.materials.append(material)
            else:
                obj.data.materials[0] = material
        obj["eiem_part_section"] = section
        obj["eiem_render_section"] = section
        obj["eiem_original_material_sections_json"] = json.dumps({"0": material_section})
        obj["eiem_format3_import"] = True
        obj.eiem_afterimage = parser.getboolean(section, "afterimage", fallback=True)
        scope, material_bindings = modules["author_format3"]._part_material_scope(
            values, section, source_slots, False)
        obj.eiem_material_scope = "legacy" if scope in (None, "legacy") else scope
        obj["eiem_material_slot"] = int(values.get("material_slot", "0"))
        if scope in (None, "legacy") and material_section:
            obj["eiem_legacy_material_scope"] = True
        if material_bindings:
            obj["eiem_material_bindings_scope"] = scope
            obj["eiem_material_bindings_json"] = json.dumps(material_bindings, separators=(",", ":"))
    if control_state is not None:
        controls_import.restore_format3_controls(
            control_state, meshes, skeletons, skeleton_payloads, materials,
            package_collection, bpy.context.scene,
            unity_transform_matrix_to_blender_basis(), modules["state_rules"].Condition)
    for armature in armatures_by_hierarchy.values():
        armature.data["eiem_source_bindings_json"] = json.dumps(shared_skin_bindings(armature), separators=(",", ":"))
    if physics_resources:
        physics_rigs = {}
        for section, values in resources.items():
            if not section.lower().startswith("render"):
                continue
            physics_section = values.get("physics", "")
            skeleton = skeletons.get(values.get("skeleton", ""))
            if not physics_section or skeleton is None:
                continue
            previous = physics_rigs.get(physics_section)
            if previous is not None and previous is not skeleton:
                raise ValueError("Physics %s 被多个不同 Skeleton 引用" % physics_section)
            physics_rigs[physics_section] = skeleton
        rigs = list(armatures_by_hierarchy.values())
        for section, file in physics_resources:
            has_author_resource = bool(section and resources.get(section, {}).get("type") == "physics")
            snapshot = (format_io.read_format3_physics_resource(
                file, section, resources[section]["path"]) if has_author_resource else None)
            if has_author_resource:
                rule_ids, _ = modules["author_format3"].physics_target_bindings(
                    resources, section, set(snapshot["targets"]))
                physics_document = physics_authoring.document.decode(snapshot["document"])
                with tempfile.TemporaryDirectory(prefix="eiem-format3-physics-skeleton-") as temporary:
                    skeleton_file = Path(temporary) / "physics.skeleton"
                    skeleton_file.write_bytes(snapshot["skeleton"])
                    skeleton_payload = read_skeleton(skeleton_file)
                hierarchy = skeleton_hierarchy_key(skeleton_payload)
                animation_skeleton = resources[section].get("skeleton", "")
                if animation_skeleton:
                    skeleton_id = "Skeleton" + animation_skeleton
                    rig = skeletons.get(skeleton_id)
                    if rig is None or skeleton_hierarchy_key(skeleton_payloads[skeleton_id]) != hierarchy:
                        raise ValueError("Physics %s 的追加动画骨架与资源不一致" % section)
                else:
                    target_rigs = set()
                    for rule_id in rule_ids:
                        for part in resources[rule_id].get("parts", "").split(","):
                            mesh_id = resources.get(part.strip(), {}).get("mesh", "")
                            skeleton_id = "Skeleton" + resources.get(mesh_id, {}).get("skeleton", "")
                            if (skeleton_id in skeleton_payloads and
                                    skeleton_hierarchy_key(skeleton_payloads[skeleton_id]) == hierarchy):
                                target_rigs.add(skeletons[skeleton_id])
                    if len(target_rigs) > 1:
                        raise ValueError("Physics %s 引用了多个骨架，无法确定绑定目标" % section)
                    rig = next(iter(target_rigs), None) or armatures_by_hierarchy.get(hierarchy)
                if rig is None:
                    rig = make_armature("Skeleton_" + section, skeleton_payload, skeleton_collection)
                    rig["eiem_author_package"] = str(Path(root).resolve())
                    rig["eiem_import_id"] = import_id
                    armatures_by_hierarchy[hierarchy] = rig
                    skeletons[section] = rig
                    skeleton_payloads[section] = skeleton_payload
                    rigs.append(rig)
            else:
                rig = physics_rigs.get(section)
            if rig is None:
                if len(rigs) != 1:
                    raise ValueError(
                        "无法从 Render.physics 确定 %s 使用的 Skeleton" %
                        (section or Path(file).name))
                rig = rigs[0]
            if has_author_resource:
                with tempfile.TemporaryDirectory(prefix="eiem-format3-physics-") as temporary:
                    package_root = Path(temporary)
                    skeleton_path = safe_path(package_root, physics_document["skeleton"])
                    skeleton_path.parent.mkdir(parents=True, exist_ok=True)
                    skeleton_path.write_bytes(snapshot["skeleton"])
                    physics_path = package_root / "author.physics"
                    physics_path.write_bytes(snapshot["document"])
                    before = set(bpy.data.objects)
                    physics_authoring.import_physics(physics_path, rig, {
                        part: meshes[values["mesh"]]
                        for part, values in resources.items()
                        if part.lower().startswith("part") and values.get("mesh") in meshes
                    })
                    for obj in set(bpy.data.objects) - before:
                        if getattr(obj, "eiem_physics", None) and obj.eiem_physics.rig == rig:
                            obj["eiem_physics_source_file"] = str(file)
            elif file.suffix.lower() == ".physics":
                physics_authoring.import_physics(file, rig)
            else:
                physics_authoring.native.import_source(file, rig)
    effect_variables = {}
    if effect_attachments or armatures_by_hierarchy:
        effect_editor = sys.modules[__package__ + ".eiem_effect_editor"] if __package__ else sys.modules["eiem_effect_editor"]
        existing_effect_ids = {
            str(obj.get("eff_effect_id")) for obj in bpy.data.objects
            if obj.get("eff_effect_document") and obj.get("eff_effect_id")
        }
        part_meshes = {section: meshes.get(values.get("mesh", ""))
                       for section, values in resources.items() if section.startswith("Part")}
        mount_cache={}
        grouped_attachments = {}
        author_snapshots, saved_attachments = {}, {}
        for section, values, author_id in effect_attachments:
            if author_id not in author_snapshots:
                relative = resources[author_id]['path']
                author_snapshots[author_id] = format_io.read_format3_effect_author_resource(
                    safe_path(root, relative), author_id, relative)
            saved_attachment = saved_attachments[section] = format_io.effect_snapshot_attachment(
                author_snapshots[author_id], values)
            mounts = saved_attachment.get('authorMounts')
            if mounts:
                group = grouped_attachments.setdefault(mounts['root'], {})
                group[saved_attachment['id']] = (section, values, saved_attachment)
        for identity, group in grouped_attachments.items():
            if identity not in group or any(set(row['authorMounts']['attachments']) != set(group)
                                            for _, _, row in group.values()):
                raise ValueError('特效的多骨骼挂载组不完整：' + identity)
            if len({values.get('variable') for _, values, _ in group.values()}) != 1:
                raise ValueError('同一特效的多骨骼挂载必须共用开关：' + identity)
        secondary_mounts = {section for identity, group in grouped_attachments.items()
                            for member, (section, _, _) in group.items() if member != identity}
        for section, values, author_id in effect_attachments:
            if section in secondary_mounts:
                continue
            workspace, _, _source = format_io.materialize_effect_author_snapshot(
                author_snapshots[author_id], effect_editor.project_source.cache_root())
            attachment = saved_attachments[section]
            from . import eiem_effect_author_resources
            from .eiem_effect_scene_material import migrate_origins
            migrate_origins(effect_editor.document.Editor(workspace))
            eiem_effect_author_resources.overlay_resources(workspace, root, parser)
            author_mounts = attachment.get('authorMounts')
            attachment = format_io.format3_effect_attachment(section, values, attachment)
            if author_mounts:
                attachment['boneMounts'] = {
                    member['authorMounts']['bone']: format_io.format3_effect_attachment(name, live, member)
                    for name, live, member in grouped_attachments[author_mounts['root']].values()}
            if control_state and values.get('hierarchy'):
                hierarchy=values['hierarchy']
                graph=dict(control_state['hierarchies'][hierarchy])
                authored=(attachment.get('authorHierarchy') or {}).get('animations',[])
                graph['animations']=[]
                for clip_id,live in control_state['animations'].items():
                    transforms=[dict(path=track['path'],samples=track['samples'])
                                for track in live.get('transformTracks',())
                                if track['hierarchy']==hierarchy]
                    if transforms:
                        graph['animations'].append(dict(id=clip_id,label=live['label'],
                            key=live.get('key',''),duration=live['duration'],
                            speed=live['speed'],speedVariable=live['speedVariable'],
                            loop=live['loop'],autoplay=live['autoplay'],
                            sample_rate=live['sampleRate'],transforms=transforms))
                restored_ids={clip['id'] for clip in graph['animations']}
                for clip in authored:
                    if clip['id'] in restored_ids:
                        continue
                    live=control_state['animations'].get(clip['id'])
                    if live and any(output['hierarchy'] == hierarchy
                                    for output in live.get('nativeOutputs', ())):
                        for field in ('label','duration','speed','speedVariable','loop','autoplay','key'):
                            clip[field]=live[field]
                        clip['sample_rate']=live['sampleRate']
                        graph['animations'].append(clip)
                attachment['authorHierarchy']=graph;attachment['mountNode']=values['node']
            # Keep the source attachment identity when it is not already in
            # this Blender scene. It makes an export/import cycle content
            # stable while still avoiding collisions when importing a copy.
            requested_id = str(author_mounts['root'] if author_mounts else attachment.get('id', ''))
            effect_id = requested_id if requested_id and requested_id not in existing_effect_ids else None
            effect_root = effect_editor.import_workspace(
                bpy.context, workspace, preserve_source=True, effect_id=effect_id)
            scene_id = str(effect_root.get("eff_effect_id"))
            existing_effect_ids.add(scene_id)
            effect_root['eiem_import_id'] = import_id
            if control_state and values.get('mode') == 'attach_mesh' and values.get('variable'):
                effect_variables[values['variable']] = scene_id
            effect_root["eff_effect_attachment"] = json.dumps(
                attachment, ensure_ascii=False, separators=(",", ":"))
            effect_root.name = attachment.get("label") or section
            effect_root.eff_effect.enabled = True
            effect_root.eff_effect.start_visible = bool(attachment.get('autoplay', True))
            effect_root.eff_effect.all_lods = attachment.get('lodCoverage', 'all') == 'all'
            effect_root.eff_effect.build_path = ""
            effect_root.eff_effect.usage = (
                effect_editor.REPLACE_GAME_PREFAB
                if attachment.get("mode") == "replace_game_prefab"
                else effect_editor.MESH_ATTACHMENT)
            effect_root.eff_effect.replacement_prefab = attachment.get(
                "replacementPrefab", "")
            owner = part_meshes.get(attachment.get("part", ""))
            if owner is None:
                owner = next((obj for obj in meshes.values()
                              if obj.get("eiem_target_path") == attachment.get("targetPath") and
                              obj.get("eiem_target_asset") == attachment.get("targetAsset")), None)
            if owner is not None and effect_root.eff_effect.usage == effect_editor.MESH_ATTACHMENT:
                effect_root.eff_effect.owner = owner
                owner["eiem_source_owner_path"] = attachment.get("rendererPath", "")
                rig = effect_editor.preview.mount_rig(owner)
                skeleton_payload = None
                if attachment.get("mountSkeleton"):
                    skeleton_bytes = base64.b64decode(attachment["mountSkeleton"], validate=True)
                    with tempfile.TemporaryDirectory(prefix="eiem-format3-effect-skeleton-") as temporary:
                        skeleton_path = Path(temporary) / "mount.skeleton"
                        skeleton_path.write_bytes(skeleton_bytes)
                        skeleton_payload = read_skeleton(skeleton_path)
                    hierarchy = skeleton_hierarchy_key(skeleton_payload)
                    current_hierarchy = next(
                        (key for key, candidate in armatures_by_hierarchy.items() if candidate is rig), None)
                    if current_hierarchy is None or current_hierarchy[0] != hierarchy[0]:
                        rig = armatures_by_hierarchy.get(hierarchy)
                        if rig is None:
                            rig = make_armature("Skeleton_Effect_" + section, skeleton_payload, skeleton_collection)
                            rig["eiem_author_package"] = str(Path(root).resolve())
                            rig["eiem_import_id"] = import_id
                            armatures_by_hierarchy[hierarchy] = rig
                    mesh_section = next((name for name, obj in meshes.items() if obj is owner), None)
                    mesh_payload = mesh_payloads.get(mesh_section, {})
                    palette = resolve_mesh_bone_palette(
                        mesh_payload, rig, skeleton_payload.get("bones") or None)
                    owner["eiem_skeleton"] = rig["eiem_section"]
                    owner["eiem_bone_palette_json"] = json.dumps(palette, separators=(",", ":"))
                    owner["eiem_bone_paths_json"] = json.dumps([
                        str(rig.data.bones[index].get("eiem_path", rig.data.bones[index].name))
                        for index in palette], separators=(",", ":"))
                    modifier = owner.modifiers.get("EFF Armature") or owner.modifiers.new("EFF Armature", "ARMATURE")
                    modifier.object = rig
                    if mesh_payload:
                        bind_mesh_weights(owner, mesh_payload, rig, palette)
                bone_path = attachment.get("bone", "")
                if rig and bone_path:
                    bone = next((item for item in rig.data.bones
                                 if item.get("eiem_path", item.name) == bone_path), None)
                    if bone:
                        effect_root.eff_effect.bone = bone.name
            if author_mounts:
                effect_root.eff_effect.bone = author_mounts['defaultBone']
                overrides = author_mounts['overrides']
                for node in effect_root.children_recursive:
                    if node.get('eff_effect_node') in overrides:
                        node.eff_effect.emitter_bone = overrides[node['eff_effect_node']]
            from . import eiem_effect_mounts
            group_ids=shape_animation.import_group_ids(package_collection,
                [clip['id'] for clip in attachment.get('authorHierarchy',{}).get('animations',())])
            eiem_effect_mounts.restore(effect_root,attachment,mount_cache,skeleton_collection,effect_editor.BASIS,group_ids)
            effect_root.eff_effect.toggle_keys.clear()
            keys = attachment.get('keys', [])
            if control_state and values.get('variable'):
                keys = [key for binding in control_state['bindings']
                        if (key := controls_import.effect_toggle_key(binding, values['variable']))]
            for key in dict.fromkeys(keys):
                effect_root.eff_effect.toggle_keys.add().key = str(key)
            position = Vector(attachment.get("position", (0, 0, 0)))
            rotation_values = attachment.get("rotation", (0, 0, 0, 1))
            rotation = Quaternion((rotation_values[3], rotation_values[0], rotation_values[1], rotation_values[2]))
            scale = Vector(attachment.get("scale", (1, 1, 1)))
            effect_root.matrix_basis = (effect_editor.BASIS @ Matrix.LocRotScale(position, rotation, scale) @
                                        effect_editor.BASIS.inverted())
            effect_collection = bpy.data.collections.get(effect_root.get("eff_effect_collection", ""))
            if effect_collection is not None:
                if effect_collection.name in bpy.context.scene.collection.children:
                    bpy.context.scene.collection.children.unlink(effect_collection)
                if effect_collection.name not in package_collection.children:
                    package_collection.children.link(effect_collection)
                effect_collection["eiem_collection_role"] = "EFFECTS"
                effect_collection["eiem_import_id"] = import_id
        for armature in armatures_by_hierarchy.values():
            armature.data["eiem_source_bindings_json"] = json.dumps(
                shared_skin_bindings(armature), separators=(",", ":"))
    if control_state:
        saved = json.loads(package_collection['eiem_controls_ini_json'])
        identities = json.loads(package_collection.get('eiem_animation_groups_json', '{}'))
        material_ids = controls_import.material_switch_candidates(
            resources, targets_by_part, meshes, mesh_payloads, saved)
        saved['program_source'] = shortcut_ui.restore_actions(
            bpy.context.scene, saved['program_source'], identities, effect_variables,
            import_id, saved, meshes, material_ids)
        controls_import.restore_material_switches(material_ids, meshes, saved)
        package_collection['eiem_controls_ini_json'] = json.dumps(saved, separators=(',', ':'))
    part_owners = [{'part': obj['eiem_part_section'], 'object': obj}
                   for obj in meshes.values() if obj.get('eiem_part_section')]
    if part_owners:
        package_collection['eiem_part_owners'] = part_owners
    if include_face and armatures_by_hierarchy:
        explicit_face = bpy.path.abspath(face_avatar_file) if face_avatar_file else ""
        if explicit_face:
            if not Path(explicit_face).is_file():
                raise ValueError(f"找不到表情 Avatar 文件：{explicit_face}")
            # Parse once upfront so malformed explicit files always raise loudly.
            face_rig.load_avatar_file(explicit_face)
            bound_any = False
            last_err = None
            for rig in armatures_by_hierarchy.values():
                try:
                    face_rig.import_avatar_file(rig, explicit_face, enable_live=True, require_match=True)
                    bound_any = True
                except ValueError as err:
                    last_err = err
            if not bound_any:
                raise ValueError(f"指定的表情 Avatar 未匹配到当前模型骨架：{explicit_face}" + (f" ({last_err})" if last_err else ""))
        elif (root / "face" / "avatar.json").is_file() or (root / "face" / "presets.json").is_file():
            for rig in armatures_by_hierarchy.values():
                try:
                    face_rig.auto_import_package_face(rig, root)
                except ValueError:
                    pass
    return len(meshes)


def mesh_loop_vertex_indices(mesh):
    values = [0] * len(mesh.loops)
    mesh.loops.foreach_get("vertex_index", values)
    return values


def mesh_vertex_coordinates(mesh):
    values = [0.0] * (len(mesh.vertices) * 3)
    mesh.vertices.foreach_get("co", values)
    return [tuple(values[index:index + 3]) for index in range(0, len(values), 3)]


def export_corner_map(mesh, channels, include_loose=True):
    """Split only serialized vertices, using all CORNER streams together.

    Original vertex IDs (including loose vertices) remain in place. Additional
    corner variants are appended; every point stream uses source_vertices,
    while triangle indices and corner streams use the corresponding loop map.
    Native snapshots omit loose vertices after corner splitting, before any
    point, skin or shape stream is mapped. The editable writer keeps them.
    No Blender data is changed. Float32 keys avoid merging distinct authored
    values or inventing a tolerance-dependent UV/normal average.
    """
    source_vertices = list(range(len(mesh.vertices)))
    source_loops = [None] * len(mesh.vertices)
    loop_vertices = [0] * len(mesh.loops)
    seen = {}
    width = sum(len(values[0]) for values in channels
                if values is not None and len(values))
    # Pack all corner streams in one contiguous float32 buffer. The old path
    # called struct.pack once per loop and unpacked every channel through a
    # Python generator; on a 220k-vertex clothing Mesh that dominated export.
    # Float32 little-endian bytes preserve the exact key semantics while
    # leaving only the unavoidable dictionary lookup loop in Python.
    packed_channels = np.empty((len(mesh.loops), width), dtype="<f4")
    offset = 0
    for values in channels:
        if values is None or not len(values):
            continue
        values_array = np.asarray(values, dtype="<f4")
        channel_width = len(values[0])
        values_array = values_array.reshape(len(mesh.loops), channel_width)
        packed_channels[:, offset:offset + channel_width] = values_array
        offset += channel_width
    packed = packed_channels.tobytes(order="C")
    record_size = width * 4
    for loop_index, vertex_index in enumerate(mesh_loop_vertex_indices(mesh)):
        start = loop_index * record_size
        signature = packed[start:start + record_size]
        key = (vertex_index, signature)
        target = seen.get(key)
        if target is None:
            target = vertex_index
            if source_loops[target] is not None:
                target = len(source_vertices)
                source_vertices.append(vertex_index)
                source_loops.append(loop_index)
            else:
                source_loops[target] = loop_index
            seen[key] = target
        loop_vertices[loop_index] = target
    if not include_loose and None in source_loops:
        kept = [i for i, loop in enumerate(source_loops) if loop is not None]
        remap = np.full(len(source_vertices), -1, dtype=np.int64)
        remap[kept] = np.arange(len(kept))
        source_vertices = [source_vertices[i] for i in kept]
        source_loops = [source_loops[i] for i in kept]
        loop_vertices = remap[loop_vertices].tolist()
    return source_vertices, source_loops, loop_vertices


def mapped_export_uv_layers(mesh):
    slots = {}
    for record in _uv_slot_records(mesh):
        try:
            slots[int(record["channel"])] = record
        except (KeyError, TypeError, ValueError):
            continue
    named_slots = any(
        re.fullmatch(r"UV\d+", str(layer.name), re.IGNORECASE)
        for layer in mesh.uv_layers
    )
    for channel in range(8):
        record = slots.get(channel, {})
        layer = mesh.uv_layers.get(str(record.get("layer", "")))
        if layer is None:
            # Legacy fallback: the old importer encoded sparse slots in the
            # layer name.  If that is absent, use the native layer order.
            layer = mesh.uv_layers.get("UV%d" % channel)
        if layer is None and not slots and not named_slots and channel < len(mesh.uv_layers):
            layer = mesh.uv_layers[channel]
        yield record, layer


def mesh_export_uv_channels(mesh):
    """Read mapped, possibly sparse UV channels without collapsing corners."""
    dimensions = parse_json_property(mesh, AUTHOR_UV_DIMENSIONS, [])
    if not dimensions:
        dimensions = parse_json_property(mesh, "eiem_uv_dimensions_json", [])
    output = []
    for channel, (record, layer) in enumerate(mapped_export_uv_layers(mesh)):
        if layer is None:
            output.append(None)
            continue
        dimension = int(record.get(
            "dimension",
            dimensions[channel] if channel < len(dimensions) and dimensions[channel] else 2,
        ))
        if dimension < 2 or dimension > 4:
            raise ValueError("UV%d uses unsupported dimension %d" % (channel, dimension))
        if hasattr(layer.data, "foreach_get"):
            flat_xy = [0.0] * (len(layer.data) * 2)
            layer.data.foreach_get("uv", flat_xy)
            xy = np.asarray(flat_xy, dtype="<f4").reshape(-1, 2)
        else:
            xy = [tuple(item.uv) for item in layer.data]
        zw = None
        if dimension > 2:
            attribute_name = str(record.get("zw", ""))
            if not attribute_name:
                attribute_name = resolve_author_attribute(
                    mesh, "uv_zw", channel, "FLOAT2")
            zw = get_point_attribute(mesh, attribute_name, "vector")
            if zw is None or not len(mesh.vertices) or len(zw) != len(mesh.vertices):
                # Blender's native UV layer is always a valid 2D source.  A
                # missing Z/W author attribute therefore exports the data we
                # actually have instead of failing because an old custom
                # attribute name disappeared during a .blend migration.  An
                # empty Mesh can still retain a stale 4D dimension record,
                # while Blender returns an empty point attribute; treat that
                # the same way so the zero-length export remains valid.
                dimension = 2
                zw = None
        output.append((dimension, xy, zw))
    return output


def mesh_export_colors(mesh):
    if not hasattr(mesh, "color_attributes"):
        return None, []
    attribute = mesh.color_attributes.get("Color")
    if attribute is None:
        return None, []
    if attribute.domain not in {"POINT", "CORNER"}:
        raise ValueError("Color must use the POINT or CORNER domain")
    if hasattr(attribute.data, "foreach_get"):
        flat_values = [0.0] * (len(attribute.data) * 4)
        attribute.data.foreach_get("color", flat_values)
        values = [tuple(flat_values[index:index + 4])
                  for index in range(0, len(flat_values), 4)]
    else:
        values = [tuple(item.color) for item in attribute.data]
    return attribute.domain, values


def _orthogonalize_missing_tangents(mesh_name, generated, normals):
    """Batch only generated frames; authored tangent bits never enter here."""
    frames = np.asarray(generated, dtype=np.float64).reshape(-1, 4).copy()
    normals = np.asarray(normals, dtype=np.float64).reshape(-1, 3)
    if len(frames) != len(normals):
        raise ValueError(mesh_name + ' tangent/normal corner count differs')
    if not len(frames):
        return []
    valid_frame = (np.isfinite(frames).all(axis=1) &
                   (frames[:, :3] != 0).any(axis=1) &
                   ((frames[:, 3] == -1) | (frames[:, 3] == 1)))
    nx, ny, nz = normals.T
    tx, ty, tz = frames[:, :3].T
    normal_length = nx*nx + ny*ny + nz*nz
    dot = np.zeros(len(frames), dtype=np.float64)
    np.divide(tx*nx + ty*ny + tz*nz, normal_length, out=dot,
              where=normal_length > 0)
    tx -= nx*dot; ty -= ny*dot; tz -= nz*dot
    tangent_length = tx*tx + ty*ty + tz*tz
    valid_basis = ((tangent_length > 0) & np.isfinite(normal_length) &
                   np.isfinite(normals).all(axis=1) & np.isfinite(tangent_length))
    invalid = np.flatnonzero(~(valid_frame & valid_basis))
    if len(invalid):
        corner = int(invalid[0])
        if not valid_frame[corner]:
            raise ValueError('%s corner %d cannot generate a usable tangent; check UV0 and normals' %
                             (mesh_name, corner))
        raise ValueError('%s corner %d tangent is parallel to its exported normal' %
                         (mesh_name, corner))
    scale = np.power(tangent_length, -.5)
    frames[:, :3] *= scale[:, None]
    # Keep contiguous storage through corner splitting and stream gathering.
    # A nested Python list here costs more than the numeric work on large rigs.
    return frames


def _recover_zero_uv_tangents(mesh, generated, normals, missing, uv_name="UV0"):
    """Recover MikkTSpace zero frames from actual float64 UV derivatives.

    Very thin but nonzero triangles can produce a zero Mikk frame at one
    corner. Only replace missing frames, using that corner's triangle and
    exported normal; undefined UVs/geometry remain validation errors.
    """
    frames = np.asarray(generated, dtype=np.float64)
    candidates = np.asarray(missing, dtype=np.int64)
    values = frames[candidates]
    invalid = (~np.isfinite(values).all(axis=1) |
               ~(values[:, :3] != 0).any(axis=1) |
               ~np.isin(values[:, 3], (-1, 1)))
    pending = set(map(int, candidates[invalid]))
    if not pending:
        return generated
    uv = mesh.uv_layers[uv_name].data
    normals = np.asarray(normals, dtype=np.float64)
    handedness = -1 if is_unity_left_handed(
        mesh.get('eiem_coordinate_space', 'unity-y-up-left-handed')) else 1
    recovered = 0
    mesh.calc_loop_triangles()
    for triangle in mesh.loop_triangles:
        corners = pending.intersection(triangle.loops)
        if not corners:
            continue
        positions = np.asarray([mesh.vertices[v].co for v in triangle.vertices], dtype=np.float64)
        coords = np.asarray([uv[i].uv for i in triangle.loops], dtype=np.float64)
        e1, e2 = positions[1:] - positions[0]
        d1, d2 = coords[1:] - coords[0]
        determinant = d1[0]*d2[1] - d1[1]*d2[0]
        if (not np.isfinite(determinant) or determinant == 0 or
                not np.isfinite(positions).all() or
                not np.any(np.cross(e1, e2))):
            continue
        tangent = (e1*d2[1] - e2*d1[1]) / determinant
        bitangent = (e2*d1[0] - e1*d2[0]) / determinant
        for corner in sorted(corners):
            normal = normals[corner]
            normal_length = np.dot(normal, normal)
            if not np.isfinite(normal_length) or normal_length == 0:
                continue
            value = tangent - normal * (np.dot(normal, tangent) / normal_length)
            length = np.linalg.norm(value)
            orientation = np.dot(np.cross(normal, value), bitangent)
            if (not np.isfinite(length) or length == 0 or
                    not np.isfinite(orientation) or orientation == 0):
                continue
            generated[corner] = (*value / length, (1 if orientation > 0 else -1) * handedness)
            pending.remove(corner)
            recovered += 1
        if not pending:
            break
    if recovered:
        print('[EFF] %s: recovered %d zero tangent corners from UV0 triangle derivatives' %
              (mesh.name, recovered))
    return generated


def mesh_export_tangents(mesh, source_normals, normal_corners, preserve_normals):
    """Retain usable authored frames; generate only missing frames from UV0.

    Authored point signs are stored in the source coordinate convention by
    make_mesh, whereas newly computed signs start in Blender's convention.
    Corner frames participate in serialization splitting (mirrored UVs can
    disagree even at corners with identical position, normal and UV).
    """
    tangent_name = resolve_author_attribute(
        mesh, "point", "tangent", "FLOAT_VECTOR")
    sign_name = resolve_author_attribute(
        mesh, "point", "tangent_sign", "FLOAT")
    tangent_attr = mesh.attributes.get(tangent_name) if tangent_name else None
    sign_attr = mesh.attributes.get(sign_name) if sign_name else None
    points = []
    if tangent_attr is not None or sign_attr is not None:
        if tangent_attr is None or sign_attr is None:
            raise ValueError("Tangent and TangentSign author attributes must both be present")
        if (tangent_attr.domain != "POINT" or tangent_attr.data_type != "FLOAT_VECTOR"
                or sign_attr.domain != "POINT" or sign_attr.data_type != "FLOAT"):
            raise ValueError("Tangent/TangentSign must be POINT vector/float attributes")
        vectors = get_point_attribute(mesh, tangent_name, "vector")
        signs = get_point_attribute(mesh, sign_name, "value")
        points = [(*vector, sign) for vector, sign in zip(vectors, signs)]

    def usable(value):
        # Do not normalize/orthogonalize valid custom source frames. In
        # particular, zero-filled attributes on joined geometry are missing
        # data, not valid tangents merely because the attribute exists.
        return (all(math.isfinite(x) for x in value)
                and any(x != 0 for x in value[:3]) and value[3] in (-1, 1))

    loop_vertices = mesh_loop_vertex_indices(mesh)

    def export_normal(index):
        value = (source_normals[loop_vertices[index]] if preserve_normals
                 else normal_corners[index])
        return Vector(value)

    def matches_normal(value, normal_value):
        normal = Vector(normal_value)
        tangent = Vector(value[:3])
        if normal.length_squared == 0.0 or tangent.length_squared == 0.0:
            return False
        # A tangent frame is meaningful only relative to the normal that will
        # actually be serialized. Joined meshes can retain a non-zero source
        # tangent while their final custom normal has changed.
        cosine = abs(normal.dot(tangent)) / (normal.length * tangent.length)
        return cosine <= 2.0e-3

    point_valid = [usable(value) for value in points] if points else [False] * len(mesh.vertices)
    # Imported/joined meshes often carry an attribute pair filled with zeroes.
    # Treat that exactly like an absent tangent stream; otherwise the partial
    # author-data path needlessly validates every corner before regenerating
    # every tangent anyway.
    all_missing = not points or not any(point_valid)
    if preserve_normals and not all_missing:
        # Every corner of a source vertex exports the same authored normal.
        # Validate that frame once per vertex rather than once per face corner.
        point_matches = [valid and matches_normal(value, normal)
                         for valid, value, normal in zip(point_valid, points, source_normals)]
        missing = ([index for index, vertex in enumerate(loop_vertices)
                    if not point_valid[vertex] or not point_matches[vertex]]
                   )
    elif not all_missing:
        missing = [index for index, vertex in enumerate(loop_vertices)
                   if not point_valid[vertex]
                   or not matches_normal(points[vertex], normal_corners[index])]
    else:
        missing = range(len(loop_vertices))
    if not missing:
        return points, []
    _, uv0 = next(mapped_export_uv_layers(mesh))
    if uv0 is None:
        if points:
            raise ValueError("%s has missing tangent frames but no UV0 to generate them" % mesh.name)
        # UV-less/untextured geometry is legal. Do not fabricate UV0 or a
        # tangent basis unrelated to any texture coordinates.
        return [], []

    # Blender's tangent cache is derived runtime data, not an authored Mesh
    # attribute.  For the common triangle/quad path we can calculate it on the
    # source Mesh directly and avoid copying every vertex, UV and custom
    # attribute.  The cache is discarded by Blender on the next edit and does
    # not change the serialized author data.  N-gons still use a temporary
    # triangulated copy because Blender refuses calc_tangents on them.
    has_ngons = any(len(polygon.vertices) > 4 for polygon in mesh.polygons)
    work = mesh.copy() if has_ngons else mesh
    source_loop_indices = list(range(len(mesh.loops)))
    try:
        # Blender refuses calc_tangents on n-gons even though the exporter
        # already serializes every face through loop_triangles.  Triangulate
        # only this temporary tangent mesh and retain a corner provenance
        # attribute so the generated frame can be mapped back to the original
        # loop indices.  The authored Mesh, shape keys and topology remain
        # untouched.
        if has_ngons:
            attr_name = "__EFF_TangentSourceLoop"
            suffix = 1
            while work.attributes.get(attr_name) is not None:
                attr_name = "__EFF_TangentSourceLoop.%d" % suffix
                suffix += 1
            source_attr = work.attributes.new(
                name=attr_name, type="INT", domain="CORNER")
            for index, item in enumerate(source_attr.data):
                item.value = index
            bmesh_data = bmesh.new()
            try:
                bmesh_data.from_mesh(work)
                bmesh.ops.triangulate(
                    bmesh_data,
                    faces=[face for face in bmesh_data.faces if len(face.verts) > 4],
                    quad_method="BEAUTY",
                    ngon_method="BEAUTY")
                bmesh_data.to_mesh(work)
            finally:
                bmesh_data.free()
            source_attr = work.attributes.get(attr_name)
            source_loop_indices = [None] * len(mesh.loops)
            for index, item in enumerate(source_attr.data):
                source_index = int(item.value)
                if 0 <= source_index < len(source_loop_indices):
                    # An n-gon corner can occur in more than one generated
                    # triangle. Any copy has the same source vertex/UV frame.
                    if source_loop_indices[source_index] is None:
                        source_loop_indices[source_index] = index
            if any(index is None for index in source_loop_indices):
                raise ValueError("%s tangent corner provenance is incomplete" % mesh.name)
            work.update()
        work.calc_tangents(uvmap=uv0.name)
        # Reading the whole tangent stream through RNA once is substantially
        # faster than crossing the Python/RNA boundary for every loop on a
        # large clothing Mesh.  Keep the same source-loop mapping used by the
        # N-gon path below.
        tangent_values = [0.0] * (len(work.loops) * 3)
        tangent_signs = [0.0] * len(work.loops)
        work.loops.foreach_get("tangent", tangent_values)
        work.loops.foreach_get("bitangent_sign", tangent_signs)
        handedness = -1 if is_unity_left_handed(
            mesh.get("eiem_coordinate_space", "unity-y-up-left-handed")) else 1
        generated = [
            (tangent_values[source_loop_indices[index] * 3],
             tangent_values[source_loop_indices[index] * 3 + 1],
             tangent_values[source_loop_indices[index] * 3 + 2],
             tangent_signs[source_loop_indices[index]] * handedness)
            for index in range(len(mesh.loops))
        ]
    finally:
        if has_ngons:
            bpy.data.meshes.remove(work)
    normal_values = (np.asarray(source_normals)[loop_vertices]
                     if preserve_normals else normal_corners)
    generated = _recover_zero_uv_tangents(mesh, generated, normal_values, missing, uv0.name)
    # The no-authored-tangent path is by far the common case for newly edited
    # geometry.  Avoid allocating a mathutils.Vector and calling a helper for
    # every corner; the scalar form produces the same orthogonalized frame and
    # is several times cheaper on clothing meshes with hundreds of thousands
    # of loops.  The general branch below remains for partially authored
    # tangent attributes.
    if all_missing:
        generated = _orthogonalize_missing_tangents(mesh.name, generated, normal_values)
    else:
        for loop_index in missing:
            value = generated[loop_index]
            if not usable(value):
                raise ValueError("%s corner %d cannot generate a usable tangent; check UV0 and normals" %
                                 (mesh.name, loop_index))
            normal = export_normal(loop_index)
            tangent = Vector(value[:3])
            # calc_tangents uses Blender's evaluated normals. Orthogonalize against
            # the exact normal selected for export in case a lossless source-normal
            # backup differs slightly from Blender's encoded custom-normal result.
            # A zero custom normal has no projection axis, so retain the UV tangent.
            normal_length_squared = normal.length_squared
            if not math.isfinite(normal_length_squared):
                raise ValueError("%s corner %d has a non-finite exported normal" %
                                 (mesh.name, loop_index))
            if normal_length_squared > 0.0:
                tangent -= normal * (tangent.dot(normal) / normal_length_squared)
            if tangent.length_squared == 0.0:
                raise ValueError("%s corner %d tangent is parallel to its exported normal" %
                                 (mesh.name, loop_index))
            tangent.normalize()
            generated[loop_index] = (*tangent, value[3])
    # Unreferenced loose vertices have no face/UV derivative. Keep valid source
    # data there, or a zero sentinel rather than inventing a direction.
    points = [points[i] if point_valid[i] else (0., 0., 0., 0.) for i in range(len(mesh.vertices))]
    if all_missing:
        corners = generated
    else:
        missing_set = set(missing)
        corners = [generated[index] if index in missing_set else points[vertex]
                   for index, vertex in enumerate(loop_vertices)]
    print("[EFF] %s: tangents retained on %d corners; generated %d corners from UV0" %
          (mesh.name, len(mesh.loops) - len(missing), len(missing)))
    return points, corners


def export_blend_shapes(obj, to_source, source_vertices):
    import numpy as np
    mesh = obj.data
    shape_keys = mesh.shape_keys
    if not shape_keys:
        return [], [], [], [], []
    basis = shape_keys.reference_key
    if not shape_keys.use_relative:
        raise ValueError("EFF 暂不支持绝对形态键，请使用相对 Basis 的形态键")
    for key in shape_keys.key_blocks:
        if key != basis and (key.relative_key != basis or key.vertex_group):
            raise ValueError("形态键 %s 必须相对 Basis，且不能使用顶点组遮罩" % key.name)
    metadata = parse_json_property(mesh, "eiem_blend_shapes_json", [])
    used = set()
    vertices = []
    frames = []
    channels = []
    weights = []

    delta_eps_sq = 1e-10
    n_mesh_verts = len(mesh.vertices)
    src_ids = np.asarray(source_vertices, dtype=np.int64)
    flip_x = (to_source is globals().get("blender_to_unity")) or (
        to_source((1.0, 2.0, 3.0)) == (-1.0, 2.0, 3.0)
        and to_source((-1.0, -2.0, -3.0)) == (1.0, -2.0, -3.0)
    )
    identity_coord = (not flip_x) and (
        to_source((1.0, 2.0, 3.0)) == (1.0, 2.0, 3.0)
        and to_source((-1.0, -2.0, -3.0)) == (-1.0, -2.0, -3.0)
    )
    basis_data = getattr(basis, "data", None) if len(src_ids) else None
    use_foreach = basis_data is not None and hasattr(basis_data, "foreach_get")
    if len(src_ids):
        if use_foreach and n_mesh_verts:
            basis_raw = np.empty(n_mesh_verts * 3, dtype=np.float32)
            basis_data.foreach_get("co", basis_raw)
            basis_co = basis_raw.reshape(n_mesh_verts, 3)
        else:
            basis_co = np.asarray([tuple(p.co) for p in basis_data], dtype=np.float32).reshape(-1, 3) if n_mesh_verts else np.empty((0, 3), dtype=np.float32)
        basis_src = basis_co[src_ids]
    else:
        basis_src = np.empty((0, 3), dtype=np.float32)
    zero3 = (0.0, 0.0, 0.0)

    def read_point_attr(attr_name):
        if not attr_name or not hasattr(mesh, "attributes"):
            return None
        attribute = mesh.attributes.get(attr_name)
        if attribute is None or attribute.domain != "POINT" or len(attribute.data) != n_mesh_verts:
            return None
        n = len(attribute.data)
        if not n:
            return np.empty((0, 3), dtype=np.float32)
        if hasattr(attribute.data, "foreach_get"):
            buf = np.empty(n * 3, dtype=np.float32)
            attribute.data.foreach_get("vector", buf)
            return buf.reshape(n, 3)
        return np.asarray([tuple(item.vector) for item in attribute.data], dtype=np.float32).reshape(n, 3)

    def append_frame(key, frame_metadata, channel_name):
        first = len(vertices)
        normal_attribute = str(frame_metadata.get("normal_attribute", ""))
        tangent_attribute = str(frame_metadata.get("tangent_attribute", ""))
        normal_arr = read_point_attr(normal_attribute) if normal_attribute else None
        tangent_arr = read_point_attr(tangent_attribute) if tangent_attribute else None
        if len(src_ids):
            if use_foreach and hasattr(key.data, "foreach_get") and n_mesh_verts:
                key_raw = np.empty(n_mesh_verts * 3, dtype=np.float32)
                key.data.foreach_get("co", key_raw)
                key_co = key_raw.reshape(n_mesh_verts, 3)
            else:
                key_co = np.asarray([tuple(p.co) for p in key.data], dtype=np.float32).reshape(-1, 3)
            dpos = (key_co[src_ids] - basis_src).astype(np.float64, copy=False)
            pos_sq = np.einsum("ij,ij->i", dpos, dpos)
            mask = pos_sq > delta_eps_sq
            dnrm_src = None
            dtan_src = None
            if normal_arr is not None:
                dnrm_src = normal_arr[src_ids].astype(np.float64, copy=False)
                mask |= np.einsum("ij,ij->i", dnrm_src, dnrm_src) > delta_eps_sq
            if tangent_arr is not None:
                dtan_src = tangent_arr[src_ids].astype(np.float64, copy=False)
                mask |= np.einsum("ij,ij->i", dtan_src, dtan_src) > delta_eps_sq
            active = np.flatnonzero(mask)
            if len(active):
                ap = dpos[active].copy()
                if flip_x:
                    ap[:, 0] *= -1.0
                if dnrm_src is not None:
                    an = dnrm_src[active].copy()
                    if flip_x:
                        an[:, 0] *= -1.0
                else:
                    an = None
                if dtan_src is not None:
                    at = dtan_src[active].copy()
                    if flip_x:
                        at[:, 0] *= -1.0
                else:
                    at = None
                if flip_x or identity_coord:
                    active_list = active.tolist()
                    ap_list = [tuple(row) for row in ap.tolist()]
                    if an is None and at is None:
                        vertices.extend((idx, p, zero3, zero3) for idx, p in zip(active_list, ap_list))
                    else:
                        an_list = [tuple(row) for row in an.tolist()] if an is not None else None
                        at_list = [tuple(row) for row in at.tolist()] if at is not None else None
                        for pos_i, idx in enumerate(active_list):
                            vertices.append((
                                idx,
                                ap_list[pos_i],
                                an_list[pos_i] if an_list is not None else zero3,
                                at_list[pos_i] if at_list is not None else zero3,
                            ))
                else:
                    for pos_i, idx in enumerate(active.tolist()):
                        p_val = to_source(Vector(ap[pos_i]))
                        n_val = to_source(Vector(an[pos_i])) if an is not None else to_source(Vector(zero3))
                        t_val = to_source(Vector(at[pos_i])) if at is not None else to_source(Vector(zero3))
                        vertices.append((idx, p_val, n_val, t_val))
        frames.append((
            # Modern Unity frames have no name field. The preserved legacy
            # source_name may be empty or label a frame rather than its channel.
            # EFF's frame identity is the owning channel, including multi-frame keys.
            channel_name, first, len(vertices) - first,
            normal_arr is not None, tangent_arr is not None,
            bool(frame_metadata.get("has_additional_normals", False)),
        ))
        weights.append(float(frame_metadata.get("weight", 100.0)))

    for channel_metadata in metadata:
        name = str(channel_metadata.get("name", "Shape"))
        first_frame = len(frames)
        for frame_metadata in channel_metadata.get("frames", []):
            key_name = str(frame_metadata.get("key", ""))
            key = shape_keys.key_blocks.get(key_name)
            if key is None or key == basis:
                continue
            used.add(key.name)
            append_frame(key, frame_metadata, name)
        frame_count = len(frames) - first_frame
        if frame_count:
            channels.append((name, int(channel_metadata.get(
                "hash", zlib.crc32(name.encode("utf-8")) & 0xffffffff)),
                first_frame, frame_count))

    # Shape Keys created by the user are valid new channels even though they
    # have no imported metadata.
    for key in shape_keys.key_blocks:
        if key == basis or key.name in used:
            continue
        first_frame = len(frames)
        append_frame(key, {"weight": 100.0}, key.name)
        channels.append((key.name, zlib.crc32(key.name.encode("utf-8")) & 0xffffffff,
                         first_frame, 1))

    additional = parse_json_property(mesh, "eiem_blend_additional_json", [])
    original_count = int(mesh.get("eiem_original_vertex_count", len(mesh.vertices)))
    if additional and (original_count != len(mesh.vertices)
                       or len(source_vertices) != len(mesh.vertices)):
        # This game-specific auxiliary stream has no verified index mapping.
        # Standard shape position/normal/tangent deltas above are remapped;
        # do not guess a layout for opaque additional-normal data.
        raise ValueError("blend-shape additional normals have no verified mapping for topology changes or seam splitting")
    converted_additional = [to_source(value) for value in additional]
    return vertices, frames, channels, weights, converted_additional


def source_skin_binding(obj, armature):
    """Original binding metadata, keyed by path rather than mutable bone order."""
    poses = parse_json_property(obj, "eiem_bindposes_json", [])
    paths = parse_json_property(obj, "eiem_bone_paths_json", [])
    if not paths:
        bones = list(armature.data.bones)
        palette = parse_json_property(obj, "eiem_bone_palette_json", [])
        if any(not 0 <= int(i) < len(bones) for i in palette):
            raise ValueError("%s 的原骨骼映射引用了不存在的骨骼" % obj.name)
        paths = [str(bones[int(i)].get("eiem_path", bones[int(i)].name)) for i in palette]
    if len(paths) != len(poses) or len(set(paths)) != len(paths):
        raise ValueError("%s 的骨骼路径与绑定矩阵不完整或重复" % obj.name)
    if any(len(pose) != 16 or not all(math.isfinite(x) for x in pose) for pose in poses):
        raise ValueError("%s 的骨骼绑定矩阵无效" % obj.name)
    return dict(zip(paths, poses))


def shared_skin_bindings(armature):
    # Imported source records live on the shared skeleton, so deleting a
    # donor object does not delete its binding information. Existing projects
    # contribute the same original metadata from their surviving objects.
    records = parse_json_property(armature.data, "eiem_source_bindings_json", [])
    for other in sorted(bpy.data.objects, key=lambda item: item.name):
        if other.type == "MESH" and other.find_armature() == armature:
            record = source_skin_binding(other, armature)
            if record and record not in records:
                records.append(record)
    return records


def _unique_source_donors(values):
    donors = []
    for value in values:
        if (not isinstance(value, (list, tuple)) or len(value) != 3 or
                not str(value[0]).strip() or not str(value[1]).strip()):
            continue
        try:
            slot = int(value[2])
        except (TypeError, ValueError):
            continue
        if slot < 0:
            continue
        candidate = (str(value[0]).replace("\\", "/").strip(),
                     str(value[1]).strip(), slot)
        if not candidate[0] or not candidate[1]:
            continue
        if candidate not in donors:
            donors.append(candidate)
    return donors


def _source_candidates_for_object(obj, armature):
    """Return source Renderer palette donors keyed by authored bone path.

    A replacement may add a group that was present on a sibling source Mesh.
    The donor identity is kept as Mesh path/asset/slot metadata. It is never
    inferred from a runtime Transform name or from this object's local LOD
    order.
    """
    paths = parse_json_property(obj, "eiem_bone_paths_json", [])
    if not paths:
        return {}
    raw_candidates = parse_json_property(
        obj, "eiem_bone_source_candidates_json", [])
    raw_sources = parse_json_property(obj, "eiem_bone_sources_json", [])
    original_palette = parse_json_property(obj, "eiem_bone_palette_json", [])
    source_path = str(obj.data.get("eiem_target_path",
                                  obj.data.get("eiem_source", ""))).strip()
    source_asset = str(obj.data.get("eiem_target_asset",
                                  obj.data.get("eiem_asset", obj.name))).strip()
    result = {}
    for slot, path in enumerate(paths):
        values = []
        if len(raw_candidates) == len(paths) and isinstance(raw_candidates[slot], list):
            values = raw_candidates[slot]
        elif slot < len(raw_sources):
            values = [raw_sources[slot]]
        elif (not raw_sources and source_path and source_asset and
              slot < len(original_palette)):
            values = [[source_path, source_asset, slot]]
        donors = _unique_source_donors(values)
        if donors:
            result[str(path)] = donors
    return result


def shared_bone_source_candidates(armature):
    """Collect every native Mesh/slot donor in this Blender armature scene."""
    records = parse_json_property(
        armature.data, "eiem_source_bone_candidates_json", {})
    if not isinstance(records, dict):
        records = {}
    # JSON restores tuple donors as lists. Canonicalise the saved catalog on
    # every export so tuple donors from scene objects cannot multiply it.
    records = {str(path): donors for path, values in records.items()
               if (donors := _unique_source_donors(values if isinstance(values, list) else []))}
    for other in sorted(bpy.data.objects, key=lambda item: item.name):
        if other.type != "MESH" or other.find_armature() != armature:
            continue
        for path, candidates in _source_candidates_for_object(other, armature).items():
            target = records.setdefault(path, [])
            for candidate in candidates:
                if candidate not in target:
                    target.append(candidate)
    # Keep the authoring-side donor catalog with the shared Armature.  A user
    # may hide or delete a source object after importing it; exports still
    # retain the exact source identities observed before that edit.
    armature.data["eiem_source_bone_candidates_json"] = json.dumps(
        records, separators=(",", ":"))
    return records


def _skin_export_context(armature, cache=None):
    """Share validated skeleton data only within one synchronous export."""
    key = int(armature.as_pointer())
    if cache is not None and key in cache:
        return cache[key]
    nodes = skeleton_author_nodes(armature)
    sibling_indices, child_counts = {}, {}
    # Bone collection order is the serialized child order, including unused
    # bones. Do not sort names or prune zero-weight siblings.
    for bone in armature.data.bones:
        parent = bone.parent.name if bone.parent else None
        sibling_indices[bone.name] = child_counts.get(parent, 0)
        child_counts[parent] = sibling_indices[bone.name] + 1
    context = dict(nodes=nodes,
                   by_path={record[0]: bone for bone, record, _ in nodes},
                   by_name={bone.name: record[0] for bone, record, _ in nodes},
                   records={bone.name: record for bone, record, _ in nodes},
                   authored={record[0]: bool(source) for _, record, source in nodes},
                   sibling_indices=sibling_indices, index_paths={})
    if cache is not None:
        cache[key] = context
    return context


def explicit_skeleton_bone_index_paths(armature, paths, context=None):
    """Serialize paths for an explicit Mod-owned Skeleton resource.

    Ordinary Mesh replacement does not use these paths. They remain in the
    v6 payload so an explicit Skeleton can address its own generated nodes.
    """
    context = context if context is not None else _skin_export_context(armature)
    by_path = context['by_path']
    memo = context['index_paths']
    result = []
    for path in paths:
        bone = by_path.get(path)
        if bone is None:
            raise ValueError("共享骨架中不存在骨骼路径：" + path)
        # Skeleton resources contain an empty serialization root above the
        # first named Transform (usually ``Root``).  Runtime resolution starts
        # from that named Transform, so make the identity relative to the
        # named root instead of emitting the empty-root child index as a
        # spurious leading component.
        root_path = path.split("/", 1)[0] if path else ""
        root = by_path.get(root_path)
        if root is None:
            raise ValueError("共享骨架中不存在根骨骼路径：" + root_path)
        pending = []
        while bone != root and (root.name, bone.name) not in memo:
            if bone.parent is None:
                raise ValueError("骨骼不属于其声明的根路径：" + path)
            try:
                index = context['sibling_indices'][bone.name]
            except KeyError:
                raise ValueError("无法确定骨骼的同级顺序：" + path)
            pending.append((bone.name, index))
            bone = bone.parent
        value = '' if bone == root else memo[(root.name, bone.name)]
        for name, index in reversed(pending):
            value = value + '/' + str(index) if value else str(index)
            memo[(root.name, name)] = value
        result.append(value)
    return result


def export_skin_binding(obj, armature, source_vertices, skin_cache=None, *, independent=False):
    """Export only the palette slots used by positive vertex weights."""
    if not armature:
        # A static consumer can reuse a source Mesh carrying unused skin
        # metadata. Without a renderer bone palette none of it is a binding.
        if not parse_json_property(obj, "eiem_bone_paths_json", []):
            return ([], [], [], [], [], [], [])
        raise ValueError("%s 保留了蒙皮绑定，但缺少有效的 Armature 修改器；请将修改器关联到原骨架 %s" %
                         (obj.name, obj.get('eiem_skeleton', '')))
    original = source_skin_binding(obj, armature)
    hashes = [int(x) for x in parse_json_property(obj, "eiem_bone_hashes_json", [])]
    if (not original and not independent) or len(hashes) != len(original):
        raise ValueError("%s 缺少完整的原骨骼绑定信息" % obj.name)
    context = _skin_export_context(armature, skin_cache)
    by_path = context['by_path']
    missing = set(original) - by_path.keys()
    if missing:
        raise ValueError("原骨骼已不在共享骨架中：" + sorted(missing)[0])
    by_name = context['by_name']
    imported_group_paths = parse_json_property(
        obj, "eiem_vertex_group_bone_paths_json", {})
    if not isinstance(imported_group_paths, dict):
        imported_group_paths = {}
    paths = list(original)
    # An empty vertex group is not a skinning dependency. In particular, a
    # copied garment can carry names of new physics chains it never uses.
    # Read RNA influences once and reuse them for final slot assignment.
    group_names = [group.name for group in obj.vertex_groups]
    weighted_vertices = [[(int(g.group), float(g.weight)) for g in vertex.groups
                          if g.weight > 0] for vertex in obj.data.vertices]
    used_groups = {index for influences in weighted_vertices for index, weight in influences}

    def group_path(index):
        if not 0 <= index < len(group_names):
            return None
        mapped = imported_group_paths.get(group_names[index])
        if mapped in by_path:
            return mapped
        return by_name.get(group_names[index])

    additions = sorted({path for index in used_groups
                         if (path := group_path(index)) is not None} - original.keys())
    matrices = dict(original)
    if additions and independent and not original:
        # A Blender-authored mesh has no native palette. Build inverse binds
        # in armature-local rest space while leaving its mesh vertices local.
        basis = unity_transform_matrix_to_blender_basis()
        inverse = basis.inverted()
        mesh_to_rig = armature.matrix_world.inverted() @ obj.matrix_world
        mesh_basis = Matrix.Diagonal((-1, 1, 1, 1))
        for path in additions:
            matrix = inverse @ by_path[path].matrix_local.inverted() @ mesh_to_rig @ mesh_basis
            matrices[path] = [matrix[row][col] for col in range(4) for row in range(4)]
        paths.extend(additions)
        hashes.extend(zlib.crc32(path.encode("utf-8")) & 0xffffffff for path in additions)
    elif additions:
        def matrix(values):
            return Matrix([values[row::4] for row in range(4)])
        def flat(value):
            return [value[row][column] for column in range(4) for row in range(4)]
        if 'bindings' not in context:
            context['bindings'] = shared_skin_bindings(armature)
        pending = list(context['bindings'])
        while pending:
            progress = False
            for record in list(pending):
                common = sorted(matrices.keys() & record.keys())
                if not common:
                    continue
                anchor = common[0]
                basis = matrix(record[anchor]).inverted() @ matrix(matrices[anchor])
                converted = {p: flat(matrix(v) @ basis) for p, v in record.items()}
                if any(max(abs(a-b) for a,b in zip(converted[p], matrices[p])) > 1e-4 for p in common):
                    raise ValueError("共享骨架的原生绑定姿态不一致，不能合并骨骼：" + anchor)
                for p, v in converted.items():
                    if p not in matrices:
                        matrices[p] = v
                pending.remove(record)
                progress = True
            if not progress:
                break
        # A bone never used by a source mesh has no authored inverse bind
        # matrix. Generate only that new slot from the skeleton's rest TRS,
        # calibrated to an existing bind frame; never overwrite original slots.
        world = {}
        def rest(bone):
            if bone.name not in world:
                record = context['records'][bone.name]
                p, q, s = record[2:]
                local = Matrix.LocRotScale(Vector(p), Quaternion((q[3],q[0],q[1],q[2])), Vector(s))
                world[bone.name] = rest(bone.parent) @ local if bone.parent else local
            return world[bone.name]
        for p in additions:
            if p not in matrices:
                bone = by_path[p]
                ancestor = bone.parent
                while ancestor and by_name[ancestor.name] not in matrices:
                    ancestor = ancestor.parent
                anchor = by_name[ancestor.name] if ancestor else next(iter(original))
                matrices[p] = flat(rest(bone).inverted() @ rest(by_path[anchor]) @ matrix(matrices[anchor]))
        paths.extend(additions)
        hashes.extend(zlib.crc32(p.encode("utf-8")) & 0xffffffff for p in additions)
    slot = {by_path[p].name:i for i,p in enumerate(paths)}
    path_slots = {path: index for index, path in enumerate(paths)}
    # Resolve vertex-group names once. The old path read every Blender RNA
    # vertex-group name twice: once for validation and again while building
    # the exported influences. Large clothing meshes can have hundreds of
    # thousands of vertex/group pairs, so keep the same validation while
    # constructing the final influence list in one pass.
    group_slots = {}
    for index, name in enumerate(group_names):
        path = group_path(index)
        if path in path_slots:
            group_slots[index] = path_slots[path]
        elif name in slot:
            group_slots[index] = slot[name]
    skin_by_vertex = []
    reduced = 0
    used = {loop.vertex_index for loop in obj.data.loops}
    for vertex in obj.data.vertices:
        influences = []
        for group_index, weight in weighted_vertices[vertex.index]:
            influence_slot = group_slots.get(group_index)
            if influence_slot is None:
                if independent and not original:
                    # Blender itself ignores groups with no corresponding bone.
                    continue
                group_name = (group_names[group_index]
                              if 0 <= group_index < len(group_names)
                              else "<invalid>")
                raise ValueError(
                    "%s \u9876\u70b9 %d \u7684\u9876\u70b9\u7ec4 %s \u5728\u5171\u4eab\u9aa8\u67b6\u4e2d\u4e0d\u5b58\u5728" %
                    (obj.name, vertex.index, group_name))
            influences.append((weight, influence_slot))
        if not influences and vertex.index in used:
            raise ValueError("%s 顶点 %d 没有骨骼权重" % (obj.name, vertex.index))
        influences.sort(key=lambda pair:(-pair[0],pair[1]))
        if len(influences) > 4:
            reduced += 1
            influences = influences[:4]
            total = sum(w for w,i in influences)
            influences = [(w/total,i) for w,i in influences]
        # Preserve valid source floats. Normalize only genuinely unnormalised
        # author weights, not float32 rounding in untouched source assets.
        total = sum(w for w,i in influences)
        if total and abs(total-1) > 1e-5:
            influences = [(w/total,i) for w,i in influences]
        influences += [(0.,0)] * (4-len(influences))
        skin_by_vertex.append((tuple(w for w,i in influences),tuple(i for w,i in influences)))
    if reduced:
        print("[EFF] %s: %d vertices reduced to the four strongest normalized skin influences" % (obj.name,reduced))
    used_slots = set()
    for vertex_index in source_vertices:
        weights, indices = skin_by_vertex[vertex_index]
        used_slots.update(index for weight, index in zip(weights, indices)
                          if weight > 0)
    used_slots = sorted(used_slots)
    if not used_slots:
        return ([], [], [], [], [], [], [])

    # Compact only the serialized Mesh palette; keep the Blender-side source
    # palette and vertex groups intact for lossless authoring round trips.
    remap = {old: new for new, old in enumerate(used_slots)}
    exported_skin = []
    for vertex_index in source_vertices:
        weights, indices = skin_by_vertex[vertex_index]
        exported_skin.append((
            weights, tuple(remap[index] if weight > 0 else 0
                           for weight, index in zip(weights, indices))))
    paths = [paths[index] for index in used_slots]
    hashes = [hashes[index] for index in used_slots]
    if independent:
        return (exported_skin, [matrices[p] for p in paths], hashes, paths,
                explicit_skeleton_bone_index_paths(armature, paths, context),
                [("", "", 0)] * len(paths), [[] for _ in paths])
    if 'candidates' not in context:
        context['candidates'] = shared_bone_source_candidates(armature)
    catalog = context['candidates']
    authored_nodes = context['authored']
    source_candidates = []
    for path in paths:
        candidates = list(catalog.get(path, []))
        if not candidates and authored_nodes.get(path, True):
            raise ValueError(
                "%s 骨骼 %s 没有任何原生 Mesh 供体槽；当前 Mesh 阶段不能伪造槽号"
                % (obj.name, path))
        source_candidates.append(candidates)
    # Every exported palette slot must have a complete source identity for
    # ordinary native Mesh replacement. Empty entries are reserved for slots
    # supplied by an explicit Mod-owned Skeleton resource.
    if (len(source_candidates) != len(paths) or any(
            any(not isinstance(candidate, tuple) or len(candidate) != 3 or
                not candidate[0] or not candidate[1] or candidate[2] < 0
                for candidate in candidates)
            for candidates in source_candidates)):
        raise ValueError("%s source Renderer bone candidate table is incomplete" % obj.name)
    sources = [candidates[0] if candidates else ("", "", 0)
               for candidates in source_candidates]
    return (exported_skin,
            [matrices[p] for p in paths], hashes, paths,
            explicit_skeleton_bone_index_paths(armature, paths, context), sources,
            source_candidates)


def write_mesh(path, obj, return_snapshot=False, skin_cache=None, *, independent=False):
    mesh = obj.data
    mesh.calc_loop_triangles()
    coordinate = mesh.get("eiem_coordinate_space", "unity-y-up-left-handed")
    to_source = blender_to_unity if is_unity_left_handed(coordinate) else (lambda value: tuple(value))
    # EFF stores one normal per vertex, whereas Blender evaluates custom
    # normals per face corner. Keep the original float32 values for a lossless
    # untouched round trip; after a native Blender normal edit, export the
    # evaluated state instead of silently falling back to that backup.
    source_normal_name = resolve_author_attribute(
        mesh, "point", "source_normal", "FLOAT_VECTOR")
    source_normals = get_point_attribute(mesh, source_normal_name, "vector")
    baseline_crc = str(mesh.get("eiem_normal_baseline_crc", ""))
    preserve_normals = (source_normals is not None and baseline_crc and
                        (normal_state_crc(mesh) == baseline_crc or
                         normal_state_matches_source(mesh, source_normals)))
    normal_corners = [] if preserve_normals else [tuple(c.vector) for c in mesh.corner_normals]
    uv_channels = mesh_export_uv_channels(mesh)
    color_domain, color_values = mesh_export_colors(mesh)
    tangent_points, tangent_corners = mesh_export_tangents(
        mesh, source_normals, normal_corners, preserve_normals)
    corner_channels = [channel[1] for channel in uv_channels if channel is not None]
    if not preserve_normals:
        corner_channels.append(normal_corners)
    if color_domain == "CORNER":
        corner_channels.append(color_values)
    if len(tangent_corners):
        corner_channels.append(tangent_corners)
    source_vertices, source_loops, loop_vertices = export_corner_map(
        mesh, corner_channels, include_loose=not return_snapshot)

    coordinates = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get('co', coordinates)
    reflected = is_unity_left_handed(coordinate)
    vertex_values = coordinates.reshape(-1, 3)[source_vertices].astype(np.float64)
    if reflected:
        vertex_values[:, 0] *= -1
    vertices = vertex_values.ravel().tolist()
    normal_values = [source_normals[source] if preserve_normals else
                     normal_corners[loop] if loop is not None else tuple(mesh.vertices[source].normal)
                     for source, loop in zip(source_vertices, source_loops)]
    normal_array = np.asarray(normal_values, dtype=np.float64).reshape(-1, 3).copy()
    if reflected:
        normal_array[:, 0] *= -1
    normals = normal_array.ravel().tolist()

    tangents = []
    if tangent_points:
        tangent_array = np.asarray(tangent_points, dtype=np.float64)[source_vertices].copy()
        if len(tangent_corners):
            present = np.fromiter((i is not None for i in source_loops), dtype=np.bool_, count=len(source_loops))
            loop_indices = np.fromiter((i for i in source_loops if i is not None), dtype=np.int64)
            tangent_array[present] = np.asarray(tangent_corners, dtype=np.float64)[loop_indices]
        if reflected:
            tangent_array[:, 0] *= -1
        tangents = tangent_array.ravel().tolist()
    source_ids = np.asarray(source_vertices, dtype=np.int64)
    corner_ids = np.fromiter((loop if loop is not None else -1 for loop in source_loops),
                             dtype=np.int64, count=len(source_loops))
    corner_mask = corner_ids >= 0
    colors = []
    if color_values:
        color_array = np.asarray(color_values, dtype=np.float64)
        if color_domain == "POINT":
            colors = color_array[source_ids].ravel().tolist()
        else:
            output_colors = np.zeros((len(source_ids), 4), dtype=np.float64)
            output_colors[corner_mask] = color_array[corner_ids[corner_mask]]
            colors = output_colors.ravel().tolist()
    uv_layers = []
    for channel in uv_channels:
        values = []
        if channel is not None:
            dimension, xy, zw = channel
            output_uvs = np.zeros((len(source_ids), dimension), dtype=np.float64)
            output_uvs[corner_mask, :2] = np.asarray(xy)[corner_ids[corner_mask]]
            if dimension > 2:
                output_uvs[:, 2:] = np.asarray(zw)[source_ids, :dimension - 2]
            values = output_uvs.ravel().tolist()
        uv_layers.append(values)

    indices = []
    triangle_loops = np.empty(len(mesh.loop_triangles)*3, dtype=np.int32)
    mesh.loop_triangles.foreach_get('loops', triangle_loops)
    triangle_materials = np.empty(len(mesh.loop_triangles), dtype=np.int32)
    mesh.loop_triangles.foreach_get('material_index', triangle_materials)
    triangle_vertices = np.asarray(loop_vertices)[triangle_loops].reshape(-1, 3)
    if reflected:
        triangle_vertices = triangle_vertices[:, (0, 2, 1)]
    submeshes = []
    # A submesh's position is its material slot. Keep empty slots before an
    # occupied slot instead of renumbering faces after the user deletes them.
    for submesh in range(int(triangle_materials.max()) + 1 if len(triangle_materials) else 0):
        submesh_vertices = triangle_vertices[triangle_materials == submesh].ravel()
        values = submesh_vertices.tolist()
        start = len(indices)
        indices.extend(values)
        first_vertex = int(submesh_vertices.min()) if len(values) else 0
        vertex_count = int(submesh_vertices.max()) - first_vertex + 1 if len(values) else 0
        submeshes.append((0, start, len(values), 0, first_vertex, vertex_count))

    armature = next((modifier.object for modifier in obj.modifiers
                     if modifier.type == "ARMATURE" and modifier.object), None)
    (skin, bindposes, bone_hashes, bone_paths, bone_index_paths,
     bone_sources, bone_source_candidates) = export_skin_binding(
        obj, armature, source_vertices, skin_cache, independent=independent)
    blend_vertices, blend_frames, blend_channels, blend_weights, additional = export_blend_shapes(obj, to_source, source_vertices)

    if return_snapshot:
        # Same corner/skin/shape mapping as the editable writer, without an
        # intermediate author file or merged-submesh runtime workaround.
        return dict(version=6, coordinate=coordinate,
                    source=obj.data.get("eiem_source", ""),
                    name=obj.data.get("eiem_asset", obj.name),
                    vertex_count=len(source_vertices), vertices=vertices,
                    normals=normals, tangents=tangents, colors=colors, uvs=uv_layers,
                    indices=indices, index_count=len(indices), submeshes=submeshes,
                    skin=skin, bindposes=bindposes, bone_hashes=bone_hashes,
                    bone_paths=bone_paths, bone_index_paths=bone_index_paths,
                    bone_sources=bone_sources, bone_source_candidates=bone_source_candidates,
                    blend_vertices=blend_vertices, blend_frames=blend_frames,
                    blend_channels=blend_channels, blend_weights=blend_weights,
                    additional=additional)
    payload = dict(version=6, coordinate=coordinate,
                   source=obj.data.get("eiem_source", ""),
                   name=obj.data.get("eiem_asset", obj.name),
                   vertex_count=len(source_vertices), vertices=vertices,
                   normals=normals, tangents=tangents, colors=colors, uvs=uv_layers,
                   indices=indices, submeshes=submeshes, skin=skin,
                   bindposes=bindposes, bone_hashes=bone_hashes,
                   bone_paths=bone_paths, bone_index_paths=bone_index_paths,
                   bone_sources=bone_sources, bone_source_candidates=bone_source_candidates,
                   blend_vertices=blend_vertices, blend_frames=blend_frames,
                   blend_channels=blend_channels, blend_weights=blend_weights,
                   additional=additional)
    path.write_bytes(format_io.encode_mesh(payload))


def is_source_bone(bone):
    return bool(bone.get("eiem_skeleton_source", "eiem_path" in bone))


def skeleton_retargets(rig, records):
    paths = {bone.name: (record[0], native) for bone, record, native in records}
    pairs = {}
    for index, row in enumerate(rig.data.eiem_bone_retargets, 1):
        if not row.source and not row.target:
            continue
        source_path, native = paths.get(row.source, ("", False))
        target_path, target_native = paths.get(row.target, ("", True))
        if not source_path or not native or not target_path or target_native:
            raise ValueError(f"{rig.name} 的骨骼重定向第 {index} 项需要选择游戏源骨与新增目标骨。")
        if target_path in pairs:
            raise ValueError(f"{rig.name} 的目标骨 {row.target} 已有重定向来源。")
        pairs[target_path] = source_path
    return pairs


def restore_skeleton_retargets(rig, retargets):
    if retargets:
        names = {bone["eiem_path"]: bone.name for bone in rig.data.bones if "eiem_path" in bone}
        for target, source in sorted(retargets.items()):
            row = rig.data.eiem_bone_retargets.add()
            row.source = names[source]
            row.target = names[target]


def skeleton_author_nodes(obj):
    """Source nodes are references, new nodes carry actual parent-local TRS.

    This is shared by Mesh bind-pose generation and Skeleton serialization.
    A source bone edit is rejected, never silently replaced with stale metadata.
    """
    records, paths, indices, source_world = [], {}, {}, {}
    seen_paths = set()
    visiting = set()
    unchanged_rest = set()
    def visit(bone):
        if bone.name in indices:
            return
        if bone.name in visiting:
            raise ValueError("骨架存在循环父级：" + bone.name)
        visiting.add(bone.name)
        if bone.parent:
            visit(bone.parent)
        source = is_source_bone(bone)
        parent_path = paths[bone.parent.name] if bone.parent else ""
        path = str(bone.get("eiem_path", bone.name)) if source else (
            parent_path + "/" + bone.name if parent_path else bone.name)
        if path in seen_paths:
            raise ValueError("共享骨架中存在重复路径：" + path + "；复制的骨骼仍带有源身份，请使用新建骨骼")
        seen_paths.add(path)
        if source:
            p, q, s = (bone.get("eiem_local_" + key) for key in ("position", "rotation", "scale"))
            if p is None or q is None or s is None:
                raise ValueError("源骨骼缺少局部绑定数据：" + bone.name)
            expected_parent = str(bone.get("eiem_source_parent", path.rsplit("/", 1)[0] if "/" in path else ""))
            if parent_path != expected_parent:
                raise ValueError("暂不支持改变源骨骼父级：" + bone.name)
            local = Matrix.LocRotScale(Vector(p), Quaternion((q[3],q[0],q[1],q[2])), Vector(s))
            source_world[bone.name] = source_world[bone.parent.name] @ local if bone.parent else local
            baseline = bone.get("eiem_rest_display")
            expected = (Matrix([baseline[i:i+4] for i in range(0,16,4)]) if baseline else
                        unity_transform_matrix_to_blender(source_world[bone.name]))
            if not baseline:
                # Older author files have original TRS but no display snapshot.
                # Blender bones strip axis lengths; compare their normalized basis.
                expected = Matrix.LocRotScale(expected.translation, expected.to_quaternion(), Vector((1,1,1)))
            if max(abs(expected[r][c]-bone.matrix_local[r][c]) for r in range(4) for c in range(4)) > 1e-4:
                raise ValueError("源骨骼绑定姿态已改变，当前仅支持增加骨骼：" + bone.name)
            unchanged_rest.add(bone.name)
        elif (bone.get("eiem_preserve_author_rest") and bone.get("eiem_path") == path
              and (not bone.parent or bone.parent.name in unchanged_rest)
              and max(abs(value - bone.matrix_local[i // 4][i % 4])
                      for i, value in enumerate(bone["eiem_rest_display"])) <= 1e-4):
            p, q, s = (bone["eiem_local_" + key] for key in ("position", "rotation", "scale"))
            local = Matrix.LocRotScale(Vector(p), Quaternion((q[3],q[0],q[1],q[2])), Vector(s))
            source_world[bone.name] = source_world[bone.parent.name] @ local if bone.parent else local
            unchanged_rest.add(bone.name)
        else:
            if "/" in bone.name or "\\" in bone.name:
                raise ValueError("骨骼名称不能包含路径分隔符：" + bone.name)
            # EditBone discards source axis scale. Use the preserved native
            # parent world, not its display-only Blender matrix, to derive TRS.
            basis = unity_transform_matrix_to_blender_basis()
            authored_world = basis.inverted() @ bone.matrix_local @ basis
            local = source_world[bone.parent.name].inverted() @ authored_world if bone.parent else authored_world
            position, rotation, scale = local.decompose()
            if any(v == 0 for v in scale) or max(abs(local[r][c]-Matrix.LocRotScale(position,rotation,scale)[r][c])
                                     for r in range(4) for c in range(4)) > 1e-4:
                raise ValueError("新增骨骼含不可表达的缩放或剪切：" + bone.name)
            p, q, s = tuple(position), (rotation.x,rotation.y,rotation.z,rotation.w), tuple(scale)
            source_world[bone.name] = source_world[bone.parent.name] @ local if bone.parent else local
        indices[bone.name] = len(records)
        paths[bone.name] = path
        records.append((bone, (path, indices.get(bone.parent.name, -1) if bone.parent else -1,
                              tuple(p), tuple(q), tuple(s)), source))
        visiting.remove(bone.name)
    for bone in obj.data.bones:
        visit(bone)
    validate_skeleton_nodes([record for bone, record, source in records],
                            [source for bone, record, source in records])
    return records


def encode_skeleton(obj, *, records=None):
    if records is None:
        records = skeleton_author_nodes(obj)
    writer = Writer(); writer.raw(MAGIC_SKEL); writer.i32(2)
    writer.string(obj.get("eiem_coordinate_space", "unity-y-up-left-handed"))
    writer.i32(len(records))
    for bone, record, source in records:
        bone_path, parent, position, rotation, scale = record
        writer.string(bone_path)
        writer.i32(parent)
        writer.raw(struct.pack("<3f", *(float(value) for value in position)))
        writer.raw(struct.pack("<4f", *(float(value) for value in rotation)))
        writer.raw(struct.pack("<3f", *(float(value) for value in scale)))
    # This file represents one shared skeleton hierarchy.  Renderer-local bone
    # palettes are serialized in their Mesh resources as hashes/bindposes and
    # must never turn into duplicate Armatures.
    writer.i32(0)
    writer.i32(-1)
    writer.i32(len(records))
    writer.raw(bytes(int(source) for bone, record, source in records))
    return bytes(writer.data)


def write_skeleton(path, obj):
    Path(path).write_bytes(encode_skeleton(obj))


def write_texture(path, image):
    """Write the Blender image used by a Texture resource as a PNG.

    Unedited imported images are copied byte-for-byte. Dirty/generated images
    are encoded from Blender's current pixel buffer, so texture painting and
    image replacement both survive package export.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    source = ""
    if image.source == "FILE" and image.filepath:
        source = bpy.path.abspath(image.filepath, library=image.library)
    if not image.is_dirty and not image.packed_file and source and Path(source).is_file():
        if Path(source).resolve() != path.resolve():
            shutil.copy2(source, path)
        return

    old_format = image.file_format
    try:
        image.file_format = 'PNG'
        image.save(filepath=str(path), save_copy=True)
    finally:
        image.file_format = old_format


def image_absolute_path(image):
    if not image or not image.filepath:
        return ""
    return str(Path(bpy.path.abspath(image.filepath, library=image.library)).resolve())


class ExportImages(dict):
    """Resolve each image path and content comparison once per export."""
    def __init__(self):
        super().__init__()
        self.paths = {}
        self.digests = {}

    def path(self, image):
        if image not in self.paths:
            self.paths[image] = image_absolute_path(image)
        return self.paths[image]

    def digest(self, path):
        if path not in self.digests:
            self.digests[path] = file_content_digest(path)
        return self.digests[path]


def texture_section_base(path):
    """Return a stable INI section name without doubling a Texture prefix."""
    fragment = re.sub(r"[^A-Za-z0-9_]", "_", Path(path).stem).strip("_") or "External"
    fragment = fragment[:1].upper() + fragment[1:]
    return fragment if fragment.lower().startswith("texture") else "Texture" + fragment


def unique_texture_section(path, images_by_section):
    base = texture_section_base(path)
    used = {str(section).lower() for section in images_by_section}
    candidate = base
    serial = 2
    while candidate.lower() in used:
        candidate = "%s%d" % (base, serial)
        serial += 1
    return candidate


def file_content_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def texture_images_equal(first, second, images=None):
    """Compare two unedited image resources by their actual source bytes."""
    if first is None or second is None:
        return False
    if first is second:
        return not first.is_dirty
    if first.is_dirty or second.is_dirty or first.packed_file or second.packed_file:
        return False
    get_path = getattr(images, 'path', image_absolute_path)
    first_path = get_path(first)
    second_path = get_path(second)
    if first_path and second_path:
        first_file, second_file = Path(first_path), Path(second_path)
        if first_file.is_file() and second_file.is_file():
            if os.path.normcase(str(first_file)) == os.path.normcase(str(second_file)):
                return True
            if first_file.stat().st_size != second_file.stat().st_size:
                return False
            digest = getattr(images, 'digest', file_content_digest)
            return digest(first_file) == digest(second_file)
    first_source = str(first.get("eiem_source", "") or first.get("eiem_target_path", "")).strip()
    second_source = str(second.get("eiem_source", "") or second.get("eiem_target_path", "")).strip()
    return bool(first_source and first_source.lower() == second_source.lower())


def canonical_texture_section(image, images_by_section):
    """Collapse import-only section suffixes while retaining distinct images."""
    get_path = getattr(images_by_section, 'path', image_absolute_path)
    path = get_path(image)
    identity = path or str(image.get("eiem_name", image.name))
    preferred = texture_section_base(identity)
    owner = images_by_section.get(preferred)
    if owner is None or owner is image:
        images_by_section[preferred] = image
        return preferred
    # Identical pixels do not identify an authored Texture: two imports can
    # use different logical templates or sampler settings for the same DDS.
    profile_keys = ("eiem_source", "eiem_target_path", "eiem_target_asset", "eiem_linear",
                    "eiem_mipmaps", "eiem_filter", "eiem_wrap", "eiem_aniso",
                    "eiem_mip_bias")
    same_profile = all(owner.get(key) == image.get(key) for key in profile_keys)
    owner_path = get_path(owner)
    if (same_profile and path and owner_path and
            Path(path).is_file() and Path(owner_path).is_file() and
            texture_images_equal(owner, image, images_by_section)):
        return preferred
    current = str(image.get("eiem_section", "")).strip()
    if current and images_by_section.get(current) in (None, image):
        return current
    return unique_texture_section(identity, images_by_section)


def texture_output_filename(image):
    """Keep the user's source stem; Texture section prefixes are not filenames."""
    path = image_absolute_path(image)
    source_name = Path(path).name if path else str(image.get("eiem_name", image.name))
    stem = Path(source_name).stem
    if not stem:
        raise ValueError("Texture image has no usable filename: " + image.name)
    return stem + ".png"


def native_texture_family(section):
    """Ignore package-local numeric IDs on an extracted game Texture section."""
    text = str(section).strip().lower()
    if not text.startswith("texturet_"):
        return ""
    return re.sub(r"_+\d+$", "", text)


def preview_material_images(material):
    """Read unambiguous image inputs of the active Principled preview."""
    tree = material.node_tree if material.use_nodes else None
    if tree is None:
        return {}
    output = tree.get_output_node('ALL')
    if output is None:
        return {}
    incoming = defaultdict(list)
    for link in tree.links:
        if link.is_valid and not link.is_muted:
            incoming[link.to_socket].append(link.from_node)
    surface = incoming[output.inputs['Surface']]
    if len(surface) != 1 or surface[0].type != 'BSDF_PRINCIPLED':
        return {}
    shader = surface[0]
    supported = {'REROUTE', 'MATH', 'SEPARATE_COLOR', 'COMBINE_COLOR', 'NORMAL_MAP'}
    result = {}
    for field, socket in (('_BaseMap', 'Base Color'), ('_BumpMap', 'Normal'),
                          ('_MetallicGlossMap', 'Metallic'), ('_EmissionMap', 'Emission Color')):
        pending = list(incoming[shader.inputs[socket]])
        visited, images, types = set(), set(), set()
        while pending:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)
            types.add(node.type)
            if node.type == 'TEX_IMAGE' and node.image:
                images.add(node.image)
            elif node.type in supported:
                pending.extend(parent for inp in node.inputs for parent in incoming[inp])
        if len(images) != 1 or types - supported - {'TEX_IMAGE'}:
            continue
        # Only a channel-packed image maps to Endfield's metallic/gloss slot.
        if field == '_MetallicGlossMap' and 'SEPARATE_COLOR' not in types:
            continue
        if field == '_BumpMap' and 'NORMAL_MAP' not in types:
            continue
        result['texture.' + field] = images.pop()
    return result


def resolve_material_texture(material, property_name, value, images_by_section,
                             original_bindings):
    """Resolve a Blender-facing image path to an exported Texture section."""
    value = str(value).strip()
    if value in images_by_section:
        section = canonical_texture_section(images_by_section[value], images_by_section)
        original_bindings[property_name] = section
        return section

    requested = Path(bpy.path.abspath(os.path.expandvars(value))).resolve()
    if not requested.is_file():
        raise ValueError(
            "%s %s texture path does not exist: %s" %
            (material.name, property_name, requested))

    requested_key = os.path.normcase(str(requested))
    get_path = getattr(images_by_section, 'path', image_absolute_path)
    for section, image in list(images_by_section.items()):
        existing = get_path(image)
        if existing and os.path.normcase(existing) == requested_key:
            section = canonical_texture_section(image, images_by_section)
            original_bindings[property_name] = section
            return section

    # Image datablocks carry package ownership metadata; Blender's global
    # filepath cache must not alias an image imported for another Mod.
    image = bpy.data.images.load(str(requested), check_existing=False)
    existing_section = image.get("eiem_section", "")
    if existing_section and existing_section in images_by_section:
        section = canonical_texture_section(image, images_by_section)
        original_bindings[property_name] = section
        return section

    section = unique_texture_section(requested, images_by_section)
    template = images_by_section.get(original_bindings.get(property_name, ""))
    defaults = {
        "eiem_mipmaps": "true",
        "eiem_filter": "1", "eiem_wrap": "0", "eiem_aniso": "1",
        "eiem_mip_bias": "0",
    }
    image["eiem_section"] = section
    image["eiem_relative_path"] = "textures/%s.png" % section
    image["eiem_source"] = ""
    image["eiem_name"] = requested.stem
    image["eiem_target_path"] = ""
    image["eiem_target_asset"] = ""
    if template and "eiem_linear" in template:
        image["eiem_linear"] = template["eiem_linear"]
    for key, default in defaults.items():
        image[key] = template.get(key, default) if template else default
    images_by_section[section] = image
    original_bindings[property_name] = section
    return section


def _validated_mod_folder_name(value):
    """Validate the user-facing Mod folder name before joining it to a root."""
    name = str(value or "").strip()
    if not name:
        raise ValueError("EFF export validation failed")
    if name in {".", ".."} or any(ord(char) < 32 for char in name):
        raise ValueError("EFF export validation failed")
    if any(char in name for char in '<>:"/\\|?*') or name.rstrip(" .") != name:
        raise ValueError("EFF export validation failed")
    return name


def default_export_mod_name(context=None):
    """A useful folder name without requiring an extra text-entry step."""
    context = context or bpy.context
    saved = str(bpy.data.filepath or '')
    root = effect_editor.root_of(getattr(context, 'object', None))
    name = Path(saved).stem if saved else (root.name if root else 'EFF_Mod')
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .')
    if name.upper() in {'CON', 'PRN', 'AUX', 'NUL'} or re.fullmatch(r'(COM|LPT)[1-9]', name.upper()):
        name = 'EFF_' + name
    return name or 'EFF_Mod'


def selected_export_mod_directory(directory, *, selected_names=()):
    """Use an explicitly selected folder or the current Mod root."""
    selected = Path(directory).expanduser().resolve()
    # ExportHelper remembers its filename independently of the chosen folder.
    # Only a real file-browser selection can identify a child folder here.
    if len(selected_names) == 1:
        chosen = (selected / selected_names[0]).resolve()
        if chosen.parent == selected and chosen.is_dir():
            return chosen
    if (selected / 'mod.ini').is_file():
        return selected
    return None


def mod_export_directory(directory, filepath=None, mod_name=None, *, selected_names=()):
    """Resolve the package root from the export dialog.

    An explicitly selected folder or current Mod is the destination itself. Otherwise an explicit
    or generated name creates a child of the selected parent directory.
    The legacy filename fallback remains for callers omitting ``mod_name``.
    """
    raw_filepath = str(filepath or "").strip()
    selected = Path(
        directory or (os.path.dirname(raw_filepath) if raw_filepath else "")
        or os.getcwd()).expanduser().resolve()
    if mod_name is not None:
        existing = selected_export_mod_directory(selected, selected_names=selected_names)
        if existing:
            return existing
        return (selected / _validated_mod_folder_name(
            str(mod_name or '').strip() or default_export_mod_name())).resolve()
    if not raw_filepath:
        return selected
    candidate = Path(bpy.path.abspath(os.path.expandvars(raw_filepath))).expanduser().resolve()
    if candidate == selected:
        return selected
    if candidate.name and candidate.parent == selected:
        return candidate
    if not directory and candidate.name:
        return candidate
    return selected


def visible_eiem_resources(context=None):
    """Return EFF meshes visible in the current Blender view."""
    context = context or bpy.context
    return sorted([
        obj for obj in context.scene.objects
        if obj.type == "MESH"
        and obj.data.get("eiem_section")
        and obj.visible_get(view_layer=context.view_layer)
        and not obj.hide_viewport
        and not obj.hide_get(view_layer=context.view_layer)
    ], key=lambda obj: (
        str(obj.data.get("eiem_section", "")), obj.name))


def selected_eiem_resources(context=None,allow_empty=False):
    context = context or bpy.context
    selected_objects = list(context.selected_objects)
    meshes = sorted(
        (obj for obj in selected_objects
         if obj.type == "MESH" and obj.data.get("eiem_section")
         and effect_editor.root_of(obj) is None),
        key=lambda obj: str(obj.data.get("eiem_section", "")),
    )
    armatures = sorted(
        (obj for obj in selected_objects
         if obj.type == "ARMATURE" and obj.get("eiem_section")),
        key=lambda obj: str(obj.get("eiem_section", "")),
    )
    if not meshes and not allow_empty:
        raise ValueError("No EFF mesh objects selected")
    return meshes, armatures


def selected_export_resources(context=None, *, partial=False):
    context=context or bpy.context
    meshes,rigs=selected_eiem_resources(context,allow_empty=True)
    effects=effect_editor.export_selections(context.selected_objects,meshes,sys.modules[__name__])
    physics = selected_eiem_physics(context)
    if not meshes:
        if physics and not partial:
            raise ValueError('Format 3 完整导出需要选择目标 EFF Mesh。')
        if effects or physics:
            return meshes, rigs, effects, physics
        raise ValueError('请选择要导出的 EFF Mesh。')
    return meshes, rigs, effects, physics


def selected_eiem_physics(context=None):
    context = context or bpy.context
    selected_objects = set(context.selected_objects)
    selected_rigs = {obj for obj in selected_objects if obj.type == 'ARMATURE'}
    return sorted(
        (obj for obj in bpy.data.objects
         if obj.eiem_physics.kind == "GROUP" and
         (obj in selected_objects or obj.eiem_physics.rig in selected_rigs)),
        key=lambda obj: str(obj.eiem_physics.identity),
    )


def material_override_payload(material, images_by_section, force=False):
    """Return the minimal clone payload and the Texture sections it needs."""
    source = str(material.get("eiem_source", "")).strip()
    if not source:
        raise ValueError("Material %s has no source game material" % material.name)

    has_baseline = "eiem_baseline_json" in material
    baseline = parse_json_property(material, "eiem_baseline_json", {})
    source_snapshot = any(
        key.startswith(("float.", "value4.", "color.", "int.", "keyword."))
        for key in baseline
    )
    texture_bindings = parse_json_property(
        material, "eiem_texture_sections_json", {})
    reserved = {
        "eiem_section", "eiem_source", "eiem_shader", "eiem_format",
        "eiem_version", "eiem_name", "eiem_target_path", "eiem_target_asset",
        "eiem_texture_sections_json", "eiem_baseline_json",
        "eiem_material_file", "eiem_author_package", "eiem_native_id",
        "eiem_renderQueue",
    }
    overrides = []
    referenced_images = set()
    preview_images = preview_material_images(material)
    for key, raw_value in material.items():
        if not key.startswith("eiem_") or key in reserved or key.startswith('eiem_editor_'):
            continue
        property_name = key[5:]
        value = str(raw_value)
        if property_name == "render_queue" and value.strip() != "-1":
            value = str(material_editor.features.actual_render_queue(material, baseline))
        if property_name.startswith("texture."):
            if not value.strip():
                continue  # An empty authored slot inherits the source value.
            original = str(baseline.get(property_name, "") if has_baseline else
                           texture_bindings.get(property_name, ""))
            # Capture the baseline owner before canonicalization adds an alias
            # for a legacy section such as TextureTextureBody -> TextureBody.
            # A missing owner means the local file is an authored override,
            # even when its preferred section spelling equals the old string.
            original_image = images_by_section.get(original)
            current_image = original_image
            changed = False
            if value != original or not native_export._is_logical_resource_path(value.replace('\\', '/')):
                value = resolve_material_texture(material, property_name, value,
                                                 images_by_section, texture_bindings)
                current_image = images_by_section[value]
                original_family = native_texture_family(original)
                import_alias = (original_family and original_family == native_texture_family(value)) or (
                    original.casefold().startswith(value.casefold()) and original[len(value):].isdigit())
                changed = (current_image.is_dirty or not source_snapshot or
                           (value != original and (not texture_images_equal(current_image, original_image, images_by_section)
                            if original_image is not None else not import_alias)))
            preview = preview_images.get(property_name)
            if (not changed and preview is not None and preview != current_image
                    and not texture_images_equal(preview, current_image, images_by_section)
                    and not (original and not preview.is_dirty and any(
                        str(preview.get(k, '')).replace('\\', '/').casefold() == original.casefold()
                        for k in ('eiem_source', 'eiem_target_path')))):
                value = canonical_texture_section(preview, images_by_section)
                images_by_section[value] = preview
                changed = True
            if changed:
                referenced_images.add(value)
        else:
            # Version 0.3.x scenes do not carry a baseline. Preserve their
            # authored scalar/vector edits once, while still omitting original
            # Texture files whose section identity did not change.
            changed = (not has_baseline or
                       value != str(baseline.get(property_name, "")))
        if changed:
            overrides.append((property_name, value))

    bindings_json = json.dumps(texture_bindings, sort_keys=True, separators=(",", ":"))
    if material.get("eiem_texture_sections_json") != bindings_json:
        material["eiem_texture_sections_json"] = bindings_json
    source_changed = has_baseline and source != str(baseline.get("source", source))
    if not force and not source_changed and not overrides:
        return None, set()
    surface_keys = {"float._SurfaceType", "float._EnableAlphaTest", "keyword._ALPHATEST_ON"}
    surface_changed = any(key in surface_keys for key, _value in overrides)
    if surface_changed:
        inferred_queue = str(material_editor.features.actual_render_queue(material, baseline))
        replaced_sentinel = False
        for idx, (k, v) in enumerate(overrides):
            if k == "render_queue" and v.strip() == "-1":
                overrides[idx] = ("render_queue", inferred_queue)
                replaced_sentinel = True
        if not replaced_sentinel and not any(key == "render_queue" for key, _value in overrides):
            overrides.append(("render_queue", inferred_queue))
    elif not has_baseline and not any(key == "render_queue" for key, _value in overrides):
        overrides.append(("render_queue",
                          str(material_editor.features.actual_render_queue(material, baseline))))

    values = [
        "format=EFFMAT",
        "version=1",
        "overrides=true",
        "source=" + source,
        "name=" + str(material.get("eiem_name", material.name)),
    ]
    shader = str(material.get("eiem_shader", "")).strip()
    if shader:
        values.append("shader=" + shader)
    values.extend("%s=%s" % item for item in overrides)
    if material.get('eff_material_import'):
        values.append(format_io.material_import_line(material['eff_material_import']))
    return values, referenced_images


def unique_export_section(requested, used, prefix):
    name = re.sub(r"[^a-zA-Z0-9_]", "_", str(requested))
    if not name.lower().startswith(prefix.lower()):
        name = prefix + name
    name = name[:70] or prefix
    candidate, index = name, 2
    while candidate.lower() in used:
        candidate = name + "_" + str(index)
        index += 1
    used.add(candidate.lower())
    return candidate


def export_control_dependencies(scene, meshes, armatures, effects, animation, include_switches, partial,
                                *, animation_ids=None):
    effects = list(effects or ())
    if not include_switches or (partial and not effects and animation is None):
        return effects, ()
    roots = set(effect_editor.export_roots(effects))
    scope_meshes, scope_rigs = list(meshes or ()), list(armatures or ())
    if animation:
        scope_rigs.append(animation.target.find_armature())
        scope_meshes.extend(animation.source_meshes)
    groups = shortcut_ui.select_groups(scene, scope_meshes, scope_rigs, roots, animation_ids=animation_ids)
    if animation_ids is None:
        effects.extend(root for root in shortcut_ui.referenced_effects(scene, groups) if root not in roots)
    return effect_editor.export_selections(effects), groups


def export_package(root, mesh_objects=None, armatures=None, physics_objects=None,
                   lod_levels=None, include_switches=True, source_baseline='', effect_roots=None,
                   animation_mod=None, mesh_plan=None, active_groups=None, partial=False,
                   animation_ids=None):
    """Publish a complete candidate, optionally updating only selected resources."""
    if mesh_objects is None:
        selected = selected_export_resources(partial=True) if partial else selected_export_resources()
        mesh_objects, selected_armatures, selected_effects, selected_physics = selected
        if effect_roots is None:
            effect_roots = selected_effects
        if armatures is None:
            armatures = selected_armatures
        if physics_objects is None:
            physics_objects = selected_physics
    if active_groups is None:
        effect_roots, active_groups = export_control_dependencies(
            bpy.context.scene, mesh_objects, armatures, effect_roots, animation_mod,
            include_switches, partial, animation_ids=animation_ids)
    if not mesh_objects and animation_mod is None and not (partial and physics_objects):
        if physics_objects:
            raise ValueError('Format 3 Physics 导出需要至少一个 EFF Mesh。')
        if not effect_roots:
            raise ValueError('请选择要导出的 EFF Mesh 或特效。')
        if bpy.context.mode != 'OBJECT':
            raise ValueError('请回到物体模式后导出')
        return effect_editor.ExportBatch(effect_roots, root, include_switches, active_groups,
                                         partial=partial, animation_ids=animation_ids).run()
    if not source_baseline:
        source_baseline = getattr(bpy.context.scene, 'eiem_source_baseline', '')
    if bpy.context.mode != 'OBJECT':
        raise ValueError('请回到物体模式后导出')
    # Consume user edits before looking up the snapshot cache. Updates produced
    # by triangulation/tangent evaluation are consumed while suppressed so they
    # do not turn an unchanged second export into a false miss.
    bpy.context.view_layer.update()
    global _EXPORT_IN_PROGRESS, _EXPORT_SKELETON_TOKENS
    previous_export = _EXPORT_IN_PROGRESS
    previous_tokens = _EXPORT_SKELETON_TOKENS
    # All Mesh snapshots in this synchronous export see the same rest rig.
    # Recheck it on the next export, including direct bone-property edits.
    _EXPORT_SKELETON_TOKENS = {}
    _EXPORT_IN_PROGRESS = True
    try:
        result = native_export.export_native_package(
            sys.modules[__name__], root, list(mesh_objects or []),
            armatures=list(armatures or []), physics_objects=list(physics_objects or []),
            lod_levels=lod_levels,
            include_switches=include_switches, source_baseline=source_baseline,
            effect_roots=effect_roots, animation_mod=animation_mod, active_groups=active_groups,
            mesh_plan=mesh_plan, partial=partial, animation_ids=animation_ids)
        costs=result.get('exportCostsMs',{})
        detail=result.get('exportDetailMs',{})
        print('[EFF] Format 3 导出：总计 %.2fs / Blender 作者阶段 %.2fs / Format 3 生成与校验 %.2fs / 发布 %.2fs；网格缓存 %d 命中 / %d 重建'%(
            result.get('exportSeconds',0),costs.get('author',0)/1000,
            costs.get('format3',0)/1000,costs.get('publish',0)/1000,
            result.get('meshSnapshotHits',0),result.get('meshSnapshotMisses',0)))
        print('[EFF] Blender 阶段细分：网格快照 %.2fs / 材质与贴图收集 %.2fs / 网格编码 %.2fs / 特效收集 %.2fs / 写作者目录 %.2fs / 特效作者数据 %.2fs'%(
            detail.get('meshSnapshot',0)/1000,detail.get('materialTexture',0)/1000,
            detail.get('meshEncoding',0)/1000,detail.get('effect',0)/1000,
            detail.get('writeAuthor',0)/1000,detail.get('effectAuthor',0)/1000))
        print('[EFF] 原生 writer：%s' % result.get('format3Writer','未提供'))
        return result
    finally:
        try:
            bpy.context.view_layer.update()
        finally:
            _EXPORT_IN_PROGRESS = previous_export
            _EXPORT_SKELETON_TOKENS = previous_tokens


def export_visible_package(root, context=None):
    """Export the current visible EFF mesh view as one complete Format 3 Mod."""
    meshes = visible_eiem_resources(context)
    if not meshes:
        raise ValueError('No visible EFF mesh objects found')
    return export_package(root, meshes, [], [], include_switches=False)


EFF_INTERNAL_MATERIAL_PROPERTIES = {
    "eiem_baseline_json",
    "eiem_texture_sections_json",
    "eiem_material_file",
}


def eiem_id_property_path(key):
    escaped = str(key).replace("\\", "\\\\").replace('"', '\\"')
    return '["%s"]' % escaped


def draw_eiem_property(layout, owner, key, label, factor=0.24):
    """Draw one editable ID property with a consistently left-aligned label."""
    if owner is None or key not in owner:
        return False
    row = layout.row(align=True)
    split = row.split(factor=factor, align=True)
    label_column = split.column(align=True)
    label_column.alignment = "LEFT"
    label_column.label(text=label)
    value_column = split.column(align=True)
    value_column.prop(owner, eiem_id_property_path(key), text="")
    return True


def draw_eiem_rna_property(layout, owner, key, label, factor=0.24):
    row = layout.row(align=True)
    split = row.split(factor=factor, align=True)
    label_column = split.column(align=True)
    label_column.alignment = "LEFT"
    label_column.label(text=label)
    value_column = split.column(align=True)
    value_column.prop(owner, key, text="")


class EFF_OT_import_material(ImportHelper, bpy.types.Operator):
    bl_idname = "eiem.import_material"
    bl_label = '导入 EFF 材质'
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: StringProperty(default="*.mat;*.effres", options={"HIDDEN"})

    def execute(self, context):
        try:
            material = import_material_file(self.filepath, context.object)
            self.report({"INFO"}, "已载入材质：" + material.name)
            return {"FINISHED"}
        except (ValueError, OSError, RuntimeError, configparser.Error) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_PT_material_properties(bpy.types.Panel):
    bl_label = 'EFF 材质'
    bl_idname = "MATERIAL_PT_eiem_properties"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return obj is not None and obj.type == "MESH"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        material = context.material
        if material is None or not getattr(material, 'eff_effect_author', None):
            layout.operator("eiem.import_material", icon="IMPORT")
        if material is None or not material.get("eiem_section"):
            layout.label(text="导入后分配到当前材质槽，不覆盖原材质数据块")
            return
        material_editor.draw(layout, material)


class EFF_PG_shape_control(bpy.types.PropertyGroup):
    shape: StringProperty(name="形态键")
    enabled: BoolProperty(name='启用游戏内控制', default=True)
    automatic: BoolProperty(name='使用 Blender 当前权重', default=False)
    identity: StringProperty(options={"HIDDEN"})
    variable: StringProperty(options={"HIDDEN"})
    label: StringProperty(name='显示名称')
    default: FloatProperty(name="默认值", default=0.0)
    minimum: FloatProperty(name="最小值", default=0.0)
    maximum: FloatProperty(name="最大值", default=1.0)
    hotkey_increase: StringProperty(
        name='增大按键', default="",
        description="按住时以设定速度向形态键最大值移动；留空则不生成该按键")
    hotkey_decrease: StringProperty(
        name='减小按键', default="",
        description="按住时以设定速度向形态键最小值移动；留空则不生成该按键")
    hotkey_speed: FloatProperty(
        name="变化速度/秒", default=1.0, min=0.001,
        description="形态键实际权重每秒向按键指定的目标变化多少")


class EFF_PG_material_switch_option(bpy.types.PropertyGroup):
    material: PointerProperty(name="材质", type=bpy.types.Material)


class EFF_PG_material_switch(bpy.types.PropertyGroup):
    identity: StringProperty(options={"HIDDEN"})
    label: StringProperty(name="材质方案")
    key: StringProperty(options={"HIDDEN"})
    slot_index: IntProperty(name="材质槽", default=0, min=0)
    default_option: IntProperty(name="默认项", default=0, min=0)
    options: CollectionProperty(type=EFF_PG_material_switch_option)


class EFF_OT_shape_control(bpy.types.Operator):
    bl_idname = "eiem.shape_control"
    bl_label = "接管当前形态键"
    bl_options = {"REGISTER", "UNDO"}
    remove_index: IntProperty(default=-1, options={"HIDDEN"})
    sync: BoolProperty(default=False, options={"HIDDEN"})

    def execute(self, context):
        obj = context.object
        try:
            if self.sync:
                sync_new_shape_controls(obj)
            elif self.remove_index >= 0:
                obj.data.eiem_shape_controls.remove(self.remove_index)
            else:
                key = obj.active_shape_key
                add_shape_control(obj, key.name if key else "")
        except (ValueError, AttributeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class EFF_OT_shape_key_record(bpy.types.Operator):
    bl_idname = "eiem.shape_key_record"
    bl_label = "录制形态键按键"
    bl_description = "为增大或减小动作录制键盘/鼠标输入；也可手动输入手柄键名；Esc 取消"
    bl_options = {"REGISTER", "UNDO"}
    control_index: IntProperty(options={"HIDDEN"})
    direction: StringProperty(options={"HIDDEN"})
    clear: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    manual: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    key: StringProperty(name="输入名称", description="例如 Ctrl+MOUSE4、WHEELUP、PAD_LB、JOY_BUTTON1")

    @classmethod
    def poll(cls, context):
        obj = context.object
        return bool(obj and obj.type == "MESH"
                    and hasattr(obj.data, "eiem_shape_controls"))

    def _status(self, context, text=None):
        workspace = getattr(context, "workspace", None)
        if workspace and hasattr(workspace, "status_text_set"):
            workspace.status_text_set(text=text)

    def _control(self, context):
        controls = context.object.data.eiem_shape_controls
        if not 0 <= self.control_index < len(controls):
            raise ValueError("形态键控制已改变，请重新操作")
        if self.direction not in {"INCREASE", "DECREASE"}:
            raise ValueError("形态键按键方向无效")
        return controls[self.control_index]

    def invoke(self, context, event):
        if self.clear:
            return self.execute(context)
        try:
            control = self._control(context)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        if self.manual:
            attribute = "hotkey_increase" if self.direction == "INCREASE" else "hotkey_decrease"
            self.key = getattr(control, attribute, "")
            return context.window_manager.invoke_props_dialog(self)
        self._object = context.object
        direction = '增大' if self.direction == "INCREASE" else '减小'
        self._status(context, "录制形态键%s按键：请按一个键或组合键；Esc 取消" % direction)
        context.window_manager.modal_handler_add(self)
        self.report({'INFO'}, "请按下用于%s %s 的游戏快捷键；Esc 取消" %
                    (direction, control.shape))
        return {'RUNNING_MODAL'}

    def draw(self, context):
        self.layout.prop(self, "key")

    def modal(self, context, event):
        kind, key = classify_switch_key_event(event)
        if kind == "CANCEL":
            self._status(context)
            return {'CANCELLED'}
        if kind == "WAIT":
            return {'RUNNING_MODAL'}
        try:
            if kind != "KEY":
                raise ValueError("该输入不能录制，请使用键名手动设置")
            if context.object != self._object:
                raise ValueError("当前网格已改变，请重新录制")
            control = self._control(context)
            set_shape_control_hotkey(
                context.object, control, key, self.direction, context.scene)
        except ValueError as error:
            self._status(context, "无法录制：%s；请按其他键，Esc 取消" % error)
            self.report({'WARNING'}, str(error))
            return {'RUNNING_MODAL'}
        self._status(context)
        self.report({'INFO'}, "%s → %s（%s）" % (
            key, control.shape,
            '增大' if self.direction == "INCREASE" else '减小'))
        return {'FINISHED'}

    def execute(self, context):
        try:
            control = self._control(context)
            value = "" if self.clear else self.key
            set_shape_control_hotkey(
                context.object, control, value, self.direction, context.scene)
            return {'FINISHED'}
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}

    def cancel(self, context):
        self._status(context)


def draw_shape_hotkey_rows(layout, control, index):
    """Draw directional hold-key controls for a Shape Key control entry."""
    for direction, attribute, label, icon in (
            ("INCREASE", "hotkey_increase", "增大到最大值", "TRIA_UP"),
            ("DECREASE", "hotkey_decrease", "减小到最小值", "TRIA_DOWN")):
        row = layout.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        key_value = getattr(control, attribute) or "未设置"
        row.label(text="%s：%s" % (label, key_value), icon=icon)
        op = row.operator("eiem.shape_key_record", text='录制', icon="REC")
        op.control_index, op.direction = index, direction
        op.clear, op.manual = False, False
        manual_op = row.operator("eiem.shape_key_record", text="", icon="GREASEPENCIL")
        manual_op.control_index, manual_op.direction = index, direction
        manual_op.clear, manual_op.manual = False, True
        if getattr(control, attribute):
            clear_op = row.operator("eiem.shape_key_record", text='清除', icon="X")
            clear_op.control_index, clear_op.direction = index, direction
            clear_op.clear, clear_op.manual = True, False
    if control.hotkey_increase or control.hotkey_decrease:
        draw_eiem_rna_property(layout, control, "hotkey_speed",
                               "变化速度/秒", factor=0.32)
        layout.label(text="按住增大键移向最大值；按住减小键移向最小值")


class EFF_PT_shape_controls(bpy.types.Panel):
    bl_label = "EFF 形态键控制"
    bl_idname = "DATA_PT_eiem_shape_controls"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "data"

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return obj is not None and obj.type == "MESH" and bool(obj.data.get("eiem_section"))

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        obj = context.object
        layout.operator("eiem.shape_control", icon="ADD")
        layout.operator("eiem.shape_control", text="刷新新增形态键列表", icon="FILE_REFRESH").sync = True
        for index, control in enumerate(obj.data.eiem_shape_controls):
            box = layout.box()
            row = box.row(align=True)
            row.prop(control, "enabled")
            row.operator("eiem.shape_control", text="", icon="X").remove_index = index
            body = box.column()
            body.enabled = control.enabled
            if obj.data.shape_keys:
                body.prop_search(control, "shape", obj.data.shape_keys, "key_blocks", text="形态键")
            else:
                body.label(text="缺少形态键", icon="ERROR")
            body.prop(control, "automatic")
            key = obj.data.shape_keys.key_blocks.get(control.shape) if obj.data.shape_keys else None
            if control.automatic and key:
                draw_eiem_rna_property(body, key, "value", "默认值（当前权重）")
            for prop, label in (("label", "显示名称"), ("default", "默认值"),
                                ("minimum", "最小值"), ("maximum", "最大值")):
                if control.automatic and prop != "label":
                    continue
                draw_eiem_rna_property(body, control, prop, label)
            body.separator()
            body.label(text="独立按键控制", icon="EVENT_F")
            draw_shape_hotkey_rows(body, control, index)
        layout.label(text="新增形态键会自动导出为滑块；快捷键按需设置")


def remove_empty_vertex_groups(obj):
    """Remove only groups without a positive weight, preserving named weights.

    A group index lives on the Mesh, while group names live on its Object.
    Make shared geometry local before Blender remaps those indices. Export
    itself only compacts the output palette and never edits authoring data.
    """
    if obj.type != 'MESH' or obj.mode != 'OBJECT':
        raise ValueError('Clear empty vertex groups in Object Mode on a Mesh')
    if not obj.is_editable or not obj.data.is_editable:
        raise ValueError('Mesh must be editable to clear empty vertex groups')
    used = {member.group for vertex in obj.data.vertices
            for member in vertex.groups if member.weight > 0}
    empty = [group.name for group in obj.vertex_groups if group.index not in used]
    if not empty:
        return []
    if obj.data.users > 1:
        obj.data = obj.data.copy()
    for name in reversed(empty):
        obj.vertex_groups.remove(obj.vertex_groups[name])
    obj.data.update()
    _EXPORT_DIRTY_SERIAL[int(obj.as_pointer())] += 1
    _EXPORT_DIRTY_SERIAL[int(obj.data.as_pointer())] += 1
    return empty


class EFF_OT_remove_empty_vertex_groups(bpy.types.Operator):
    bl_idname = 'eiem.remove_empty_vertex_groups'
    bl_label = '清理空顶点组'
    bl_description = '清理所选网格中没有正权重的顶点组；保留所有正权重和未匹配顶点的权重'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(
            obj.type == 'MESH' and obj.is_editable and obj.data.is_editable
            for obj in context.selected_objects)

    def execute(self, context):
        count = 0
        for obj in context.selected_objects:
            if obj.type == 'MESH' and obj.is_editable and obj.data.is_editable:
                count += len(remove_empty_vertex_groups(obj))
        self.report({'INFO'}, '已清理 %d 个空顶点组' % count)
        return {'FINISHED'}


class EFF_OT_mesh_restore_source(bpy.types.Operator):
    bl_idname = "eiem.mesh_restore_source"
    bl_label = "恢复来源绑定"
    bl_description = "按物体保留的原 Renderer 来源恢复丢失的 Mesh 绑定，不改几何和控制"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return (context.mode == "OBJECT" and obj is not None and obj.type == "MESH"
                and not obj.data.get("eiem_section"))

    def execute(self, context):
        try:
            section = restore_mesh_source_binding(context.object, context.scene)
            self.report({'INFO'}, "已恢复来源绑定：" + section)
            return {'FINISHED'}
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_PT_mesh_properties(bpy.types.Panel):
    bl_label = 'EFF 网格'
    bl_idname = "DATA_PT_eiem_properties"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "data"

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return (obj is not None and obj.type == "MESH" and
                bool(obj.data.get("eiem_section") or obj.get("eiem_render_section")))

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        obj = context.object
        mesh = obj.data
        layout.operator('eiem.remove_empty_vertex_groups', icon='BRUSH_DATA')
        layout.prop(obj, "eiem_afterimage")
        layout.prop(obj, "eiem_material_scope")
        if not mesh.get("eiem_section"):
            layout.label(text="Mesh 数据块缺少来源绑定", icon="ERROR")
            layout.operator("eiem.mesh_restore_source", icon="FILE_REFRESH")

        # Logical paths and selectors are placed first because they are the
        # only identity fields an author is expected to inspect or change.
        draw_eiem_property(layout, obj, "eiem_render_asset", '命中 Mesh')
        draw_eiem_property(layout, mesh, "eiem_source", "源 Mesh 路径")
        draw_eiem_property(layout, mesh, "eiem_asset", 'Mesh 名称')

        box = layout.box()
        heading = box.row()
        heading.alignment = "LEFT"
        heading.label(text='资源信息')
        for owner, key, label in (
            (mesh, "eiem_section", "Mesh 资源段"),
            (obj, "eiem_prefab_path", "旧版 PFB 路径"),
            (obj, "eiem_prefab_section", "PFB 资源段"),
            (obj, "eiem_render_section", "Render 资源段"),
            (obj, "eiem_render_path", "旧版 Render 路径"),
            (obj, "eiem_skeleton", "骨架资源段"),
            (mesh, "eiem_coordinate_space", '坐标空间'),
            (mesh, "eiem_coordinate_space", "坐标空间"),
            (mesh, "eiem_target_path", "原 Mesh 路径"),
        ):
            draw_eiem_property(box, owner, key, label)


class EFF_PT_image_properties(bpy.types.Panel):
    bl_label = 'EFF 贴图'
    bl_idname = "IMAGE_PT_eiem_properties"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "EFF"

    @classmethod
    def poll(cls, context):
        image = getattr(getattr(context, "space_data", None), "image", None)
        return image is not None and bool(image.get("eiem_section"))

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        image = context.space_data.image
        draw_eiem_rna_property(layout, image, "filepath", "本地贴图路径")
        draw_eiem_property(layout, image, "eiem_source", "源贴图路径")
        draw_eiem_property(layout, image, "eiem_target_path", "原贴图路径")
        draw_eiem_property(layout, image, "eiem_target_asset", "原贴图名称")

        box = layout.box()
        heading = box.row()
        heading.alignment = "LEFT"
        heading.label(text='采样参数')
        for key, label in (
            ("eiem_linear", "Linear"),
            ("eiem_mipmaps", "Mipmaps"),
            ("eiem_filter", "Filter"),
            ("eiem_wrap", "Wrap"),
            ("eiem_aniso", "Aniso"),
            ("eiem_mip_bias", "Mip Bias"),
        ):
            draw_eiem_property(box, image, key, label)

        box = layout.box()
        heading = box.row()
        heading.alignment = "LEFT"
        heading.label(text='资源信息')
        for key, label in (
            ("eiem_section", "资源段"),
            ("eiem_name", "贴图名"),
            ("eiem_relative_path", "包内路径"),
        ):
            draw_eiem_property(box, image, key, label)


class EFF_OT_switch_create(bpy.types.Operator):
    bl_idname = "eiem.switch_create"
    bl_label = "新建切换组"
    bl_description = "先按下游戏快捷键录制按键，再确认组名并创建切换组；Esc 取消"
    bl_options = {"REGISTER", "UNDO"}
    group_name: StringProperty(name="组名", default="切换组")
    key: StringProperty(name="游戏快捷键", default="F6")
    include_meshes: BoolProperty(name="加入所选网格", default=True)
    object_names: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirm: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    manual: BoolProperty(
        name="手动输入键名",
        description="需要输入手柄等设备的 INI 键名（如 PAD_LB）时启用",
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )

    @staticmethod
    def selected_meshes(context):
        return [obj for obj in getattr(context, 'selected_objects', ())
                if obj.type == 'MESH' and effect_editor.root_of(obj) is None]

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    def _status(self, context, text=None):
        workspace = getattr(context, "workspace", None)
        if workspace and hasattr(workspace, "status_text_set"):
            workspace.status_text_set(text=text)

    def invoke(self, context, event):
        if not self.properties.is_property_set("object_names"):
            self.object_names = json.dumps(
                [obj.name for obj in self.selected_meshes(context)], ensure_ascii=False)
        if self.confirm:
            return context.window_manager.invoke_props_dialog(self)
        self._status(context, "新建切换组：请按一个键或组合键；Esc 取消")
        context.window_manager.modal_handler_add(self)
        self.report({'INFO'}, "请按下要用于新切换组的游戏快捷键；Esc 取消")
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        result, key = classify_switch_key_event(event)
        if result == "WAIT":
            return {'RUNNING_MODAL'}
        if result == "CANCEL":
            self._status(context)
            return {'CANCELLED'}
        if result != "KEY":
            self._status(context, "该输入不能录制；请按其他键，Esc 取消")
            self.report({'WARNING'}, "该输入不能录制，请按其他键")
            return {'RUNNING_MODAL'}
        self.key = key
        self._status(context)
        bpy.ops.eiem.switch_create(
            'INVOKE_DEFAULT',
            confirm=True,
            group_name=self.group_name,
            key=self.key,
            include_meshes=self.include_meshes,
            object_names=self.object_names,
        )
        return {'CANCELLED'}

    def cancel(self, context):
        self._status(context)

    def draw(self, context):
        self.layout.prop(self, "group_name")
        row = self.layout.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        if self.manual:
            row.prop(self, "key", text="游戏快捷键")
        else:
            row.label(text="游戏快捷键：" + (self.key or "未录制"), icon="EVENT_K")
        retry = row.operator("eiem.switch_create", text="重新录制", icon="REC")
        retry.confirm = False
        retry.group_name = self.group_name
        retry.include_meshes = self.include_meshes
        retry.object_names = self.object_names
        row.prop(self, "manual", text="", icon="GREASEPENCIL", toggle=True)
        if self.object_names and self.object_names != '[]':
            self.layout.prop(self, 'include_meshes')

    def execute(self, context):
        try:
            if not self.include_meshes:
                objects = []
            elif self.object_names:
                objects = [context.scene.objects.get(name) for name in json.loads(self.object_names)]
                if None in objects:
                    raise ValueError("部分所选网格已移出场景，请重新选择")
            else:
                objects = self.selected_meshes(context)
            create_switch_group(self.group_name, self.key, objects, context.scene)
            return {'FINISHED'}
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_switch_key_record(bpy.types.Operator):
    bl_idname = "eiem.switch_key_record"
    bl_label = '录制切换按键'
    bl_description = "录制键盘或鼠标输入；也可以输入手柄等设备的 INI 键名"
    bl_options = {"REGISTER", "UNDO"}
    manual: BoolProperty(default=False, options={"HIDDEN"})
    key: StringProperty(name="输入名称", description="例如 Ctrl+MOUSE4、WHEELUP、PAD_LB、JOY_BUTTON1")

    @classmethod
    def poll(cls, context):
        group = context.scene.eiem_switch_active
        return bool(group and group.get("eiem_switch_group"))

    def _status(self, context, text=None):
        workspace = getattr(context, "workspace", None)
        if workspace and hasattr(workspace, "status_text_set"):
            workspace.status_text_set(text=text)

    def invoke(self, context, event):
        self._target = context.scene.eiem_switch_active
        if self.manual:
            self.key = self._target.get("eiem_key", "")
            return context.window_manager.invoke_props_dialog(self)
        self._status(context, "录制切换按键：请按一个键或组合键；Esc 取消")
        context.window_manager.modal_handler_add(self)
        self.report({'INFO'}, "请按下要用于 %s 的游戏快捷键；Esc 取消" % self._target.name)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        self.layout.prop(self, "key")

    def execute(self, context):
        try:
            group = context.scene.eiem_switch_active
            if not group or not group.get("eiem_switch_group"):
                raise ValueError("切换组已删除")
            set_switch_group_key(group, self.key, context.scene)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}

    def modal(self, context, event):
        kind, key = classify_switch_key_event(event)
        if kind == "CANCEL":
            self._status(context)
            return {'CANCELLED'}
        if kind == "WAIT":
            return {'RUNNING_MODAL'}
        try:
            if kind != "KEY":
                raise ValueError("该输入不能录制，请使用键名手动设置")
            if not self._target or not self._target.get("eiem_switch_group"):
                raise ValueError('切换组已删除')
            set_switch_group_key(self._target, key, context.scene)
        except ValueError as error:
            self._status(context, "无法录制：%s；请按其他键，Esc 取消" % error)
            self.report({'WARNING'}, str(error))
            return {'RUNNING_MODAL'}
        self._status(context)
        self.report({'INFO'}, "%s → %s" % (key, self._target.name))
        return {'FINISHED'}

    def cancel(self, context):
        self._status(context)


_dragging_state_pointer = 0


class EFF_UL_switch_states(bpy.types.UIList):
    """Compact, ordered outfit-state list."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        if not item.get("eiem_switch_state"):
            layout.label(text=item.name, icon="COLLECTION_NEW")
            return
        row = layout.row(align=True)
        dragging = (item.as_pointer() == _dragging_state_pointer)
        drag_row = row.row(align=True)
        drag_row.operator_context = 'INVOKE_DEFAULT'
        drag = drag_row.operator(
            "eiem.switch_state_drag", text="", icon="GRIP",
            emboss=dragging, depress=dragging)
        drag.state_name = item.name
        default = row.operator(
            "eiem.switch_state", text="", icon=(
                "RADIOBUT_ON" if item.get("eiem_default") else "RADIOBUT_OFF"),
            emboss=False)
        default.action, default.state_name = "DEFAULT", item.name
        row.prop(item, "name", text="", emboss=False)
        members = switch_members(data)
        if members:
            row.label(text="%d/%d" % (len(switch_meshes(item)), len(members)))
            preview = row.operator("eiem.switch_state", text="", icon="HIDE_OFF",
                                   emboss=False)
            preview.action, preview.state_name = "PREVIEW", item.name


class EFF_OT_switch_state_drag(bpy.types.Operator):
    bl_idname = "eiem.switch_state_drag"
    bl_label = '拖动款式排序'
    bl_description = "点击后上下移动鼠标改变该快捷键的循环顺序；左键/回车放置，滚轮或方向键微调，右键/Esc 取消"
    bl_options = {"REGISTER", "UNDO", "BLOCKING"}
    state_name: StringProperty(options={"HIDDEN"})

    def _status(self, context, text=None):
        workspace = getattr(context, "workspace", None)
        if workspace and hasattr(workspace, "status_text_set"):
            workspace.status_text_set(text=text)

    def _cleanup(self, context):
        global _dragging_state_pointer
        _dragging_state_pointer = 0
        window = getattr(context, "window", None)
        if window and hasattr(window, "cursor_modal_restore"):
            window.cursor_modal_restore()
        self._status(context)
        if getattr(context, "area", None):
            context.area.tag_redraw()

    def invoke(self, context, event):
        global _dragging_state_pointer
        group = context.scene.eiem_switch_active
        states = switch_states(group) if group else []
        state = next((candidate for candidate in states
                      if candidate.name == self.state_name), None)
        if state is None:
            self.report({'ERROR'}, "款式不存在，请重新操作")
            return {'CANCELLED'}
        self._group = group
        self._state = state
        self._original = states
        self._group.eiem_switch_state_index = states.index(state)
        self._anchor_y = event.mouse_y
        # Blender buttons fire invoke on LEFTMOUSE RELEASE; support both click-move-click
        # and press-hold-release (when invoked via PRESS).
        self._drop_on_release = (event.type == "LEFTMOUSE" and event.value == "PRESS")
        sys_prefs = context.preferences.system
        pixel_size = float(getattr(sys_prefs, "pixel_size", 1.0))
        self._step = max(16, round(20 * float(sys_prefs.ui_scale) * pixel_size))
        _dragging_state_pointer = state.as_pointer()
        window = getattr(context, "window", None)
        if window and hasattr(window, "cursor_modal_set"):
            window.cursor_modal_set('MOVE_Y')
        self._status(
            context,
            "上下移动鼠标调整「%s」顺序；左键/回车放置，滚轮/方向键微调，右键/Esc 取消" % state.name)
        if getattr(context, "area", None):
            context.area.tag_redraw()
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type in {"ESC", "RIGHTMOUSE"} and event.value == "PRESS":
            try:
                set_switch_state_order(self._group, self._original)
                self._group.eiem_switch_state_index = self._original.index(
                    self._state)
            except (ReferenceError, ValueError):
                pass
            self._cleanup(context)
            return {'CANCELLED'}
        if self._drop_on_release:
            if event.type == "LEFTMOUSE" and event.value == "RELEASE":
                self._cleanup(context)
                return {'FINISHED'}
        else:
            if ((event.type == "LEFTMOUSE" and event.value == "PRESS")
                    or (event.type in {"RET", "NUMPAD_ENTER", "SPACE"} and event.value == "PRESS")):
                self._cleanup(context)
                return {'FINISHED'}
        try:
            states = switch_states(self._group)
            current = states.index(self._state)
            if event.type in {"WHEELUPMOUSE", "UP_ARROW"} and (
                    event.value == "PRESS" or event.type == "WHEELUPMOUSE"):
                if current > 0:
                    current = reorder_switch_state(self._group, self._state, current - 1)
                    self._anchor_y = event.mouse_y
                    self._group.eiem_switch_state_index = current
            elif event.type in {"WHEELDOWNMOUSE", "DOWN_ARROW"} and (
                    event.value == "PRESS" or event.type == "WHEELDOWNMOUSE"):
                if current < len(states) - 1:
                    current = reorder_switch_state(self._group, self._state, current + 1)
                    self._anchor_y = event.mouse_y
                    self._group.eiem_switch_state_index = current
            elif event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
                delta = event.mouse_y - self._anchor_y
                while delta >= self._step and current > 0:
                    current = reorder_switch_state(
                        self._group, self._state, current - 1)
                    self._anchor_y += self._step
                    delta = event.mouse_y - self._anchor_y
                while delta <= -self._step and current < len(states) - 1:
                    current = reorder_switch_state(
                        self._group, self._state, current + 1)
                    self._anchor_y -= self._step
                    delta = event.mouse_y - self._anchor_y
                self._group.eiem_switch_state_index = current
            else:
                return {'RUNNING_MODAL'}
        except (ReferenceError, ValueError) as error:
            self._cleanup(context)
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        if getattr(context, "area", None):
            context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        self._cleanup(context)


class EFF_OT_switch_member_add(bpy.types.Operator):
    bl_idname = "eiem.switch_member_add"
    bl_label = "加入当前组"
    bl_description = "将当前选中的 EFF Mesh 加入当前切换组，并放入当前款式"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        group = getattr(context.scene, "eiem_switch_active", None)
        return bool(group and group.get("eiem_switch_group") and
                    context.mode == "OBJECT" and context.selected_objects)

    def execute(self, context):
        group = context.scene.eiem_switch_active
        states = switch_states(group)
        try:
            active = states[max(0, min(group.eiem_switch_state_index,
                                      len(states) - 1))] if states else None
            added = add_switch_members(group, context.selected_objects,
                                       context.scene, active)
            self.report({"INFO"}, "已加入 %d 个 Mesh" % len(added))
            return {"FINISHED"}
        except ValueError as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_OT_switch_member_remove(bpy.types.Operator):
    bl_idname = "eiem.switch_member_remove"
    bl_label = "移出当前组"
    bl_description = "从当前切换组移出 Mesh，不删除 Blender 对象"
    bl_options = {"REGISTER", "UNDO"}
    object_name: StringProperty(options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        group = getattr(context.scene, "eiem_switch_active", None)
        return bool(group and group.get("eiem_switch_group"))

    def execute(self, context):
        group = context.scene.eiem_switch_active
        member = next((obj for obj in switch_members(group)
                       if obj.name == self.object_name), None)
        if member is None:
            self.report({"WARNING"}, "Mesh 不在当前组中")
            return {"CANCELLED"}
        try:
            remove_switch_members(group, [member], context.scene, context)
            self.report({"INFO"}, "已移出 %s" % member.name)
            return {"FINISHED"}
        except ValueError as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_OT_switch_member_remove_selected(bpy.types.Operator):
    bl_idname = "eiem.switch_member_remove_selected"
    bl_label = "移出所选 Mesh"
    bl_description = "从当前切换组移出当前选中的组内 Mesh"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        group = getattr(context.scene, "eiem_switch_active", None)
        return bool(group and group.get("eiem_switch_group") and
                    context.mode == "OBJECT" and context.selected_objects)

    def execute(self, context):
        group = context.scene.eiem_switch_active
        members = set(switch_members(group))
        selected = [obj for obj in context.selected_objects if obj in members]
        if not selected:
            self.report({"WARNING"}, "当前选中的 Mesh 不在当前组中")
            return {"CANCELLED"}
        try:
            remove_switch_members(group, selected, context.scene, context)
            self.report({"INFO"}, "已移出 %d 个 Mesh" % len(selected))
            return {"FINISHED"}
        except ValueError as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_OT_switch_state(bpy.types.Operator):
    bl_idname = "eiem.switch_state"
    bl_label = "编辑切换状态"
    bl_options = {"REGISTER", "UNDO"}
    action: StringProperty()
    state_name: StringProperty()

    @classmethod
    def description(cls, context, properties):
        return {
            "ADD": "新增款式状态",
            "REMOVE": "删除该款式状态",
            "REMOVE_ACTIVE": "删除当前选中的款式状态",
            "MOVE_UP": "上移当前款式（调整快捷键循环顺序）",
            "MOVE_DOWN": "下移当前款式（调整快捷键循环顺序）",
            "DEFAULT": "设为进入游戏时的默认款式",
            "CAPTURE": "记录当前组内网格显隐到该款式",
            "PREVIEW": "在视口中预览该款式的网格显隐",
            "SELECT_MEMBERS": "选中当前切换组内的所有网格",
            "DELETE_GROUP": "删除当前切换组（不删除网格对象）",
        }.get(getattr(properties, "action", ""), cls.bl_label)

    def execute(self, context):
        group = context.scene.eiem_switch_active
        if not group or not group.get("eiem_switch_group"):
            return {'CANCELLED'}
        try:
            if self.action == "DELETE_GROUP":
                delete_switch_group(group, context.scene, context)
                return {'FINISHED'}
            states = switch_states(group)
            if self.action == "REMOVE_ACTIVE" and states:
                index = max(0, min(group.eiem_switch_state_index,
                                   len(states) - 1))
                state = states[index]
            else:
                state = next((s for s in states
                              if s.name == self.state_name), None)
                if state is None and states and not self.state_name:
                    index = max(0, min(group.eiem_switch_state_index,
                                       len(states) - 1))
                    state = states[index]
            if self.action == "ADD":
                state = add_switch_state(group, '状态 %d' % (len(switch_states(group)) + 1))
                if switch_members(group):
                    capture_switch_state(group, state, context)
                group.eiem_switch_state_index = len(switch_states(group)) - 1
            elif self.action == "SELECT_MEMBERS":
                bpy.ops.object.select_all(action="DESELECT")
                for obj in switch_members(group):
                    if obj.name in context.view_layer.objects:
                        obj.select_set(True)
            elif state is None:
                raise ValueError("状态不存在，请重新选择")
            elif self.action == "DEFAULT":
                set_switch_default(group, state)
            elif self.action == "CAPTURE":
                capture_switch_state(group, state, context)
            elif self.action == "PREVIEW":
                preview_switch(group, state, context)
            elif self.action in {"MOVE_UP", "MOVE_DOWN"}:
                index = states.index(state)
                target = index - 1 if self.action == "MOVE_UP" else index + 1
                group.eiem_switch_state_index = reorder_switch_state(group, state, target)
            elif self.action in {"REMOVE", "REMOVE_ACTIVE"}:
                if len(switch_states(group)) <= 2:
                    raise ValueError('至少保留两个状态')
                if state.children:
                    raise ValueError("请先移出状态的子集合再删除状态")
                restore_switch_preview(switch_members(group), context)
                for obj in list(state.objects):
                    state.objects.unlink(obj)
                commands = context.scene.eiem_shortcut_commands
                for index in reversed(range(len(commands))):
                    if commands[index].state == state:
                        commands.remove(index)
                was_default = state.get("eiem_default")
                bpy.data.collections.remove(state)
                if was_default:
                    set_switch_default(group, switch_states(group)[0])
                group.eiem_switch_state_index = min(
                    group.eiem_switch_state_index,
                    len(switch_states(group)) - 1)
            return {'FINISHED'}
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_switch_restore(bpy.types.Operator):
    bl_idname = "eiem.switch_restore_preview"
    bl_label = "恢复预览前状态"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        restore_switch_preview(context=context)
        return {'FINISHED'}


class EFF_OT_material_switch_group(bpy.types.Operator):
    bl_idname = "eiem.material_switch_group"
    bl_label = "新增材质方案"
    bl_options = {"REGISTER", "UNDO"}
    remove_index: IntProperty(default=-1, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return bool(obj and obj.type == "MESH" and obj.get("eiem_section"))

    def execute(self, context):
        obj = context.object
        groups = obj.eiem_material_switches
        if self.remove_index >= 0:
            if self.remove_index < len(groups):
                groups.remove(self.remove_index)
            return {"FINISHED"}
        slot_index = int(obj.active_material_index)
        if not 0 <= slot_index < len(obj.material_slots):
            self.report({"ERROR"}, "请先为当前 Mesh 分配材质")
            return {"CANCELLED"}
        if any(group.slot_index == slot_index for group in groups):
            self.report({"ERROR"}, "该材质槽已经有材质方案")
            return {"CANCELLED"}
        material = obj.material_slots[slot_index].material
        if material is None or not material.get("eiem_section"):
            self.report({"ERROR"}, "当前材质不是已导入的 EFF 材质")
            return {"CANCELLED"}
        group = groups.add()
        group.identity = uuid.uuid4().hex[:16]
        group.label = obj.name + " 材质"
        group.slot_index = slot_index
        group.default_option = 0
        option = group.options.add()
        option.material = material
        return {"FINISHED"}


class EFF_OT_material_switch_option(bpy.types.Operator):
    bl_idname = "eiem.material_switch_option"
    bl_label = "材质选项"
    bl_options = {"REGISTER", "UNDO"}
    group_index: IntProperty(options={"HIDDEN"})
    option_index: IntProperty(default=-1, options={"HIDDEN"})
    set_default: BoolProperty(default=False, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return bool(obj and obj.type == "MESH" and hasattr(obj, "eiem_material_switches"))

    def execute(self, context):
        groups = context.object.eiem_material_switches
        if not 0 <= self.group_index < len(groups):
            return {"CANCELLED"}
        group = groups[self.group_index]
        if self.set_default:
            if 0 <= self.option_index < len(group.options):
                group.default_option = self.option_index
        elif self.option_index < 0:
            group.options.add()
        elif self.option_index < len(group.options):
            group.options.remove(self.option_index)
            group.default_option = max(0, min(group.default_option, len(group.options) - 1))
        return {"FINISHED"}


class EFF_PT_material_switches(bpy.types.Panel):
    bl_label = "EFF 材质方案"
    bl_idname = "OBJECT_PT_eiem_material_switches"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "object"

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        return bool(obj and obj.type == "MESH" and obj.get("eiem_section"))

    def draw(self, context):
        layout = self.layout
        obj = context.object
        layout.operator("eiem.material_switch_group", icon="ADD")
        for index, group in enumerate(obj.eiem_material_switches):
            box = layout.box()
            row = box.row(align=True)
            row.prop(group, "label", text="名称")
            remove = row.operator("eiem.material_switch_group", text="", icon="TRASH")
            remove.remove_index = index
            slot_name = (obj.material_slots[group.slot_index].name
                         if group.slot_index < len(obj.material_slots) else "缺失材质槽")
            box.label(text="目标槽：%s" % slot_name, icon="MATERIAL")
            for option_index, option in enumerate(group.options):
                row = box.row(align=True)
                default = row.operator("eiem.material_switch_option", text="", icon=(
                    "RADIOBUT_ON" if option_index == group.default_option else "RADIOBUT_OFF"),
                    emboss=False)
                default.group_index = index
                default.option_index = option_index
                default.set_default = True
                row.prop(option, "material", text="默认" if option_index == group.default_option else "材质")
                remove_option = row.operator("eiem.material_switch_option", text="", icon="X")
                remove_option.group_index = index
                remove_option.option_index = option_index
            add = box.operator("eiem.material_switch_option", text="添加材质", icon="ADD")
            add.group_index = index


def _export_shortcut(context):
    user_keyconfig = context.window_manager.keyconfigs.user
    keymap = user_keyconfig.keymaps.get('Object Mode') if user_keyconfig else None
    if keymap is None:
        return None, None
    shortcut = next((item for item in keymap.keymap_items
                     if item.idname == EFF_OT_export.bl_idname), None)
    return keymap, shortcut


class EFF_PT_switches(bpy.types.Panel):
    bl_label = '切换组'
    bl_idname = "VIEW3D_PT_eiem_switches"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "EFF"
    bl_order = -20
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        create = layout.row()
        create.operator_context = 'INVOKE_DEFAULT'
        create.operator("eiem.switch_create", icon="ADD")
        obj = getattr(context, "object", None)
        if obj is not None and obj.type == "MESH" and not obj.data.get("eiem_section"):
            layout.label(text=obj.name + " 缺少来源绑定", icon="ERROR")
            layout.operator("eiem.mesh_restore_source", icon="FILE_REFRESH")
        draw_eiem_rna_property(layout, context.scene, "eiem_switch_active", "当前组", factor=0.3)
        group = context.scene.eiem_switch_active
        if group and group.get("eiem_switch_group"):
            name_row = layout.row(align=True)
            draw_eiem_rna_property(name_row, group, "name", '组名', factor=0.3)
            op = name_row.operator("eiem.switch_state", text="删除当前组", icon="TRASH")
            op.action = "DELETE_GROUP"
            key_row = layout.row(align=True)
            key_row.operator("eiem.switch_key_record", text="游戏按键 · " + group.get("eiem_key", ""),
                             icon="EVENT_K")
            key_row.operator("eiem.switch_key_record", text="", icon="GREASEPENCIL").manual = True
            members = switch_members(group)
            row = layout.row(align=True)
            if members:
                row.operator("eiem.switch_state", text='选择组内网格').action = "SELECT_MEMBERS"
            row.operator("eiem.switch_member_add", text="\u52a0\u5165\u6240\u9009 Mesh", icon="ADD")
            row.operator("eiem.switch_member_remove_selected",
                         text="\u79fb\u51fa\u6240\u9009 Mesh", icon="REMOVE")
            header, member_box = layout.panel("eiem_outfit_members", default_closed=True)
            header.label(text="组内网格 (%d)" % len(members), icon="MESH_DATA")
            if member_box:
                for member in sorted(members,
                                     key=lambda item: item.name.casefold()):
                    member_row = member_box.row(align=True)
                    member_row.label(text=member.name, icon="MESH_DATA")
                    remove = member_row.operator(
                        "eiem.switch_member_remove", text="", icon="X")
                    remove.object_name = member.name
            states = switch_states(group)
            if states:
                active_index = max(
                    0, min(group.eiem_switch_state_index, len(states) - 1))
                row = layout.row()
                row.template_list(
                    "EFF_UL_switch_states", "", group, "children", group,
                    "eiem_switch_state_index", rows=max(3, min(7, len(states))))
                buttons = row.column(align=True)
                buttons.operator("eiem.switch_state", text="", icon="ADD").action = "ADD"
                buttons.operator(
                    "eiem.switch_state", text="", icon="REMOVE").action = "REMOVE_ACTIVE"
                if len(states) > 1:
                    buttons.separator()
                    up_col = buttons.column(align=True)
                    up_col.enabled = active_index > 0
                    up = up_col.operator("eiem.switch_state", text="", icon="TRIA_UP")
                    up.action, up.state_name = "MOVE_UP", states[active_index].name
                    down_col = buttons.column(align=True)
                    down_col.enabled = active_index < len(states) - 1
                    down = down_col.operator("eiem.switch_state", text="", icon="TRIA_DOWN")
                    down.action, down.state_name = "MOVE_DOWN", states[active_index].name
                layout.label(text="点击左侧手柄上下移动排序，或用右侧 ↑/↓ 调整循环顺序")
                current = states[active_index]
                if members:
                    row = layout.row(align=True)
                    op = row.operator("eiem.switch_state", text="记录网格显隐", icon="REC")
                    op.action, op.state_name = "CAPTURE", current.name
                    op = row.operator("eiem.switch_state", text="预览网格显隐", icon="HIDE_OFF")
                    op.action, op.state_name = "PREVIEW", current.name
            header, operations = layout.panel("eiem_switch_operations", default_closed=False)
            header.label(text="切换操作")
            if operations:
                shortcut_ui.draw_operations(operations, context, group)
        layout.operator("eiem.switch_restore_preview", icon="LOOP_BACK")


_PACKAGE_ENTRY_TYPES = {
    'MESH': ('网格', 'MESH_DATA'),
    'RIG': ('骨架', 'ARMATURE_DATA'),
    'TARGET': ('动画目标骨架', 'ARMATURE_DATA'),
    'EFFECT': ('特效', 'PARTICLES'),
    'PHYSICS': ('物理', 'PHYSICS'),
    'ANIMATION': ('动画', 'ACTION'),
}


def _package_entry_type(obj):
    if obj.eiem_physics.kind == 'GROUP' and not obj.eiem_physics.mesh_cloth:
        return 'PHYSICS'
    if effect_editor._selected_effect_root(obj) is not None:
        return 'EFFECT'
    if obj.type == 'MESH' and effect_editor.root_of(obj) is None and (
            obj.data.get('eiem_section') or obj.find_armature() is not None):
        return 'MESH'
    if obj.type == 'ARMATURE' and not obj.get('eiem_face_picker'):
        return 'RIG'
    return None


def _package_animation_choices(scene):
    clips = [clip for clip in shape_animation.all_groups(scene) if clip.enabled]
    counts = defaultdict(int)
    for clip in clips:
        counts[clip.label or clip.identity] += 1
    choices = {}
    for clip in clips:
        label = clip.label or clip.identity
        if counts[label] > 1:
            label += ' [' + clip.identity + ']'
        choices[label] = clip
    return choices


class EFF_PG_export_entry(bpy.types.PropertyGroup):
    kind: EnumProperty(items=[(kind, label, '') for kind, (label, _) in _PACKAGE_ENTRY_TYPES.items()])
    object: PointerProperty(type=bpy.types.Object)
    animation_id: StringProperty()


class EFF_UL_export_entries(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        kind, icon = _PACKAGE_ENTRY_TYPES[item.kind]
        obj = item.object
        name = item.name if item.kind == 'ANIMATION' else obj.name if obj else item.name
        row = layout.row(align=True)
        row.alert = item.kind != 'ANIMATION' and (obj is None or obj.name not in context.scene.objects)
        row.label(text=f'{kind} · {name}', icon=icon)


def add_animation_to_export_list(context, clip, *, include_targets=True):
    scene = context.scene
    entries = scene.eiem_export_entries
    if include_targets:
        targets = sorted(shape_animation.export_member_objects(scene, clip.identity),
                         key=lambda obj: obj.name.casefold())
        if not targets:
            raise ValueError('当前场景没有使用此动画的网格、骨架或特效')
        existing = {item.object for item in entries if item.object is not None}
        for obj in targets:
            kind = _package_entry_type(obj)
            if kind and obj not in existing:
                item = entries.add()
                item.kind, item.name, item.object = kind, obj.name, obj
    for index, item in enumerate(entries):
        if item.kind == 'ANIMATION' and item.animation_id == clip.identity:
            scene.eiem_export_entry_index = index
            return
    item = entries.add()
    item.kind, item.name, item.animation_id = 'ANIMATION', clip.label or clip.identity, clip.identity
    scene.eiem_export_entry_index = len(entries) - 1


def remove_animation_from_export_list(scene, identity):
    entries = scene.eiem_export_entries
    active = scene.eiem_export_entry_index
    removed = False
    for index in reversed(range(len(entries))):
        item = entries[index]
        if item.kind == 'ANIMATION' and item.animation_id == identity:
            entries.remove(index)
            active -= index < active
            removed = True
    if removed:
        scene.eiem_export_entry_index = max(0, min(active, len(entries) - 1))


class EFF_OT_export_list_edit(bpy.types.Operator):
    bl_idname = 'eiem.export_list_edit'
    bl_label = '编辑 Mod 包列表'
    bl_options = {'INTERNAL', 'UNDO'}

    action: EnumProperty(items=(
        ('SELECTED', '加入所选', ''),
        ('OBJECT', '添加对象', ''),
        ('ANIMATION', '添加动画', ''),
        ('TARGET', '设为动画目标', ''),
        ('REMOVE', '移除', ''),
    ), options={'SKIP_SAVE'})
    object_name: StringProperty(name='对象', options={'SKIP_SAVE'},
                                search=lambda self, context, query: [
                                    obj.name for obj in context.scene.objects
                                    if query.casefold() in obj.name.casefold() and _package_entry_type(obj)])
    animation: StringProperty(name='已启用的动画', options={'SKIP_SAVE'},
                              search=lambda self, context, query: [
                                  label for label in _package_animation_choices(context.scene)
                                  if query.casefold() in label.casefold()])

    def invoke(self, context, event):
        if self.action in {'OBJECT', 'ANIMATION'}:
            title = '添加对象' if self.action == 'OBJECT' else '添加动画'
            return context.window_manager.invoke_props_dialog(self, title=title)
        return self.execute(context)

    def draw(self, context):
        if self.action == 'OBJECT':
            self.layout.prop(self, 'object_name')
        else:
            self.layout.prop(self, 'animation')

    def execute(self, context):
        scene = context.scene
        entries = scene.eiem_export_entries
        if self.action == 'REMOVE':
            index = scene.eiem_export_entry_index
            if not 0 <= index < len(entries):
                return {'CANCELLED'}
            entries.remove(index)
            scene.eiem_export_entry_index = max(0, min(index, len(entries) - 1))
            return {'FINISHED'}
        if self.action == 'TARGET':
            index = scene.eiem_export_entry_index
            if not 0 <= index < len(entries) or entries[index].kind not in {'RIG', 'TARGET'}:
                return {'CANCELLED'}
            item = entries[index]
            if item.kind == 'TARGET':
                item.kind = 'RIG'
            elif (not item.object or item.object.type != 'ARMATURE' or not item.object.get('eiem_author_package')
                  or not any(is_source_bone(bone) for bone in item.object.data.bones)):
                self.report({'ERROR'}, '请选择从 EFF 导入的游戏骨架作为动画目标')
                return {'CANCELLED'}
            else:
                for previous in entries:
                    if previous.kind == 'TARGET':
                        previous.kind = 'RIG'
                item.kind = 'TARGET'
            return {'FINISHED'}
        if self.action == 'ANIMATION':
            clip = _package_animation_choices(scene).get(self.animation)
            if clip is None:
                self.report({'ERROR'}, '请选择已启用的动画')
                return {'CANCELLED'}
            add_animation_to_export_list(context, clip, include_targets=False)
            return {'FINISHED'}
        else:
            candidates = (context.selected_objects if self.action == 'SELECTED'
                          else [scene.objects.get(self.object_name)])
            existing = {item.object for item in entries if item.object is not None}
            added = False
            for obj in candidates:
                kind = _package_entry_type(obj) if obj and obj.name in scene.objects else None
                if kind and obj not in existing:
                    item = entries.add()
                    item.kind, item.name, item.object = kind, obj.name, obj
                    added = True
            if not added:
                self.report({'INFO'}, '没有新的网格、骨架、特效或物理组可加入')
                return {'CANCELLED'}
        scene.eiem_export_entry_index = len(entries) - 1
        return {'FINISHED'}


def _listed_export_resources(context, addon):
    scene = context.scene
    by_kind = {kind: [] for kind in _PACKAGE_ENTRY_TYPES}
    for item in scene.eiem_export_entries:
        if item.kind == 'ANIMATION':
            by_kind[item.kind].append(item.animation_id)
        else:
            expected = 'RIG' if item.kind == 'TARGET' else item.kind
            obj = item.object
            if obj is None or obj.name not in scene.objects or _package_entry_type(obj) != expected:
                raise ValueError(f'{item.name} 已删除或已改变资源类型，请从列表移除后重新添加')
            by_kind[item.kind].append(obj)
    meshes, rigs = by_kind['MESH'], by_kind['RIG']
    targets = by_kind['TARGET']
    effect_objects, physics = by_kind['EFFECT'], by_kind['PHYSICS']
    if not (meshes or rigs or targets or effect_objects):
        raise ValueError('请在「Mod 包详细」中加入网格、动画目标骨架或特效')
    scope = None
    if targets:
        if len(targets) != 1:
            raise ValueError('请在 Mod 包列表中保留一个动画目标骨架')
        companions = [obj.find_armature() for obj in meshes]
        selected_rigs = list(dict.fromkeys([*targets, *rigs, *(rig for rig in companions if rig)]))
        scope = eiem_animation_mod.selection(context, addon, selected=selected_rigs,
                                             active=targets[0], companions=meshes)
    elif not meshes and rigs:
        if len(rigs) > 1:
            raise ValueError('请选择列表中的游戏骨架并设为动画目标')
        scope = eiem_animation_mod.selection(context, addon, selected=rigs, companions=())
    elif missing := [obj.name for obj in meshes if not obj.data.get('eiem_section')]:
        raise ValueError('以下网格缺少 EFF 命中，作为追加模型时请设置动画目标骨架：' + '、'.join(missing))
    effects = effect_editor.export_selections(effect_objects)
    if physics and not (meshes or scope):
        raise ValueError('物理组需要同时加入其关联网格')
    return meshes, rigs, effects, physics, scope, frozenset(by_kind['ANIMATION'])


def _initialize_export_entries(scene, plan, stats, selected_objects):
    entries = scene.eiem_export_entries
    mesh_plan, _ = plan['mesh_plan']
    objects = [('MESH', obj) for obj in dict.fromkeys(
        mesh_export_template(view) for view in mesh_plan['objects'])]
    animation = plan['animation_mod']
    if animation:
        objects.append(('TARGET', animation.target.find_armature()))
    else:
        objects.extend(('RIG', rig) for rig in plan['armatures'])

    selected_emitters = {(effect_editor._selected_effect_root(obj),
                          obj.get('eff_effect_node') or obj.get('eff_effect_identity')): obj
                         for obj in selected_objects}
    for selection in plan['effect_roots']:
        if selection.emitters is None:
            objects.append(('EFFECT', selection.root))
        else:
            objects.extend(('EFFECT', selected_emitters[(selection.root, identity)])
                           for identity in selection.emitters)
    objects.extend(('PHYSICS', scene.objects.get(name))
                   for name in stats.get('authorPhysicsGroups', ()))
    for kind, obj in objects:
        if obj is not None and obj.name in scene.objects:
            item = entries.add()
            item.kind, item.name, item.object = kind, obj.name, obj
    for identity, label in stats.get('authorAnimations', {}).items():
        item = entries.add()
        item.kind, item.name, item.animation_id = 'ANIMATION', label, identity
    scene.eiem_export_entry_index = max(0, len(entries) - 1)


class EFF_PT_export(bpy.types.Panel):
    bl_label = '导出 Mod'
    bl_idname = 'VIEW3D_PT_eiem_export'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EFF'
    bl_order = -30

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.prop(scene, 'eiem_export_tab', expand=True)
        layout.operator_context = 'INVOKE_DEFAULT'
        if scene.eiem_export_tab == 'EXPORT':
            layout.operator('eiem.export_package', text='导出所选 Mod', icon='EXPORT').use_export_list = False
            row = layout.row()
            row.enabled = bool(scene.eiem_export_entries)
            row.operator('eiem.export_package', text='按列表导出', icon='EXPORT').use_export_list = True
            return
        row = layout.row()
        row.template_list('EFF_UL_export_entries', '', scene, 'eiem_export_entries',
                          scene, 'eiem_export_entry_index', rows=5)
        buttons = row.column(align=True)
        buttons.operator('eiem.export_list_edit', text='', icon='ADD').action = 'OBJECT'
        buttons.operator('eiem.export_list_edit', text='', icon='REMOVE').action = 'REMOVE'
        row = layout.row(align=True)
        row.operator('eiem.export_list_edit', text='加入所选', icon='RESTRICT_SELECT_OFF').action = 'SELECTED'
        row.operator('eiem.export_list_edit', text='添加动画', icon='ACTION').action = 'ANIMATION'
        if not scene.eiem_export_entries:
            layout.label(text='导出所选 Mod 后自动填充空列表')
        index = scene.eiem_export_entry_index
        if 0 <= index < len(scene.eiem_export_entries):
            kind = scene.eiem_export_entries[index].kind
            if kind in {'RIG', 'TARGET'}:
                label = '取消动画目标' if kind == 'TARGET' else '设为动画目标'
                layout.operator('eiem.export_list_edit', text=label, icon='ARMATURE_DATA').action = 'TARGET'
        layout.label(text='材质与贴图随引用资源导出')
        keymap, shortcut = _export_shortcut(context)
        if shortcut is not None:
            row = layout.row(align=True)
            row.context_pointer_set('keymap', keymap)
            row.label(text='导出快捷键')
            row.prop(shortcut, 'active', text='')
            row.prop(shortcut, 'type', text='', full_event=True)


def draw_update_status(layout):
    prefs = _addon_preferences(bpy.context)
    if prefs is not None:
        layout.prop(prefs, 'update_channel', text='更新来源')
    row = layout.row(align=True)
    row.enabled = (_update_state["status"] not in ('checking', 'downloading', 'prepared') and
                   _update_install_state.get('status') not in ('prepared', 'waitingForBlenderExit') and
                   _shared_tools_check_state['status'] != 'checking')
    row.operator("eiem.check_update", text="检查更新", icon="FILE_REFRESH")
    status = _update_state["status"]
    if status == "checking":
        layout.label(text="正在检查更新…")
    elif status == "latest":
        layout.label(text=_update_state.get('message') or "已是最新版本")
    elif status == "available":
        layout.label(text=_update_state.get('label') or "发现新版本 " + _update_state["tag"])
        row = layout.row(align=True)
        if (_update_state.get('channel') == 'MAIN' and
                _update_install_state.get('status') not in ('prepared', 'waitingForBlenderExit')):
            row.operator('eiem.install_update', text='下载并准备更新', icon='IMPORT')
        row.operator("eiem.open_update_release", text='查看更改', icon="URL")
    elif status == "ignored":
        layout.label(text="已忽略 " + _update_state["tag"])
        layout.operator("eiem.check_update", text="仍要查看此版本").force = True
    elif status == "error":
        layout.label(text="更新失败：" + _update_state["message"], icon="ERROR")
    elif status == 'unknown':
        layout.label(text=_update_state.get('message') or '无法确认更新版本，已停止自动更新', icon='ERROR')
    elif status == 'downloading':
        layout.label(text=_update_state.get('message') or '正在下载并校验更新包…')
    elif status == 'prepared' and not _update_install_state:
        layout.label(text='更新已校验，保存工程后关闭全部 Blender')
        layout.label(text='关闭后自动安装并备份，下次启动生效')
    draw_update_install_status(layout)
    draw_shared_tools_update_status(layout)


def draw_update_install_status(layout):
    state = _update_install_state
    if not state:
        return
    box = layout.box()
    status = state.get('status')
    icon = ('ERROR' if status in ('failed', 'unknown') else
            'TIME' if status in ('prepared', 'waitingForBlenderExit') else
            'CHECKMARK' if status == 'installed' else 'INFO')
    box.label(text=state.get('message', ''), icon=icon)
    if status == 'waitingForBlenderExit':
        pids = state.get('waitingPids', [])
        for start in range(0, len(pids), 8):
            box.label(text='仍在运行的 Blender PID：' + ', '.join(map(str, pids[start:start + 8])))
        if not pids:
            box.label(text='旧任务未记录 PID，或助手正在完成退出检查；详情见日志')
    if state.get('log'):
        box.label(text='日志：' + state['log'])
        box.operator('wm.path_open', text='打开更新日志目录', icon='FILE_FOLDER').filepath = str(Path(state['log']).parent)


def draw_shared_tools_update_status(layout, include_path=False):
    state = _shared_tools_check_state
    status = state['status']
    if status == 'checking':
        layout.label(text='正在检查共享工具更新…', icon='TIME')
    elif status == 'latest':
        label = '共享工具已是最新'
        if state.get('release'):
            label += '：' + state['release']
        layout.label(text=label, icon='CHECKMARK')
    elif status == 'available':
        label = '发现新的共享工具'
        if state.get('release'):
            label += '：' + state['release']
        layout.label(text=label, icon='IMPORT')
        layout.operator(EFF_OT_prepare_shared_tools.bl_idname,
                        text='下载并更新共享工具', icon='IMPORT')
    elif status == 'unconfigured':
        layout.label(text='尚未配置共享工具存储目录', icon='INFO')
        layout.operator(EFF_OT_choose_resource_root.bl_idname,
                        text='选择工具存储目录', icon='FILEBROWSER')
    elif status == 'unknown':
        layout.label(text='无法确认共享工具是否最新', icon='ERROR')
        layout.operator(EFF_OT_prepare_shared_tools.bl_idname,
                        text='重新检查并准备工具', icon='FILE_REFRESH')
    elif status == 'error':
        layout.label(text='共享工具检查失败：' + state.get('message', ''), icon='ERROR')
    elif status == 'ready':
        layout.label(text='共享工具已准备：' + state.get('release', ''), icon='CHECKMARK')
    elif status == 'idle':
        layout.label(text='共享工具更新状态尚未检查', icon='INFO')
    if include_path and state.get('path'):
        layout.label(text=state['path'], icon='FILE_FOLDER')


class EFF_PT_updates(bpy.types.Panel):
    bl_label = '工具与更新'
    bl_idname = "VIEW3D_PT_eiem_updates"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "EFF"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        draw_update_status(self.layout)


class EFF_PT_shared_tools(bpy.types.Panel):
    bl_label = '共享工具存储'
    bl_idname = 'VIEW3D_PT_eiem_shared_tools'
    bl_parent_id = EFF_PT_updates.bl_idname
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EFF'
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        root = shared_resources.resource_root()
        installed = shared_resources.find_native_tools()
        layout.label(text='三端共用的编译器与资源工具')
        layout.label(text=str(root) if root else '尚未选择存储目录', icon='FILE_FOLDER')
        row = layout.row(align=True)
        row.operator(EFF_OT_choose_resource_root.bl_idname, icon='FILEBROWSER')
        busy = bool((_shared_tools_worker and _shared_tools_worker.is_alive()) or
                    (_shared_tools_check_worker and _shared_tools_check_worker.is_alive()))
        prepare = row.operator(EFF_OT_prepare_shared_tools.bl_idname,
                               text='准备工具', icon='IMPORT')
        row.enabled = not busy
        if _shared_tools_state['status'] == 'downloading':
            layout.label(text='正在下载并校验共享工具…', icon='TIME')
        elif _shared_tools_state['status'] == 'error':
            layout.label(text=_shared_tools_state['message'], icon='ERROR')
        elif root and not installed:
            layout.label(text='此目录尚无可用工具，点击“准备工具”下载。')
        draw_shared_tools_update_status(layout, include_path=True)


def operator_lod_levels(operator, meshes):
    selected = [index for index, enabled in enumerate((
        operator.lod0, operator.lod1, operator.lod2,
        operator.lod3, operator.lod4)) if enabled]
    return lod_levels_for_export(meshes, selected, operator.lod_all)


def draw_lod_options(layout, operator):
    box = layout.box()
    box.prop(operator, "lod_all")
    row = box.row(align=True)
    row.enabled = not operator.lod_all
    for prop in ("lod0", "lod1", "lod2", "lod3", "lod4"):
        row.prop(operator, prop)


def _retarget_bone_choices(mapping, query, native):
    query = query.casefold()
    return [bone.name for bone in mapping.id_data.bones
            if query in bone.name.casefold() and is_source_bone(bone) == native
            and (not native or bone.get("eiem_path"))]


class EFF_PG_bone_retarget(bpy.types.PropertyGroup):
    source: StringProperty(name="游戏源骨", options=set(),
        search=lambda self, context, query: _retarget_bone_choices(self, query, True))
    target: StringProperty(name="新增目标骨", options=set(),
        search=lambda self, context, query: _retarget_bone_choices(self, query, False))


class EFF_OT_bone_retarget(bpy.types.Operator):
    bl_idname = "eiem.bone_retarget"
    bl_label = "编辑骨骼重定向"
    bl_options = {'INTERNAL', 'UNDO'}

    rig: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    index: IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        rig = bpy.data.armatures.get(self.rig)
        if rig is None or not rig.is_editable:
            return {'CANCELLED'}
        rows = rig.eiem_bone_retargets
        if self.index == -1:
            rows.add()
        elif 0 <= self.index < len(rows):
            rows.remove(self.index)
        else:
            return {'CANCELLED'}
        if context.area:
            context.area.tag_redraw()
        return {'FINISHED'}


def retarget_armature(context):
    if not getattr(context, 'active_object', None):
        return None
    try:
        rig = animation_io.target_armature(context).data
    except ValueError:
        return None
    if rig.eiem_bone_retargets or any(is_source_bone(bone) and bone.get('eiem_path')
                                     for bone in rig.bones):
        return rig
    return None


def draw_bone_retargets(layout, context):
    rig = retarget_armature(context)
    if rig is None:
        return
    header, body = layout.panel('eiem_bone_retargets', default_closed=True)
    header.label(text="骨骼重定向", icon='ARMATURE_DATA')
    if body is None:
        return
    body.enabled = rig.is_editable
    body.label(text=rig.name)
    for index, mapping in enumerate(rig.eiem_bone_retargets):
        row = body.row()
        fields = row.column(align=True)
        fields.prop(mapping, "source")
        fields.prop(mapping, "target")
        remove = row.operator("eiem.bone_retarget", text="", icon='REMOVE')
        remove.rig, remove.index = rig.name, index
    body.operator("eiem.bone_retarget", text="添加配对", icon='ADD').rig = rig.name


class EFF_OT_import_animation(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.import_animation'
    bl_label = '导入 EFF 动画到选中骨架'
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = '.eanim'
    filter_glob: StringProperty(default='*.eanim', options={'HIDDEN'})
    kind: EnumProperty(name='动画类型', default='ALL', items=(
        ('ALL', '全部', '所有兼容的动画与姿态'),
        ('EMOTION', '情绪姿态', '静态情绪基础姿态'),
        ('POSE', '局部姿态', '口型及局部表情'),
        ('ANIM', '动态片段', '随时间变化的骨骼动画')))
    name_filter: StringProperty(name='名称包含', description='留空导入全部；可填写 blink、happy 等筛选')
    preview: BoolProperty(name='预览首个动作', default=False,
                         description='启用后替换当前骨架正在使用的 Action；原 Action 仍保留')

    def draw(self, context):
        self.layout.prop(self, 'kind')
        self.layout.prop(self, 'name_filter')
        self.layout.prop(self, 'preview')

    def execute(self, context):
        try:
            rig = animation_io.target_armature(context)
            result = animation_io.import_animations(self.filepath, rig,
                unity_transform_matrix_to_blender_basis(), self.kind, self.name_filter, self.preview)
            self.report({'INFO'}, '导入 %d 个动作，复用 %d 个，补入 %d 条来源辅助骨骼' %
                        (result['created'], result['reused'], len(result['helpers'])))
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_import(ImportHelper, bpy.types.Operator):
    bl_idname = "eiem.import_package"
    bl_label = "Import EFF source package or Format 3 Mod"
    directory: StringProperty(subtype="DIR_PATH")
    filter_glob: StringProperty(default="mod.ini", options={"HIDDEN"})
    clean: BoolProperty(name="Clear EFF collection", default=False)
    include_physics: BoolProperty(name="导入物理骨骼与碰撞体", default=True,
                                 description="导入可用的物理数据；没有物理数据的来源包仍可导入模型")
    physics_file: StringProperty(name="物理源文件", subtype="FILE_PATH",
                                description="可选 components.json 或 .physics；留空使用包内声明")
    include_face: BoolProperty(name="导入角色表情与控制", default=True,
                               description="自动导入来源包中的 face/avatar.json 与原生表情预设并启用实时面部控制")
    face_avatar_file: StringProperty(name="表情 Avatar JSON", subtype="FILE_PATH",
                                     description="可选角色 SkeletalMorph Avatar JSON；留空自动读取包内 face/avatar.json")

    def draw(self, context):
        self.layout.prop(self, "clean")
        self.layout.prop(self, "include_physics")
        if self.include_physics:
            self.layout.prop(self, "physics_file")
        self.layout.prop(self, "include_face")
        if self.include_face:
            self.layout.prop(self, "face_avatar_file")

    def execute(self, context):
        try:
            root = self.directory or os.path.dirname(self.filepath)
            count = import_package(root, self.clean, self.include_physics, self.physics_file,
                                   self.include_face, self.face_avatar_file)
            self.report({'INFO'}, "Imported %d EFF mesh resource(s)" % count)
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error)); return {'CANCELLED'}


class EFF_OT_export(ExportHelper, bpy.types.Operator):
    bl_idname = "eiem.export_package"
    bl_label = "EFF: Export Selected Mod"
    filename_ext = ""
    directory: StringProperty(subtype="DIR_PATH")
    dirs: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    package_directory: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    animation_selection: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    partial: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    use_export_list: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    visibility_key: StringProperty(name='追加模型显隐键（可选）', default='',
        description='追加模型随动画播放显示。可选按键用于在播放时额外控制显隐')
    include_switches: BoolProperty(
        name='导出按键切换', default=True,
        description="导出款式切换及快捷键；取消后只导出默认款式，保留形态键与滑块控制")
    lod_all: BoolProperty(name='导出已发现的全部 LOD', default=True)
    lod0: BoolProperty(name="LOD0", default=True)
    lod1: BoolProperty(name="LOD1", default=False)
    lod2: BoolProperty(name="LOD2", default=False)
    lod3: BoolProperty(name="LOD3", default=False)
    lod4: BoolProperty(name="LOD4", default=False)

    def _lod_levels(self, meshes):
        return operator_lod_levels(self, meshes)

    def _selected_names(self):
        # Blender's `files` includes the filename field even without a
        # selection. `dirs` contains selected directories, or the current
        # absolute directory (which cannot resolve as its own child).
        return tuple(item.name for item in self.dirs)

    def _selection_plan(self, context):
        addon = sys.modules[__name__]
        animation = None
        animation_ids = None
        if self.use_export_list:
            meshes, rigs, effects, physics, scope, animation_ids = _listed_export_resources(context, addon)
        else:
            scope = eiem_animation_mod.selection(context, addon)
        if scope:
            target, meshes, source_meshes = scope
            if not self.use_export_list:
                rigs, physics = (), ()
                effects = effect_editor.export_selections(context.selected_objects)
            else:
                rigs = ()
            key = self.visibility_key.strip()
            animation = eiem_animation_mod.Export(
                target, validate_switch_key(key) if key else '',
                additive=bool(meshes), source_meshes=source_meshes)
            if shape_animation.EFF_OT_animation_preview._saved:
                raise ValueError('请停止 EFF 动画预览后导出')
        elif not self.use_export_list:
            selected = (selected_export_resources(context, partial=True) if self.partial
                        else selected_export_resources(context))
            meshes, rigs, effects, physics = selected
        levels = self._lod_levels([animation.target] if animation else meshes) if meshes or animation else ()
        mesh_plan = native_export.plan_meshes(
            addon, meshes, levels, self.include_switches, animation.target if animation else None)
        effects, groups = export_control_dependencies(
            context.scene, meshes, rigs, effects, animation, self.include_switches, self.partial,
            animation_ids=animation_ids)
        if self.partial:
            destination = Path(self.package_directory)
            _, known = export_review.read_update_target(
                addon, destination, animation, effects, bool(meshes), bool(physics))
            mesh_plan = export_review.limit_update_lods(addon, mesh_plan, known, animation, meshes)
        review = export_review.inspect(
            addon, context, set(rigs), effects, set(physics), animation,
            mesh_plan, groups, self.include_switches, partial=self.partial, animation_ids=animation_ids)
        return dict(mesh_objects=meshes, armatures=rigs, physics_objects=physics, lod_levels=levels,
                    include_switches=self.include_switches, source_baseline=context.scene.eiem_source_baseline,
                    effect_roots=effects, animation_mod=animation, mesh_plan=mesh_plan,
                    active_groups=groups, partial=self.partial, animation_ids=animation_ids), review

    def _prepare_dialog(self, context):
        try:
            if self.use_export_list:
                *_, scope, _ = _listed_export_resources(context, sys.modules[__name__])
            else:
                scope = eiem_animation_mod.selection(context, sys.modules[__name__])
                if not scope:
                    selected_export_resources(context)
            self.animation_selection = scope is not None
            return True
        except (ValueError, OSError, native_export.configparser.Error) as error:
            self.animation_selection = False
            self.report({'ERROR'}, str(error))
            return False

    def invoke(self, context, event):
        if self.partial:
            return context.window_manager.invoke_props_dialog(self, width=560, confirm_text='更新选中资源',
                                                              title='更新已导出的 Mod')
        # A normal picker must clear overrides remembered by older sessions.
        self.package_directory = ''
        if not context.scene.eiem_export_mod_name.strip():
            context.scene.eiem_export_mod_name = default_export_mod_name(context)
        if not self._prepare_dialog(context):
            return {'CANCELLED'}
        previous=getattr(context.scene,'eiem_export_last_directory','')
        if previous and not self.filepath:
            self.filepath = str(Path(previous).parent) + os.sep if self.animation_selection else previous
        self.check(context)
        return ExportHelper.invoke(self, context, event)

    def check(self, context):
        """Keep the name in step with a Mod entered in the file picker."""
        if self.partial:
            return False
        directory = self.directory or os.path.dirname(self.filepath)
        if directory:
            existing = selected_export_mod_directory(bpy.path.abspath(directory),
                selected_names=self._selected_names())
            if existing and context.scene.eiem_export_mod_name != existing.name:
                context.scene.eiem_export_mod_name = existing.name
                return True
        return False

    def draw(self, context):
        if self.partial:
            self.layout.label(text=self.package_directory, icon='FILE_FOLDER')
            return
        directory = self.directory or os.path.dirname(self.filepath)
        existing = directory and selected_export_mod_directory(bpy.path.abspath(directory),
            selected_names=self._selected_names())
        name_row = self.layout.row()
        name_row.enabled = not existing
        name_row.prop(context.scene, "eiem_export_mod_name", text='Mod 文件夹名')
        self.layout.label(text='导出到所选目录' if existing else '名称留空时自动生成')
        self.layout.prop(context.scene, "eiem_source_baseline", text='原生来源目录')
        if self.animation_selection:
            self.layout.prop(self, 'visibility_key')
        self.layout.prop(self, "include_switches")
        draw_lod_options(self.layout, self)

    def _report_errors(self, review):
        errors = [(name, problem, fix) for _, name, problem, fix, error in review.issues if error]
        if not errors:
            return False
        name, problem, fix = errors[0]
        self.report({'ERROR'}, f'{name} · {problem} · {fix}')
        return True

    def execute(self, context):
        try:
            kwargs, review = self._selection_plan(context)
            if self._report_errors(review):
                return {'CANCELLED'}
            destination=(Path(self.package_directory).resolve() if self.package_directory else
                mod_export_directory(self.directory or os.path.dirname(self.filepath),
                    self.filepath,context.scene.eiem_export_mod_name,
                    selected_names=self._selected_names()))
            self._destination=str(destination)
            initialize_list = not (self.partial or self.use_export_list or context.scene.eiem_export_entries)
            selected_objects = tuple(context.selected_objects) if initialize_list else ()
            stats = export_package(destination, **kwargs)
            if initialize_list:
                _initialize_export_entries(context.scene, kwargs, stats, selected_objects)
            self._finish(context,stats,review)
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}

    def _finish(self,context,stats,review):
        context.scene.eiem_export_last_directory=self._destination
        context.scene.eiem_export_mod_name=Path(self._destination).name
        if review.issues:
            _, name, problem, fix, _ = review.issues[0]
            self.report({'WARNING'}, f'已导出 · {name} · {problem} · {fix}')
        else:
            self.report({'INFO'}, f"导出完成 · {stats['exportSeconds']:.2f} 秒")


class EFF_OT_export_update(bpy.types.Operator):
    bl_idname='eiem.export_update'
    bl_label='更新已导出的 Mod'
    bl_description='在已导出的 Mod 中更新当前选择的资源，保留其余部件'

    @classmethod
    def poll(cls,context):
        return bool(context.mode=='OBJECT' and getattr(context.scene,'eiem_export_last_directory','')
            and not effect_editor._BUILD_RUNNING)

    def _export(self, context, mode):
        destination=Path(bpy.path.abspath(context.scene.eiem_export_last_directory)).resolve()
        return bpy.ops.eiem.export_package(mode, directory=str(destination.parent),
            filepath=str(destination), package_directory=str(destination), partial=True)

    def invoke(self, context, _event):
        return self._export(context, 'INVOKE_DEFAULT')

    def execute(self, context):
        return self._export(context, 'EXEC_DEFAULT')


_update_state = {"status": "idle", "tag": "", "url": "", "message": ""}
_update_install_state = {}
_update_worker = None
_shared_tools_state = {'status': 'idle', 'message': ''}
_shared_tools_worker = None
_shared_tools_check_state = {'status': 'idle', 'message': ''}
_shared_tools_check_worker = None


def _poll_update_install_status():
    remembered = (_update_state.get('job') if _update_state['status'] == 'prepared' else
                  _update_install_state.get('job'))
    state = release_check.read_install_status(Path(__file__).resolve().parent, remembered)
    changed = state != _update_install_state
    _update_install_state.clear()
    _update_install_state.update(state)
    pending = state.get('status') in ('prepared', 'waitingForBlenderExit')
    if not pending and _update_state['status'] == 'prepared':
        _update_state.update(status='idle', message='', job='')
    if changed:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
    return 1.0 if pending else None


def _resume_update_install_monitor():
    if not bpy.app.timers.is_registered(_poll_update_install_status):
        if _poll_update_install_status() is not None:
            bpy.app.timers.register(_poll_update_install_status, first_interval=1.0, persistent=True)


def _addon_preferences(context):
    name = (__package__ or __name__).split(".")[0]
    addon = context.preferences.addons.get(name)
    return addon.preferences if addon else None


class EFF_OT_choose_resource_root(bpy.types.Operator):
    bl_idname = 'eiem.choose_resource_root'
    bl_label = '选择工具存储目录'
    bl_description = '三端共用的工具将保存在此目录下的 tools 文件夹'

    directory: StringProperty(name='工具存储目录', subtype='DIR_PATH')

    def invoke(self, context, _event):
        current = shared_resources.resource_root()
        self.directory = str(current) if current else ''
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, _context):
        try:
            shared_resources.set_resource_root(self.directory)
            self.report({'INFO'}, '三端共享工具目录已保存')
            return {'FINISHED'}
        except (OSError, ValueError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_prepare_shared_tools(bpy.types.Operator):
    bl_idname = 'eiem.prepare_shared_tools'
    bl_label = '准备 EFF 共享工具'
    bl_description = '检查并下载工具到共享设置中的存储目录；下载在后台运行'

    _timer = None

    def execute(self, context):
        global _shared_tools_worker
        if ((_shared_tools_worker and _shared_tools_worker.is_alive()) or
                (_shared_tools_check_worker and _shared_tools_check_worker.is_alive())):
            return {'CANCELLED'}
        if shared_resources.resource_root() is None:
            self.report({'ERROR'}, '请先选择工具存储目录')
            return {'CANCELLED'}

        _shared_tools_state.update(status='downloading', message='')
        _shared_tools_check_state.update(status='checking', message='', release='', path='')

        def work():
            try:
                path = shared_resources.ensure_native_tools()
                _shared_tools_state.update(status='ready', message=str(path))
                _shared_tools_check_state.update(shared_resources.check_native_tools())
            except Exception as error:
                _shared_tools_state.update(status='error', message=str(error)[:180])
                _shared_tools_check_state.update(status='error', message=str(error)[:160])

        _shared_tools_worker = threading.Thread(
            target=work, name='EFF shared tools download', daemon=True)
        _shared_tools_worker.start()
        self._timer = context.window_manager.event_timer_add(
            0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        for area in context.screen.areas:
            area.tag_redraw()
        if _shared_tools_worker and _shared_tools_worker.is_alive():
            return {'RUNNING_MODAL'}
        context.window_manager.event_timer_remove(self._timer)
        self._timer = None
        if _shared_tools_state['status'] == 'ready':
            self.report({'INFO'}, 'EFF 共享工具已就绪：' + _shared_tools_state['message'])
            return {'FINISHED'}
        self.report({'ERROR'}, _shared_tools_state['message'] or 'EFF 共享工具准备失败')
        return {'CANCELLED'}


class EFF_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = (__package__ or __name__).split(".")[0]

    ignored_release_tag: StringProperty(name="Ignored release", default="")
    update_channel: EnumProperty(name='更新来源', items=(
        ('MAIN', '仓库更新（自动测试）', '跟踪 main 的已通过测试完整更新包，无需作者逐次发布版本'),
        ('RELEASE', '正式 Release', '只提示正式发布版本，手动下载安装')), default='MAIN')
    def draw(self, context):
        draw_update_status(self.layout)


class EFF_OT_check_update(bpy.types.Operator):
    bl_idname = "eiem.check_update"
    bl_label = "检查 EFF 更新"
    force: BoolProperty(default=False)

    def execute(self, context):
        global _update_worker, _shared_tools_check_worker
        if ((_update_worker and _update_worker.is_alive()) or
                (_shared_tools_check_worker and _shared_tools_check_worker.is_alive()) or
                (_shared_tools_worker and _shared_tools_worker.is_alive()) or
                _update_install_state.get('status') in ('prepared', 'waitingForBlenderExit')):
            return {'CANCELLED'}
        prefs = _addon_preferences(context)
        ignored = prefs.ignored_release_tag if prefs else ""
        force = bool(self.force)
        channel = prefs.update_channel if prefs else 'MAIN'
        directory = Path(__file__).resolve().parent
        _update_state.update(status="checking", tag="", url="", message="", label='', feed=None, channel=channel)
        _shared_tools_check_state.update(status='checking', message='', release='', path='')

        def work():
            try:
                result = (release_check.check_repository(directory, bl_info['version'], ignored, force)
                          if channel == 'MAIN' else release_check.check_release(bl_info['version'], ignored, force))
                if channel == 'RELEASE':
                    result['channel'] = 'RELEASE'
                _update_state.update(result)
            except Exception as error:
                _update_state.update(status="error", message=str(error)[:120])

        def check_tools():
            try:
                result = shared_resources.check_native_tools()
                _shared_tools_check_state.update(result)
            except Exception as error:
                _shared_tools_check_state.update(status='error', message=str(error)[:160])

        _update_worker = threading.Thread(target=work, name="EFF release check", daemon=True)
        _update_worker.start()
        _shared_tools_check_worker = threading.Thread(
            target=check_tools, name="EFF shared-tools update check", daemon=True)
        _shared_tools_check_worker.start()

        def redraw_when_done():
            if ((_update_worker and _update_worker.is_alive()) or
                    (_shared_tools_check_worker and _shared_tools_check_worker.is_alive())):
                return 0.1
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    area.tag_redraw()
            return None

        bpy.app.timers.register(redraw_when_done, first_interval=0.1)
        return {'FINISHED'}


class EFF_OT_install_update(bpy.types.Operator):
    bl_idname = 'eiem.install_update'
    bl_label = '下载并准备 EFF 更新'
    bl_description = '下载校验完整插件，保存工程并退出全部 Blender 后自动安装，保留旧插件备份'

    def execute(self, context):
        global _update_worker
        if (_update_state['status'] != 'available' or _update_state.get('channel') != 'MAIN' or
                _update_install_state.get('status') in ('prepared', 'waitingForBlenderExit')):
            return {'CANCELLED'}
        directory = Path(__file__).absolute().parent
        try:
            release_check.check_install_target(directory)
            python = Path(sys.prefix) / 'bin/python.exe'
            if os.name != 'nt' or not python.is_file():
                raise ValueError('自动安装需要 Windows Blender 自带的 Python；可从正式 Release 手动安装')
        except (OSError, ValueError) as error:
            self.report({'ERROR'}, str(error)); return {'CANCELLED'}
        feed = dict(_update_state['feed'])
        _update_state.update(status='downloading', message='正在下载并校验更新包…')

        def work():
            job = None
            try:
                def progress(done, total):
                    _update_state['message'] = '下载更新 %.1f / %.1f MB' % (done / 1048576, total / 1048576)
                job = release_check.prepare_update(directory, feed, progress=progress)
                with (job.parent / 'install.log').open('wb') as log:
                    subprocess.Popen([str(python), str(job.parent / 'eiem_update_worker.py'), str(job)],
                                     cwd=job.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), close_fds=True)
                _update_state.update(status='prepared', message='', job=str(job))
            except Exception as error:
                if job is not None:
                    try:
                        failed = json.loads(job.read_text('utf-8-sig'))
                        failed.update(status='failed', error=str(error))
                        release_check.save_install_job(job, failed)
                        with (job.parent / 'install.log').open('a', encoding='utf-8') as log:
                            log.write('Could not start update helper: ' + str(error) + '\n')
                    except (OSError, ValueError):
                        pass
                    _update_state['job'] = str(job)
                _update_state.update(status='error', message=str(error)[:180])
        _update_worker = threading.Thread(target=work, name='EFF update download', daemon=True)
        _update_worker.start()
        def redraw():
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    area.tag_redraw()
            if _update_state['status'] == 'downloading':
                return 0.25
            if _update_state.get('job'):
                _update_install_state.clear()
                _resume_update_install_monitor()
            return None
        bpy.app.timers.register(redraw, first_interval=0.1)
        return {'FINISHED'}


class EFF_OT_open_update_release(bpy.types.Operator):
    bl_idname = "eiem.open_update_release"
    bl_label = '打开 EFF Release'

    def execute(self, context):
        if _update_state["status"] != "available":
            return {'CANCELLED'}
        bpy.ops.wm.url_open(url=_update_state["url"])
        return {'FINISHED'}


class EFF_OT_ignore_update_release(bpy.types.Operator):
    bl_idname = "eiem.ignore_update_release"
    bl_label = "忽略此 EFF 版本"

    def execute(self, context):
        prefs = _addon_preferences(context)
        if not prefs or _update_state["status"] != "available":
            return {'CANCELLED'}
        prefs.ignored_release_tag = _update_state["tag"]
        _update_state["status"] = "ignored"
        bpy.ops.wm.save_userpref()
        return {'FINISHED'}


def menu_import(self, context):
    self.layout.operator(EFF_OT_import.bl_idname, text="EFF 来源包 / Format 3 Mod")
    self.layout.operator(EFF_OT_import_animation.bl_idname, text='EFF 动画（选中骨架）')
    self.layout.operator('eiem.face_import_avatar', text='EFF 角色表情 Avatar（选中骨架）')


def menu_export(self, context):
    self.layout.operator(EFF_OT_export.bl_idname, text='EFF 导出所选 Mod').use_export_list = False
    self.layout.operator(EFF_OT_export.bl_idname, text='EFF 按列表导出').use_export_list = True


classes = (
    EFF_AddonPreferences,
    EFF_OT_choose_resource_root,
    EFF_OT_prepare_shared_tools,
    EFF_OT_check_update,
    EFF_OT_install_update,
    EFF_OT_open_update_release,
    EFF_OT_ignore_update_release,
    EFF_OT_import_material,
    EFF_PG_shape_control,
    EFF_PG_material_switch_option,
    EFF_PG_material_switch,
    EFF_OT_shape_control,
    EFF_OT_shape_key_record,
    EFF_PT_shape_controls,
    EFF_OT_switch_create,
    EFF_OT_switch_key_record,
    EFF_UL_switch_states,
    EFF_OT_switch_state_drag,
    EFF_OT_switch_member_add,
    EFF_OT_switch_member_remove,
    EFF_OT_switch_member_remove_selected,
    EFF_OT_switch_state,
    EFF_OT_switch_restore,
    EFF_OT_material_switch_group,
    EFF_OT_material_switch_option,
    EFF_PT_material_switches,
    EFF_PT_switches,
    EFF_PG_export_entry,
    EFF_UL_export_entries,
    EFF_OT_export_list_edit,
    EFF_PT_export,
    EFF_PT_updates,
    EFF_PT_shared_tools,
    EFF_OT_import,
    EFF_OT_import_animation,
    EFF_PG_bone_retarget,
    EFF_OT_bone_retarget,
    EFF_OT_export,
    EFF_OT_export_update,
    EFF_PT_material_properties,
    EFF_PT_mesh_properties,
    EFF_OT_mesh_restore_source,
    EFF_OT_remove_empty_vertex_groups,
    EFF_PT_image_properties,
)


_export_keymaps = []


def register():
    _eiem_export_load_post(None)
    if _eiem_export_dirty_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(
            _eiem_export_dirty_depsgraph_update)
    for handlers in (bpy.app.handlers.load_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _eiem_export_load_post not in handlers:
            handlers.append(_eiem_export_load_post)
    for cls in classes: bpy.utils.register_class(cls)
    shape_animation.register(sys.modules[__name__])
    face_ui.register()
    material_animation.register(sys.modules[__name__])
    physics_authoring.register(globals())
    effect_editor.register()
    shortcut_ui.register(shape_animation)
    material_editor.register()
    bpy.types.Mesh.eiem_shape_controls = CollectionProperty(type=EFF_PG_shape_control)
    bpy.types.Object.eiem_afterimage = BoolProperty(
        name="参与残影", default=True,
        description="允许游戏在技能残影中捕获此网格")
    def _clear_legacy_material_scope(self, _context):
        self.pop("eiem_legacy_material_scope", None)

    bpy.types.Object.eiem_material_scope = EnumProperty(
        name="材质覆盖范围", default="legacy",
        items=(("legacy", "自动兼容", "同时替换可见与专用投影材质，并保留半透明/透明阴影"),
               ("visible", "可见渲染", "专用投影 Renderer 继承原始材质"),
               ("shadows", "专用投影", "只覆盖游戏 ShadowsOnly Renderer 的材质"),
               ("all", "全部用途", "覆盖命中网格的所有 Renderer 材质")),
        update=_clear_legacy_material_scope)
    bpy.types.Object.eiem_material_switches = CollectionProperty(type=EFF_PG_material_switch)
    bpy.types.Armature.eiem_bone_retargets = CollectionProperty(type=EFF_PG_bone_retarget)
    bpy.types.Collection.eiem_switch_state_index = IntProperty(
        name='当前款式', default=0, min=0)
    bpy.types.Scene.eiem_switch_active = PointerProperty(
        name="Switch group", type=bpy.types.Collection,
        poll=lambda self, collection: bool(collection.get("eiem_switch_group")))
    bpy.types.Scene.eiem_source_baseline = StringProperty(
        name='原生来源目录', subtype='DIR_PATH',
        description='包含 source/manifest.json 的解包目录；留空则使用对象导入来源')
    bpy.types.Scene.eiem_export_mod_name = StringProperty(
        name="Mod folder name", default="",
        description="留空自动使用工程或特效名称；进入已有 Mod 目录时自动使用该目录名并更新")
    bpy.types.Scene.eiem_export_last_directory = StringProperty(
        name='上次 Mod 导出目录',subtype='DIR_PATH',options={'HIDDEN'})
    bpy.types.Scene.eiem_export_tab = EnumProperty(items=(
        ('EXPORT', '导出', ''), ('PACKAGE', 'Mod 包详细', '')))
    bpy.types.Scene.eiem_export_entries = CollectionProperty(type=EFF_PG_export_entry)
    bpy.types.Scene.eiem_export_entry_index = IntProperty(min=0)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    keyconfig = bpy.context.window_manager.keyconfigs.addon
    if keyconfig and not _export_keymaps:
        keymap = keyconfig.keymaps.new(name='Object Mode', space_type='EMPTY')
        shortcut = keymap.keymap_items.new(EFF_OT_export.bl_idname, 'E', 'PRESS', shift=True)
        _export_keymaps.append((keymap, shortcut))
    _update_install_state.clear()
    _resume_update_install_monitor()


def unregister():
    global _dragging_state_pointer
    _dragging_state_pointer = 0
    for keymap, shortcut in _export_keymaps:
        keymap.keymap_items.remove(shortcut)
    _export_keymaps.clear()
    if bpy.app.timers.is_registered(_poll_update_install_status):
        bpy.app.timers.unregister(_poll_update_install_status)
    if _eiem_export_dirty_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(
            _eiem_export_dirty_depsgraph_update)
    for handlers in (bpy.app.handlers.load_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _eiem_export_load_post in handlers:
            handlers.remove(_eiem_export_load_post)
    _eiem_export_load_post(None)
    shortcut_ui.unregister()
    face_ui.unregister()
    shape_animation.unregister()
    material_editor.unregister()
    effect_editor.unregister()
    physics_authoring.unregister()
    material_animation.unregister()
    bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    del bpy.types.Scene.eiem_switch_active
    del bpy.types.Object.eiem_material_switches
    del bpy.types.Object.eiem_afterimage
    del bpy.types.Object.eiem_material_scope
    del bpy.types.Armature.eiem_bone_retargets
    del bpy.types.Scene.eiem_export_mod_name
    del bpy.types.Scene.eiem_export_last_directory
    del bpy.types.Scene.eiem_export_tab
    del bpy.types.Scene.eiem_export_entries
    del bpy.types.Scene.eiem_export_entry_index
    del bpy.types.Scene.eiem_source_baseline
    del bpy.types.Collection.eiem_switch_state_index
    del bpy.types.Mesh.eiem_shape_controls
    for cls in reversed(classes): bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
