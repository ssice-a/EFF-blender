"""Export a real Mesh switch with a material cycle, mounted effect and Action."""
import configparser
import importlib
import json
from pathlib import Path
import shutil
import sys

import bpy

args = sys.argv[sys.argv.index('--') + 1:]
mode = {'--legacy': 'LEGACY', '--v1': 'V1'}.get(args[-1])
addon_dir, mesh_source, effect_source, compiler, output = map(Path, args[:-1] if mode else args)
sys.path.insert(0, str(addon_dir.parent))
package = importlib.import_module(addon_dir.name)
package.register()
addon = package.eiem_blender_addon
scene = bpy.context.scene
assert scene.eiem_export_script_version == 'AUTO'
if mode:
    scene.eiem_export_script_version = mode
addon.import_package(mesh_source)
mesh = next(obj for obj in scene.objects if obj.type == 'MESH'
            and obj.data.get('eiem_section') and obj.data.materials and not obj.hide_render)
group = addon.create_switch_group('Weapon variants', 'F7', [mesh])
shown, hidden = addon.switch_states(group)
if mesh.name not in shown.objects:
    shown.objects.link(mesh)

effect = addon.effect_editor.import_source(bpy.context, str(effect_source))
effect.eff_effect.preview = False
effect.eff_effect.compiler = str(compiler)
effect.eff_effect.owner = mesh
effect.eff_effect.start_visible = False
pivot = bpy.data.objects.new('Switch pivot', None)
scene.collection.objects.link(pivot)
effect.eff_effect.mount = pivot
effect.eff_effect.toggle_keys.add().key = 'F6'
for frame, value in ((1, 0.0), (31, 0.5)):
    pivot.location.x = value
    pivot.keyframe_insert('location', frame=frame)
action = pivot.animation_data.action

assert bpy.ops.eiem.animation(operation='IMPORT', action_name=action.name) == {'FINISHED'}
clip = addon.shape_animation.active_clip(bpy.context)
clip.hotkey = 'F6'
assert bpy.ops.eiem.shortcut_command(kind='ANIMATION', target=clip.identity) == {'FINISHED'}

assert bpy.ops.eiem.shortcut_command(kind='EFFECT', target=effect['eff_effect_id']) == {'FINISHED'}
scene.eiem_shortcut_commands[-1].state = shown
release = scene.eiem_shortcut_commands.add()
release.group, release.kind, release.target = group, 'EFFECT', effect['eff_effect_id']
release.trigger, release.effect = 'release', 'hide'

material = mesh.data.materials[0]
alternate = material.copy()
alternate.name = 'Alternate finish'
material_switch = mesh.eiem_material_switches.add()
material_switch.identity = '123456789abc1234'
material_switch.label = 'Finish'
material_switch.options.add().material = material
material_switch.options.add().material = alternate
material_switch.default_option = 1
assert bpy.ops.eiem.shortcut_command(kind='MATERIAL', target=material_switch.identity) == {'FINISHED'}

other = addon.create_switch_group('Other switch', 'F7', [mesh])
addon.set_switch_group_key(group, 'F8')
assert other['eiem_key'] == 'F7'
assert all(item.group == group for item in scene.eiem_shortcut_commands)
addon.delete_switch_group(other)
scene.eiem_switch_active = group


class Layout:
    def __init__(self):
        self.operators = []
        self.menus = []
        self.labels = []

    def operator(self, identifier, **kwargs):
        from types import SimpleNamespace
        operator = SimpleNamespace()
        self.operators.append((identifier, operator))
        return operator

    def menu(self, identifier, **kwargs):
        self.menus.append(identifier)

    def label(self, text, **kwargs):
        self.labels.append(text)

    def panel(self, name, **kwargs):
        return self, self if name == 'eiem_switch_operations' else None

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


from types import SimpleNamespace

