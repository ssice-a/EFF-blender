"""Real native export: selected Mesh dependencies scope a shared Action.

Run in factory-startup Blender with ADDON_DIR EFFSOURCE NEW_MOD_DIR.
"""
import configparser
import importlib
from pathlib import Path
import sys

import bpy


addon_dir, source, destination = map(
    lambda value: Path(value).resolve(), sys.argv[sys.argv.index('--') + 1:])
assert not destination.exists(), destination
sys.path.insert(0, str(addon_dir.parent))
package = importlib.import_module(addon_dir.name)
package.register()
addon = package.eiem_blender_addon
addon.import_package(source)
bpy.context.scene.render.fps = 30

reference = next(obj for obj in bpy.context.scene.objects if obj.type == 'MESH'
                 and obj.data.get('eiem_section') and obj.data.materials and not obj.hide_render)
template = reference.data.materials[0]
probe = reference.copy()
probe.data = reference.data.copy()
bpy.context.scene.collection.objects.link(probe)
probe.name = 'Scoped animation export probe'
probe.data.materials.clear()
action = bpy.data.actions.new('ScopedMaterialAction')


def animated_material(name):
    material = template.copy()
    material.name = name
    material.animation_data_clear()
    material.eiem_material_animations.clear()
    animation = material.animation_data_create()
    animation.action = action
    animation.action_slot = action.slots.new(id_type='MATERIAL', name=name)
    material['eiem_float._EmissionBrightness'] = '1'
    row = next((row for row in material.eiem_editor_values if row.key == 'eiem_float._EmissionBrightness'), None)
    if row is None:
        row = material.eiem_editor_values.add()
        row.name = row.key = 'eiem_float._EmissionBrightness'
    for frame, strength in ((0, 0), (100, 2)):
        row.scalar = strength
        row.keyframe_insert('scalar', frame=frame)
    for curve in addon.material_animation.action_curves(material):
        for point in curve.keyframe_points:
            point.interpolation = 'LINEAR'
    return material


used = animated_material('ScopeUsed')
unused = animated_material('ScopeUnused')
broken = animated_material('ScopeBrokenUnused')
deleted = animated_material('ScopeDeleted')
identity = 'ScopedMaterialAction'
for material in (unused, broken, deleted):
    addon.material_animation.import_action(material, identity)
clip = unused.eiem_material_animations[0]
clip.autoplay, clip.speed, clip.sample_rate = True, 0.5, 30
# Neither an unused live channel, a stale Action slot, nor a removed material
# may become a required dependency of this Mesh export. Used is still pending
# registration, exercising explicit inclusion without evaluating unrelated curves.
action.slots.remove(broken.animation_data.action_slot)
bpy.data.materials.remove(deleted, do_unlink=True)
probe.data.materials.append(used)
for polygon in probe.data.polygons:
    polygon.material_index = 0
assert not used.eiem_material_animations

raw_destination = destination.with_name(destination.name + '-raw')
addon.export_package(raw_destination, [probe], lod_levels=[0],
                     effect_roots=[], source_baseline=str(source))
raw_ini = configparser.ConfigParser(interpolation=None)
raw_ini.read(raw_destination / 'mod.ini', encoding='utf-8-sig')
assert not any(section.startswith(('Animation', 'MaterialTrack')) for section in raw_ini)
assert not used.eiem_material_animations
# Join only the selected material; the other users of a shared Action are
# outside this export's scope even when they hold an existing binding.
addon.shape_animation.add_action_channels(clip, [probe])
result = addon.export_package(destination, [probe], lod_levels=[0],
                              effect_roots=[], source_baseline=str(source))
assert used.eiem_material_animations[0].identity == identity
assert used.eiem_material_animations[0].speed == 0.5
ini = configparser.ConfigParser(interpolation=None, strict=True)
ini.optionxform = str
ini.read(destination / 'mod.ini', encoding='utf-8-sig')
animations = [section for section in ini if section.startswith('Animation')]
assert animations == ['Animation' + identity], animations
animation = ini[animations[0]]
modules, _ = addon.native_export.pack_modules()
library = addon.native_export.shared_resources.native_tool_file('eff_author_assets.dll')
tracks = list(modules['author_format3'].read_controls_ini(destination, ini, library)['material_tracks'].values())
assert not any(section.startswith('MaterialTrack') for section in ini)
assert len(tracks) == 1, len(tracks)
assert len({track['material'] for track in tracks}) == 1
assert {track['material'] for track in tracks} == {
    ini[section]['material'] for section in ini if section.startswith('Part')}
assert {track['property'] for track in tracks} == {'_EmissionBrightness'}
assert float(animation['speed']) == 0.5
assert len([key for key in animation if key.startswith('track.')]) == 1
modules['author_format3'].read_format3_directory(destination, library)

# A successful selected export initializes an empty package list with its
# actual scoped clip. Once populated, edits to the list are authoritative.
for obj in bpy.context.selected_objects:
    obj.select_set(False)
probe.select_set(True)
bpy.context.view_layer.objects.active = probe
scene = bpy.context.scene
selected = destination.with_name(destination.name + '-selected')
assert not scene.eiem_export_entries
try:
    bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(source / 'invalid-export'),
                                lod_all=False)
except RuntimeError as error:
    assert '不能覆盖原生来源目录' in str(error)
else:
    raise AssertionError('export unexpectedly accepted a destination in the source directory')
