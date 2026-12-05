"""Real source -> standalone Mod -> editable Blender import, with animated Empty."""
import importlib
import configparser
import json
import sys
from pathlib import Path
import bpy

addon_path,compiler,source,destination=map(Path,sys.argv[sys.argv.index('--')+1:])
sys.path.insert(0,str(addon_path.parent));addon=importlib.import_module(addon_path.name);addon.register()
runtime=addon.eiem_blender_addon;editor=runtime.effect_editor;animation=runtime.shape_animation
root=editor.import_source(bpy.context,str(source));root.eff_effect.preview=False
root.eff_effect.compiler=str(compiler)
root['eff_effect_attachment']=json.dumps(dict(targetPrefab='assets/game/weapon.prefab',
    rendererPath='Weapon/Renderer',targetPath='assets/game/weapon.mesh',targetAsset='Weapon',bones=[]))
pivot=bpy.data.objects.new('Author Orbit',None);bpy.context.scene.collection.objects.link(pivot)
pivot.rotation_mode='XYZ'
for frame,angle in ((1,0),(31,3.14159265),(61,6.2831853)):
    pivot.rotation_euler.z=angle;pivot.keyframe_insert('rotation_euler',frame=frame)
clip=animation.create_group([pivot]);clip.autoplay=True;clip.hotkey='NUMPAD5'
root.eff_effect.mount=pivot
root.eff_effect.start_visible=False
root.eff_effect.toggle_keys.add().key = 'F7'
shortcut=runtime.shortcut_ui
scene=bpy.context.scene
for kind,target,trigger,verb in (
        ('ANIMATION',clip.identity,'press','play'),
        ('EFFECT',root['eff_effect_id'],'press','show'),
        ('ANIMATION',clip.identity,'release','stop'),
        ('EFFECT',root['eff_effect_id'],'release','hide')):
    item=scene.eiem_shortcut_commands.add()
    item.key,item.kind,item.target,item.trigger='F8',kind,target,trigger
    setattr(item,'animation' if kind=='ANIMATION' else 'effect',verb)
assert bpy.ops.eiem.shortcut_command(key='F8',index=1,move=-1)=={'FINISHED'}
assert [row[2] for row in shortcut.export_actions(scene)]==['show','play','stop','hide']
editor.ExportBatch([root],destination).run()
modules,_=runtime.native_export.pack_modules()
animation_library=runtime.shared_resources.native_tool_file('eff_author_assets.dll')
manifest=modules['author_format3'].read_format3_directory(destination,animation_library)
assert manifest['modType']=='effect' and any(p.endswith('.effanim') for p in manifest['_files'])
assert not any(p.endswith('.ab') for p in manifest['_files'])

def controls(directory):
    parser=configparser.ConfigParser(interpolation=None)
    parser.optionxform=str
    parser.read(directory/'mod.ini',encoding='utf-8')
    assert parser['Mod']['script_version']=='1'
    mount=next(s for s in parser.sections() if s.startswith('AttachEffect'))
    clip=next(s.removeprefix('Animation') for s in parser.sections() if s.startswith('Animation'))
    return parser,parser[mount]['variable'],clip

ini,variable,clip_id=controls(destination)
assert ini['Constants']['persist '+variable]=='0'
assert ini['ActionShortcut1']['code'].split()==[variable,'=','1','play',clip_id]
assert ini['ActionShortcut2']['code'].split()==['stop',clip_id,variable,'=','0']
assert ini['EventShortcut1']['trigger']=='press' and ini['EventShortcut2']['trigger']=='release'
try:
    modules['author_format3']._shortcut_program_source(shortcut.export_actions(scene),
        dict(animation_groups={clip_id:clip.identity},effects={}),{},set())
    raise AssertionError('Partial shortcut target selection was accepted')
except ValueError as error:
    assert '操作目标未全部导出' in str(error)
runtime.import_package(destination)
roots=[o for o in bpy.data.objects if o.get('eff_effect_document') and o!=root]
assert len(roots)==1 and roots[0].eff_effect.mount
assert not roots[0].eff_effect.start_visible
restored=roots[0].eff_effect.mount
assert restored.animation_data and restored.eiem_bone_animations
assert restored.eiem_bone_animations[0].autoplay
restored_actions=[item for item in scene.eiem_shortcut_commands if item.scope]
assert len(restored_actions)==4
assert restored_actions[0].target==roots[0]['eff_effect_id']
assert restored_actions[1].target==restored.eiem_bone_animations[0].identity
state=json.loads(next(c['eiem_controls_ini_json'] for c in scene.collection.children_recursive
                       if c.get('eiem_import_id')==restored_actions[0].scope
                       and 'eiem_controls_ini_json' in c))
assert not state['program_source'] and not any(row['key']=='F7' for row in state['bindings'])
assert [item.key for item in roots[0].eff_effect.toggle_keys]==['F7']
roots[0].eff_effect.toggle_keys[0].key='F9'
restored_actions[1].animation='pause'
second=destination.with_name(destination.name+'-edited')
editor.ExportBatch(roots,second).run()
ini,variable,clip_id=controls(second)
assert ini['ActionShortcut1']['code'].split()==[variable,'=','1','pause',clip_id]
assert len([section for section in ini.sections() if section.startswith('EventShortcut')])==2
assert [row['key'] for section,row in ini.items() if section.startswith('KeyRuntime')]==['F9']

expected=shortcut.export_actions(scene)
addon.unregister()
addon.register()
assert shortcut.export_actions(scene)==expected
print('PASS real EFFFX -> standalone Mod animated Empty -> editable author import:',destination)