layout = Layout()
addon.EFF_PT_switches.draw(SimpleNamespace(layout=layout), bpy.context)
assert '切换操作' in layout.labels
assert [name for name, _ in layout.operators if 'create' in name] == ['eiem.switch_create']
assert 'EFF_MT_switch_effects' in layout.menus
assert 'EFF_MT_switch_animations' in layout.menus
menu = Layout()
addon.shortcut_ui.EFF_MT_switch_animations.draw(SimpleNamespace(layout=menu), bpy.context)
assert [(name, op.kind, op.target) for name, op in menu.operators] == [
    ('eiem.shortcut_command', 'ANIMATION', clip.identity)]

levels = addon.lod_levels_for_export([mesh], all_levels=True)
assert len(levels) > 1
stats = addon.export_package(output, [mesh], lod_levels=levels)
assert stats['effects'] == 1
modules, _ = addon.native_export.pack_modules()
library = addon.shared_resources.native_tool_file('eff_author_assets.dll')
ini = configparser.ConfigParser(interpolation=None)
ini.optionxform = str
ini.read(output / 'mod.ini', encoding='utf-8')
runtime = modules['author_format3'].read_controls_ini(output, ini, library)
key, = runtime['bindings']
assert key['type'] == 'cycle' and key['key'] == 'F8'
if mode != 'LEGACY':
    variable = key['variable']
    rule = 'RuleShortcut_' + variable[1:]
    assert ini['Mod']['script_version'] == '1'
    assert ini['Parameter_' + variable[1:]]['type'] == 'int'
    assert ini[rule]['on'] == f'parameter.changed({variable})'
    assert 'if event.new == 0' in ini[rule]['do']
    assert any(row['trigger'] == 'release' and row['key'] == 'F8'
               for name, row in ini.items() if name.startswith('EventSwitch'))
    source = f'''[ActionCustom]
label=Custom author button
public=true
code=
    # keep my notes
    if {variable} == 0
        if true
            play {next(iter(runtime['animations']))}
        endif
    elseif {variable} == 1
        stop {next(iter(runtime['animations']))}
    endif

[UICustom]
type=button
action=ActionCustom
'''
    with (output / 'mod.ini').open('a', encoding='utf-8') as stream:
        stream.write('\n' + source)
    addon.export_package(output, [mesh], lod_levels=levels)
    assert source.strip() in (output / 'mod.ini').read_text(encoding='utf-8')
    addon.delete_switch_group(group)
    before = set(scene.objects)
    addon.import_package(output)
    group = scene.eiem_switch_active
    restored, = addon.switch_members(group)
    commands = [item for item in scene.eiem_shortcut_commands if item.group == group]
    assert [(item.kind, item.trigger) for item in commands] == [
        ('ANIMATION', 'press'), ('EFFECT', 'press'), ('MATERIAL', 'press'), ('EFFECT', 'release')]
    commands[0].animation = 'pause'
    restored_effect, = [obj for obj in set(scene.objects) - before if obj.get('eff_effect_document')]
    restored_effect.eff_effect.compiler = str(compiler)
    roundtrip = output.with_name(output.name + '-roundtrip')
    scene.eiem_export_script_version = 'AUTO'
    addon.export_package(roundtrip, [restored], effect_roots=[restored_effect], source_baseline=str(mesh_source))
    result = (roundtrip / 'mod.ini').read_text(encoding='utf-8')
    assert 'script_version=1' in result
    sections = addon.native_export._ini_sections(result)
    for name, text in addon.native_export._ini_sections(source).items():
        assert sections[name].strip() == text.strip(), name
    assert f'on=parameter.changed({variable})' in result and '    pause ' in result
    print('PASS v1 mixed switch, external source merge and editable Blender roundtrip')
    package.unregister()
    raise SystemExit(0)
assert 'script_version' not in ini['Mod']
assert ini['RuleShortcut1']['on'] == 'parameter.changed(' + key['variable'] + ')'
assert ini['RuleShortcut1']['do'] == 'call ActionShortcut1'
assert ini['EventSwitch2']['trigger'] == 'release' and ini['EventSwitch2']['key'] == 'F8'
Animation, = runtime['animations'].values()
assert not Animation['key']
attachment, = runtime['effects'].values()
effect_variable = attachment['variable']
assert runtime['defaults'][effect_variable] == 0
ops = ini['ActionShortcut1']['code'].splitlines()
assert ops[1] == 'play ' + Animation['id']
assert [line.strip() for line in ops[2:5]] == [
    'if ' + key['variable'] + ' == 0', effect_variable + ' = 1', 'endif']