assert not scene.eiem_export_entries
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(selected),
                                   lod_all=False) == {'FINISHED'}
assert [(item.kind, item.object, item.animation_id) for item in scene.eiem_export_entries] == [
    ('MESH', probe, ''), ('ANIMATION', None, identity)]
assert bpy.ops.eiem.export_list_edit(action='REMOVE') == {'FINISHED'}
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(selected),
                                   lod_all=False) == {'FINISHED'}
assert [item.kind for item in scene.eiem_export_entries] == ['MESH']
animation_label = next(label for label, clip in addon._package_animation_choices(scene).items()
                       if clip.identity == identity)
assert bpy.ops.eiem.export_list_edit(action='ANIMATION', animation=animation_label) == {'FINISHED'}
probe.select_set(False)
probe.hide_set(True)
listed = destination.with_name(destination.name + '-listed')
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(listed),
                                   use_export_list=True, lod_all=False) == {'FINISHED'}
listed_ini = addon.native_export.read_export_ini((listed / 'mod.ini').read_text(encoding='utf-8-sig'))
assert 'Animation' + identity in listed_ini
assert not probe.select_get() and probe.hide_get() and used.eiem_material_animations[0].enabled


def expect_list_export_error(message):
    try:
        bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(listed),
                                   use_export_list=True, lod_all=False)
    except RuntimeError as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError('export did not report ' + message)


previous = (listed / 'mod.ini').read_bytes()
stale = scene.eiem_export_entries.add()
stale.kind, stale.animation_id = 'ANIMATION', 'DeletedAnimation'
expect_list_export_error('DeletedAnimation · 动画已不存在')
scene.eiem_export_entries.remove(len(scene.eiem_export_entries) - 1)
export_clip = used.eiem_material_animations[0]
export_clip.enabled = False
expect_list_export_error('动画已停用')
export_clip.enabled = True
probe.data.materials[0] = template
expect_list_export_error('列表缺少此动画的目标')
probe.data.materials[0] = used
assert (listed / 'mod.ini').read_bytes() == previous

assert bpy.ops.eiem.export_list_edit(action='REMOVE') == {'FINISHED'}
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(listed),
                                   use_export_list=True, lod_all=False) == {'FINISHED'}
listed_ini = addon.native_export.read_export_ini((listed / 'mod.ini').read_text(encoding='utf-8-sig'))
assert not any(section.startswith(('Animation', 'MaterialTrack')) for section in listed_ini)
assert used.eiem_material_animations[0].enabled
probe.hide_set(False)
samples, _ = modules['author_format3'].decode_animation_samples(
    (destination / ini[animation['samples']]['path']).read_bytes(), library)
channel, = samples
assert len(channel) == 101
assert all(abs(channel[position] - value) < 1e-5
           for position, value in zip((0, 50, 100), (0, 1, 2)))

# The Action checkbox still controls whether selected resources export it.
clip.enabled = False
disabled = destination.with_name(destination.name + '-disabled')
assert not disabled.exists(), disabled
addon.export_package(disabled, [probe], lod_levels=[0], effect_roots=[],
                     source_baseline=str(source))
disabled_ini = configparser.ConfigParser(interpolation=None)
disabled_ini.read(disabled / 'mod.ini', encoding='utf-8-sig')
assert not any(section.startswith(('Animation', 'MaterialTrack'))
               for section in disabled_ini)
modules['author_format3'].read_format3_directory(disabled)

# Reimport the published clip and export it twice before disabling it.
# The imported sampled Rule follows the clip and keeps its original identity.
assert addon.import_package(destination) == 1
imported, = (obj for obj in bpy.context.scene.objects if obj.get('eiem_part_section')
             and obj.get('eiem_author_package') == str(destination))
# This fixture can select a skinned native Mesh whose exported Mod inherits
# the original rig. Supply the source rig for the material roundtrip.
if imported.find_armature() is None and probe.find_armature():
    imported.modifiers.new('Source rig', 'ARMATURE').object = probe.find_armature()
imported_clip, = imported.data.materials[0].eiem_material_animations
roundtrip = destination.with_name(destination.name + '-roundtrip')
sample_rules = [section for section in ini if ini[section].get('when', '').startswith('animation.sampled(')]
assert len(sample_rules) == 1, sample_rules
for _ in range(2):
    addon.export_package(roundtrip, [imported], lod_levels=[0], effect_roots=[], source_baseline=str(source))
    again = addon.native_export.read_export_ini((roundtrip / 'mod.ini').read_text(encoding='utf-8-sig'))
    assert [section for section in again if again[section].get('when', '').startswith('animation.sampled(')] == sample_rules
    restored = modules['author_format3'].read_controls_ini(roundtrip, again, library)
    samples, = restored['animations'][identity]['tracks'].values()
    assert samples == channel
imported_clip.enabled = False
for target in (roundtrip, destination):
    addon.export_package(target, [imported], lod_levels=[0], effect_roots=[], source_baseline=str(source))
    again = addon.native_export.read_export_ini((target / 'mod.ini').read_text(encoding='utf-8-sig'))
    assert not any(again[section].get('when', '').startswith('animation.sampled(') for section in again)
    assert 'Animation' + identity not in again

print('PASS native Mesh-scoped Action export: unused/deleted/stale-slot materials, '
      'explicit inclusion, unified identity, samples, reimport and export checkbox; '
      'writer=' + str(result.get('format3Writer')), flush=True)
