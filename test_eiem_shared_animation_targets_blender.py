"""Run in factory-startup Blender, optionally with EFFSOURCE and export path after --."""
import importlib
import math
from pathlib import Path
import sys

import bpy

args = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
package = Path(args[0]).resolve() if args else Path(__file__).resolve().parent
sys.path.insert(0, str(package.parent))
addon = importlib.import_module(package.name + '.eiem_blender_addon')
addon.register()
model = addon.shape_animation
material_animation = addon.material_animation
scene = bpy.context.scene
scene.render.fps = 30
parameter = 'eiem_float._EmissionBrightness'


def select_only(*objects):
    for obj in bpy.context.selected_objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]


def make_material(index, template=None):
    material = template.copy() if template else bpy.data.materials.new(f'Material {index}')
    material.name = f'Pulse Material {index}'
    material.animation_data_clear()
    material.eiem_material_animations.clear()
    material.eiem_editor_values.clear()
    for pad_index in range(index):
        addon.material_editor._row(material, f'eiem_float._Padding{pad_index}')
    material[parameter] = '0.25'
    addon.material_editor._row(material, parameter)
    return material


def make_mesh(index, material):
    mesh = bpy.data.meshes.new(f'Pulse Mesh {index}')
    mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
    obj = bpy.data.objects.new(mesh.name, mesh)
    scene.collection.objects.link(obj)
    obj.data['eiem_section'] = obj.name
    obj.data.materials.append(material)
    obj.shape_key_add(name='Basis')
    obj.shape_key_add(name='Pulse')
    return obj


def key_pulse(owner, path):
    for frame, value in ((1, 0.0), (16, 0.8), (31, 0.0)):
        setattr(owner, path, value)
        owner.keyframe_insert(path, frame=frame)


def make_rig(name):
    rig = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    scene.collection.objects.link(rig)
    select_only(rig)
    bpy.ops.object.mode_set(mode='EDIT')
    bone = rig.data.edit_bones.new('PulseBone')
    bone.head = (0, 0, 0)
    bone.tail = (0, 0, 1)
    bpy.ops.object.mode_set(mode='OBJECT')
    return rig


def assert_close(actual, expected):
    assert math.isclose(actual, expected, abs_tol=1e-5), (actual, expected)


materials = [make_material(index) for index in range(4)]
objects = [make_mesh(index, material) for index, material in enumerate(materials)]
for index, material in enumerate(materials):
    assert material.eiem_editor_values.find(parameter) == index
source = materials[0]
key_pulse(source.eiem_editor_values[0], 'scalar')
key_pulse(objects[0].data.shape_keys.key_blocks['Pulse'], 'value')
source_action = source.animation_data.action
rigs = [make_rig(name) for name in ('Pulse Rig A', 'Pulse Rig B')]
for frame, value in ((1, 0), (16, .8), (31, 0)):
    bone = rigs[0].pose.bones['PulseBone']
    bone.location.x = value
    bone.keyframe_insert('location', index=0, frame=frame)
clip = model.create_action([objects[0], rigs[0]])
identity = clip.identity
target_action = bpy.data.actions.new('Existing target action')
materials[3].animation_data_create().action = target_action
select_only(*objects[1:], rigs[1])
assert bpy.ops.eiem.animation(operation='BIND_TARGETS', kind='MATERIAL', identity=identity,
                             parameter='_EmissionBrightness') == {'FINISHED'}
assert bpy.ops.eiem.animation(operation='BIND_TARGETS', kind='SHAPE', identity=identity) == {'FINISHED'}
assert bpy.ops.eiem.animation(operation='BIND_TARGETS', kind='BONE', identity=identity) == {'FINISHED'}
assert len(model.material_group_members(identity)) == 4
assert len(model.group_members(identity)) == 4
assert len(model.bone_group_members(identity)) == 2
assert materials[3].animation_data.action == target_action
assert materials[1].animation_data is None

curve, = material_animation.action_curves(source)
curve.keyframe_points[1].co.y = .6
curve.update()
model.start_preview(bpy.context, clip)
scene.frame_set(16)
for material in materials:
    assert_close(material.eiem_editor_values.get(parameter).scalar, .6)
for obj in objects:
    assert_close(obj.data.shape_keys.key_blocks['Pulse'].value, .8)
for rig in rigs:
    assert_close(rig.pose.bones['PulseBone'].location.x, .8)