assert ops[5].endswith(' + 1) % 2')
assert ini['ActionShortcut2']['code'].strip() == effect_variable + ' = 0'
assert {item[2] for item in addon.shortcut_ui.export_actions(
    scene, addon.plan_switch_export([mesh])['groups'])} == {'play', 'show', 'hide', 'cycle'}

package.unregister()
package.register()
assert len(scene.eiem_shortcut_commands) == 4
assert all(item.group == group for item in scene.eiem_shortcut_commands)
addon.delete_switch_group(group)
assert not scene.eiem_shortcut_commands and mesh.name in scene.objects

# Import the mixed package, edit its restored commands, and export it again.
before = set(scene.objects)
addon.import_package(output)
group = scene.eiem_switch_active
restored, = addon.switch_members(group)
assert group.name == 'Weapon variants' and group['eiem_key'] == 'F8'
assert [restored in addon.controls.switch_meshes(state)
        for state in addon.switch_states(group)] == [True, False]
commands = [item for item in scene.eiem_shortcut_commands if item.group == group]
assert [(item.kind, item.trigger) for item in commands] == [
    ('ANIMATION', 'press'), ('EFFECT', 'press'), ('MATERIAL', 'press'), ('EFFECT', 'release')]
variants, = restored.eiem_material_switches
assert len(variants.options) == 2 and variants.default_option == 1
assert restored.data.materials[0] == variants.options[1].material
assert commands[1].state == addon.switch_states(group)[0]
assert commands[2].target == variants.identity
commands[0].animation = 'pause'
restored_effect, = [obj for obj in set(scene.objects) - before if obj.get('eff_effect_document')]
restored_effect.eff_effect.compiler = str(compiler)
assert restored_effect.eff_effect.owner == restored
roundtrip = output.with_name(output.name + '-mixed-roundtrip')
addon.export_package(roundtrip, [restored], effect_roots=[restored_effect], source_baseline=str(mesh_source))
again = configparser.ConfigParser(interpolation=None)
again.optionxform = str
again.read(roundtrip / 'mod.ini', encoding='utf-8')
assert again['ActionShortcut1']['code'].strip().startswith('pause ')
assert again['ActionShortcut1']['code'].splitlines()[-1].endswith(' + 1) % 2')
assert again['EventSwitch2']['trigger'] == 'release'
restored_runtime = modules['author_format3'].read_controls_ini(roundtrip, again, library)
part, = {part['part'] for part in restored_runtime['effects'].values()}
assert part in restored_runtime['parts']
assert sorted(restored_runtime['parts'][part]['visible'] for part in restored_runtime['parts']) == [
    '(($switch == 0) && ($material == 0))', '(($switch == 0) && ($material == 1))']
assert restored_runtime['defaults']['$material'] == 1
replace, = [name for name in again.sections() if name.startswith('Replace')]
assert {name: value for name, value in ini[replace].items() if name.startswith('lod.')} == {
    name: value for name, value in again[replace].items() if name.startswith('lod.')}
addon.delete_switch_group(group)

# A pure effect group exports from the normal selection with no Mesh Part.
bpy.ops.object.select_all(action='DESELECT')
assert bpy.ops.eiem.switch_create(group_name='Effect only', key='F9', include_meshes=False) == {'FINISHED'}
group = scene.eiem_switch_active
off, on = addon.switch_states(group)
assert not addon.switch_members(group)
show = addon.shortcut_ui.add_operation(scene, group, 'EFFECT', effect['eff_effect_id'])
show.state = on
hide = addon.shortcut_ui.add_operation(scene, group, 'EFFECT', effect['eff_effect_id'])
hide.state, hide.effect = off, 'hide'
effect.select_set(True)
scene.eiem_export_mod_name = output.name + '-effect-only'
standalone = output.with_name(scene.eiem_export_mod_name)
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(standalone)) == {'FINISHED'}
ini = configparser.ConfigParser(interpolation=None)
ini.optionxform = str
ini.read(standalone / 'mod.ini', encoding='utf-8')
runtime = modules['author_format3'].read_controls_ini(standalone, ini, library)
assert ini['Mod']['type'] == 'effect' and not runtime['parts']
key, = runtime['bindings']
assert key['key'] == 'F9' and key['values'] == [0, 1]
assert 'if ' + key['variable'] + ' == 1' in ini['ActionShortcut1']['code']
assert 'if ' + key['variable'] + ' == 0' in ini['ActionShortcut1']['code']
assert ini['RuleShortcut1']['on'] == 'parameter.changed(' + key['variable'] + ')'
addon.delete_switch_group(group)
effect_package = standalone

