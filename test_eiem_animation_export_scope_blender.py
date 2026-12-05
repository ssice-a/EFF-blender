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
tracks = [ini[section] for section in ini if section.startswith('MaterialTrack')]
assert len(tracks) == 1, len(tracks)
assert len({track['material'] for track in tracks}) == 1
assert {track['material'] for track in tracks} == {
    ini[section]['material'] for section in ini if section.startswith('Part')}
assert {track['property'] for track in tracks} == {'_EmissionBrightness'}
assert float(animation['speed']) == 0.5
assert len([key for key in animation if key.startswith('track.')]) == 1
modules, _ = addon.native_export.pack_modules()
modules['author_format3'].read_format3_directory(destination)
samples, _ = modules['author_format3'].decode_animation_samples(
    (destination / ini[animation['samples']]['path']).read_bytes())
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
print('PASS native Mesh-scoped Action export: unused/deleted/stale-slot materials, '
      'explicit inclusion, unified identity, samples, export checkbox; '
      'writer=' + str(result.get('format3Writer')), flush=True)