model.stop_preview(bpy.context)
assert materials[1].animation_data is None
assert materials[3].animation_data.action == target_action
assert source.animation_data.action == source_action
assert_close(materials[1].eiem_editor_values.get(parameter).scalar, .25)
assert bpy.ops.eiem.animation(operation='EDIT', kind='MATERIAL', identity=identity,
                             owner_name=source.name) == {'FINISHED'}
assert bpy.context.view_layer.objects.active == objects[0]
assert materials[3].animation_data.action == target_action

assert bpy.ops.eiem.animation(operation='PACKAGE', identity=identity) == {'FINISHED'}
assert bpy.ops.eiem.animation(operation='PACKAGE', identity=identity) == {'FINISHED'}
assert {item.object for item in scene.eiem_export_entries if item.object} == set(objects + rigs)
assert [item.animation_id for item in scene.eiem_export_entries if item.kind == 'ANIMATION'] == [identity]

author_format3 = addon.native_export.pack_modules()[0]['author_format3']

samples = []
for index, material in enumerate(materials):
    exported, = material_animation.export_clips(material, f'Material{index}', addon)
    samples.append(exported)
bone_clips = [row for index, rig in enumerate(rigs)
              for row in model.export_bone_clips(rig, addon, f'PulseRig{index}')]
state = author_format3._controls_resource(
    'PulseMod', [], [], samples, [], bone_animations=bone_clips, return_state=True)
assert set(state['animations']) == {identity}
assert len(state['material_tracks']) == 4
assert {track['skeleton'] for track in state['animations'][identity]['boneTracks']} == {
    'PulseRig0', 'PulseRig1'}
for values in state['animations'][identity]['tracks'].values():
    assert_close(values[len(values) // 2], .6)

# Removing a receiver leaves the source Action and other receivers intact.
assert bpy.ops.eiem.animation(operation='REMOVE_CHANNEL', kind='MATERIAL', identity=identity,
                             owner_name=materials[2].name,
                             channel_name='_EmissionBrightness') == {'FINISHED'}
assert len(model.material_group_members(identity)) == 3
assert material_animation.action_curves(source) == [curve]
print('PASS one Action drives four material layouts, four meshes and two rigs; preview and export use live curves')

if len(args) > 1:
    baseline, destination = (Path(value).resolve() for value in args[1:])
    assert not destination.exists()
    addon.import_package(baseline)
    references = {}
    for obj in bpy.context.scene.objects:
        if obj.type == 'MESH' and obj.get('eiem_author_package') == str(baseline) and obj.data.materials:
            path, asset, lod = addon.lod.mesh_export_target(obj)
            if path and asset and lod == 0 and not obj.hide_render:
                references.setdefault((path, asset), obj)
    native_objects = list(references.values())[:4]
    assert len(native_objects) == 4
    native_materials = []
    for index, obj in enumerate(native_objects):
        obj.data = obj.data.copy()
        material = make_material(index, obj.data.materials[0])
        material.name = f'Native Pulse {index}'
        obj.data.materials[0] = material
        native_materials.append(material)
    native_source = native_materials[0]
    key_pulse(native_source.eiem_editor_values.get(parameter), 'scalar')
    native_clip = model.create_action([native_objects[0]])
    assert model.bind_selected_targets(native_clip, 'MATERIAL', native_source, native_objects[1:],
                                       parameter='_EmissionBrightness')[0] == 3
    scene.eiem_export_entries.clear()
    addon.add_animation_to_export_list(bpy.context, native_clip)
    assert {item.object for item in scene.eiem_export_entries if item.object} == set(native_objects)
    select_only(objects[0])
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(destination),
                                       use_export_list=True, lod_all=False) == {'FINISHED'}
    ini = addon.native_export.read_export_ini((destination / 'mod.ini').read_text(encoding='utf-8-sig'))
    modules, _ = addon.native_export.pack_modules()
    library = addon.native_export.shared_resources.native_tool_file('eff_author_assets.dll')
    runtime = modules['author_format3'].read_controls_ini(destination, ini, library)
    assert set(runtime['animations']) == {native_clip.identity}
    assert len({track['material'] for track in runtime['material_tracks'].values()}) == 4
    for values in runtime['animations'][native_clip.identity]['tracks'].values():
        assert_close(values[len(values) // 2], .8)
    print('PASS one Format 3 Animation controls four different native materials through the export list')