# A skeletal Action is controllable without exporting replacement geometry.
rig = mesh.find_armature()
assert rig is not None
bpy.ops.object.select_all(action='DESELECT')
rig.hide_set(False)
rig.select_set(True)
bpy.context.view_layer.objects.active = rig
bone = next(b for b in rig.pose.bones if addon.is_source_bone(b.bone) and b.bone.get('eiem_path'))
for frame, value in ((1, 0.0), (31, 0.01)):
    bone.location.x = value
    bone.keyframe_insert('location', frame=frame)
assert bpy.ops.eiem.switch_create(group_name='Animation only', key='F7') == {'FINISHED'}
group = scene.eiem_switch_active
assert bpy.ops.eiem.animation(operation='ATTACH_SELECTED', switch_group=group.name) == {'FINISHED'}
standalone = output.with_name(output.name + '-animation-only')
assert bpy.ops.eiem.export_package('EXEC_DEFAULT', package_directory=str(standalone), lod_all=False) == {'FINISHED'}
ini = configparser.ConfigParser(interpolation=None)
ini.optionxform = str
ini.read(standalone / 'mod.ini', encoding='utf-8')
runtime = modules['author_format3'].read_controls_ini(standalone, ini, library)
assert runtime['animations'] and not list(standalone.glob('meshes/*.effres'))
assert ini['EventShortcut1']['key'] == 'F7' and ini['ActionShortcut1']['public'] == 'true'
assert ini['ActionShortcut1']['code'].strip().startswith('play ')

addon.import_package(effect_package)
group = scene.eiem_switch_active
assert group.name == 'Effect only' and not addon.switch_members(group)
restored = [item for item in scene.eiem_shortcut_commands if item.group == group]
assert {(item.state['eiem_state_value'], item.effect) for item in restored} == {(0, 'hide'), (1, 'show')}
root = addon.shortcut_ui.effect_targets(scene)[restored[0].target]
export_again = output.with_name(output.name + '-effect-roundtrip')
addon.export_package(export_again, [], effect_roots=[root])
ini = configparser.ConfigParser(interpolation=None)
ini.read(export_again / 'mod.ini', encoding='utf-8')
assert ini['KeySwitch1'][key['variable']] == '0,1'
assert 'if ' + key['variable'] + ' == 1' in ini['ActionShortcut1']['code']

# A custom consumer of a generated variable keeps the original INI and Parts.
custom = output.with_name(output.name + '-custom')
shutil.copytree(output, custom)
with (custom / 'mod.ini').open('a', encoding='utf-8') as stream:
    stream.write('\n[ActionCustom]\ncode=\n    $material = 0\n\n'
                 '[EventCustom]\nkey=F10\ntrigger=press\naction=ActionCustom\n')
addon.import_package(custom)
package_collection = next(c for c in scene.collection.children_recursive
                          if c.get('eiem_collection_role') == 'PACKAGE'
                          and Path(c['eiem_author_package']) == custom.resolve())
saved = json.loads(package_collection['eiem_controls_ini_json'])
assert {'RuleShortcut1', 'ActionShortcut1', 'ActionCustom', 'EventCustom'} <= saved['program_source'].keys()
assert '$material' in saved['defaults'] and len(saved['visibility']) == 2
print('PASS mixed, effect-only and skeletal-animation-only switch operations')
package.unregister()
