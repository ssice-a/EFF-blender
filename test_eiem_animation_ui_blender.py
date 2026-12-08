"""A native Action with KEY, OBJECT and MATERIAL slots uses one EFF action."""
import importlib
import copy
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import bpy

sys.path.insert(0,str(Path(__file__).parent.parent))
addon=importlib.import_module('Blender.eiem_blender_addon');addon.register()
model=addon.shape_animation
try:
    mesh=bpy.data.meshes.new('ActionFixture')
    mesh.from_pydata([(0,0,0),(1,0,0),(0,1,0)],[],[(0,1,2)])
    obj=bpy.data.objects.new('ActionFixture',mesh);bpy.context.collection.objects.link(obj)
    obj.data['eiem_section']='MeshFixture'
    obj.shape_key_add(name='Basis');key=obj.shape_key_add(name='Pulse')
    rig=bpy.data.objects.new('ActionRig',bpy.data.armatures.new('ActionRig'))
    bpy.context.collection.objects.link(rig);bpy.context.view_layer.objects.active=rig
    rig.select_set(True);bpy.ops.object.mode_set(mode='EDIT')
    bone=rig.data.edit_bones.new('Root');bone.head=(0,0,0);bone.tail=(0,0,1)
    bpy.ops.object.mode_set(mode='OBJECT')
    material=bpy.data.materials.new('ActionMaterial');mesh.materials.append(material)
    material['eiem_source']='assets/fixture.mat'
    material['eiem_float._EmissionBrightness']='1'
    value=material.eiem_editor_values.add();value.name=value.key='eiem_float._EmissionBrightness'
    action=bpy.data.actions.new('MixedAction')
    targets=[(obj.data.shape_keys,'KEY'),(rig,'OBJECT'),(material,'MATERIAL')]
    for target,id_type in targets:
        target.animation_data_create();target.animation_data.action=action
        target.animation_data.action_slot=action.slots.new(id_type=id_type,name=target.name)
    for frame,number in ((1,0.0),(16,1.0),(31,0.0)):
        key.value=number;key.keyframe_insert('value',frame=frame)
        rig.pose.bones['Root'].location.x=number
        rig.pose.bones['Root'].keyframe_insert('location',frame=frame)
        value.scalar=number;value.keyframe_insert('scalar',frame=frame)
    for other in bpy.context.selected_objects:other.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active=obj;bpy.context.scene.render.fps=30
    assert not model.all_groups() and not bpy.context.scene.eiem_shortcut_commands
    assert model.animation_ui.action_has_keys(action)
    assert not model.animation_ui.action_has_keys(bpy.data.actions.new('Empty Action'))
    assert bpy.ops.eiem.animation(operation='ATTACH_SELECTED')=={'FINISHED'}
    clip=model.active_clip(bpy.context);identity=clip.identity
    assert model.create_action([rig]).identity==identity
    assert len(model.all_groups())==1
    assert not bpy.context.scene.eiem_shortcut_commands
    switch = addon.create_switch_group('Mixed Action Switch', 'F8', [obj])
    assert bpy.ops.eiem.shortcut_command(kind='ANIMATION', target=identity)=={'FINISHED'}
    command, = bpy.context.scene.eiem_shortcut_commands
    assert command.group == switch and command.kind == 'ANIMATION' and command.target == identity
    clip.enabled = False
    assert not addon.shortcut_ui.export_actions(bpy.context.scene, active_groups=[switch])
    clip.enabled = True
    assert clip.label=='MixedAction' and (clip.start,clip.end)==(1,31)
    assert {row['kind'] for row in model.action_channels(identity)}=={'SHAPE','BONE','MATERIAL'}
    assert {row['action'] for row in model.action_channels(identity)}=={action}
    extra=bpy.data.objects.new('ExtraOwner',mesh.copy());bpy.context.collection.objects.link(extra)
    extra.data.eiem_shape_animations.clear()
    extra_material=material.copy();extra_material.eiem_material_animations.clear()
    extra.data.materials.clear();extra.data.materials.append(extra_material)
    with patch.object(addon.material_animation,'import_action',side_effect=ValueError('injected import failure')):
        try:model.create_action([extra]);raise AssertionError('Partial mixed action committed')
        except ValueError as error:assert str(error)=='injected import failure'
    assert not extra.data.eiem_shape_animations and not extra_material.eiem_material_animations
    extra_mesh=extra.data;bpy.data.objects.remove(extra,do_unlink=True)
    bpy.data.meshes.remove(extra_mesh);bpy.data.materials.remove(extra_material)
    assert len(model.all_groups())==1 and len(model.action_channels(identity))==3
    clip.hotkey='F6';clip.sample_rate=30;clip.autoplay=True
    for row in model.action_channels(identity):
        assert row['clip'].hotkey=='F6' and row['clip'].autoplay and row['clip'].sample_rate==30
    before=len(model.action_channels(identity))
    assert bpy.ops.eiem.animation(operation='ADD')=={'FINISHED'}
    assert len(model.action_channels(identity))==before

    shapes=model.export_clips(obj,addon)
    bones=model.export_bone_clips(rig,addon,'FixtureSkeleton')
    materials=addon.material_animation.export_clips(material,'MaterialFixture',addon)
    assert len(shapes)==len(bones)==len(materials)==1
    assert {row['id'] for row in shapes+bones+materials}=={identity}
    assert {row['key'] for row in shapes+bones+materials}=={'F6'}
    assert {row['duration'] for row in shapes+bones+materials}=={1.0}
    from nativepack import author_format3
    part=dict(partId='Fixture',object=obj.name,visibilityBindings=[],shapeAnimations=shapes,
        shapeControls=[dict(enabled=True,identity='Pulse',shape='Pulse',variable='$pulse',
            label='Pulse',default=0,minimum=0,maximum=1,hotkey_increase='',hotkey_decrease='',hotkey_speed=1)])
    state=author_format3._controls_resource('MixedActionMod',[part],[],materials,[],
        bone_animations=bones,return_state=True)
    assert list(state['animations'])==[identity]
    runtime=state['animations'][identity]
    assert len(runtime['tracks'])==2 and len(runtime['boneTracks'])==1
    assert {len(samples) for samples in runtime['tracks'].values()}=={31}
    duplicate=copy.deepcopy(part);duplicate['partId']='OtherImport'
    duplicate['shapeAnimations'][0]['_groupIdentity']='another-import-group'
    try:
        author_format3._controls_resource('MixedActionMod',[part,duplicate],[],[],[],return_state=True)
        raise AssertionError('Independent imported groups silently merged by runtime ID')
    except ValueError as error:
        assert 'independent Animation groups' in str(error)

    class Layout:
        def __init__(self):self.properties=[];self.operators=[];self.labels=[]
        def row(self,**kwargs):return self
        def box(self):return self
        def menu(self,*args,**kwargs):pass
        def label(self,**kwargs):self.labels.append(kwargs.get('text',''))
        def separator(self):pass
        def operator(self,name,**kwargs):
            value=SimpleNamespace();self.operators.append((name,value));return value
        def prop(self,data,name,**kwargs):
            getattr(data,name);assert name in data.bl_rna.properties
            self.properties.append(name)
    layout=Layout()
    with patch.object(model,'action_channels',side_effect=AssertionError('Panel enumerated Action channels')):
        model.animation_ui.draw_clip(layout,bpy.context,model,clip)
    assert 'hotkey' not in layout.properties
    assert all(name in {'eiem.animation','eiem.animation_preview'}
               for name,_ in layout.operators)
    assert any(name=='eiem.animation_preview' for name,_ in layout.operators)
    assert any(name=='eiem.animation' and getattr(op,'operation',None)=='EDIT' for name,op in layout.operators)
    assert any(name=='eiem.animation' and getattr(op,'operation',None)=='ADD' for name,op in layout.operators)
    assert not any('通道' in label for label in layout.labels)
    assert 'eiem_animation_show_channels' not in layout.properties
    model.bone_member_clip(identity,rig).game_clock=True
    mixed_layout=Layout()
    model.animation_ui.draw_clip(mixed_layout,bpy.context,model,clip)
    assert 'game_clock' in mixed_layout.properties
    assert any('关闭「跟随游戏动作」' in label for label in mixed_layout.labels)
    model.bone_member_clip(identity,rig).game_clock=False
    assert not hasattr(bpy.types,'EFF_PT_material_animation')
    assert not hasattr(bpy.types,'EFF_OT_material_animation')
    assert not hasattr(bpy.types,'EFF_OT_animation_material_import')

    # A later import validation failure must not partially add shape channels.
    unbound=bpy.data.objects.new('InvalidShape',bpy.data.meshes.new('InvalidShape'))
    bpy.context.collection.objects.link(unbound)
    unbound.data.from_pydata([(0,0,0),(1,0,0),(0,1,0)],[],[(0,1,2)])
    unbound.shape_key_add(name='Basis');bad=unbound.shape_key_add(name='Bad')
    bad.keyframe_insert('value',frame=1);bad.value=1;bad.keyframe_insert('value',frame=31)
    bad_animation=unbound.data.shape_keys.animation_data
    model.curves(bad_animation.action,bad_animation.action_slot.handle)[0].data_path='key_blocks["Missing"].value'
    try:model.add_action_channels(clip,[obj,unbound]);raise AssertionError('Invalid shape binding accepted')
    except ValueError:pass
    assert len(model.action_channels(identity))==before

    # Removing an editor track keeps its source keys and native Action slots.
    assert bpy.ops.eiem.animation(operation='REMOVE_CHANNEL',kind='MATERIAL',
        owner_name=material.name,channel_name='_EmissionBrightness')=={'FINISHED'}
    assert not material.eiem_material_animations
    assert len(addon.material_animation.action_curves(material))==1
    assert bpy.ops.eiem.animation(operation='ADD')=={'FINISHED'}
    assert len(model.action_channels(identity))==before
    assert bpy.ops.eiem.animation(operation='PACKAGE', identity=identity)=={'FINISHED'}
    scene = bpy.context.scene
    other_scene = bpy.data.scenes.new('Other package')
    for package_scene in (scene, other_scene):
        if package_scene == other_scene:
            entry = package_scene.eiem_export_entries.add()
            entry.kind, entry.animation_id = 'ANIMATION', identity
        entry = package_scene.eiem_export_entries.add()
        entry.kind, entry.animation_id = 'ANIMATION', 'OtherAction'
        package_scene.eiem_export_entry_index = len(package_scene.eiem_export_entries) - 1
    assert bpy.ops.eiem.animation(operation='REMOVE')=={'FINISHED'}
    for package_scene in (scene, other_scene):
        assert [entry.animation_id for entry in package_scene.eiem_export_entries
                if entry.kind == 'ANIMATION'] == ['OtherAction']
        assert package_scene.eiem_export_entries[package_scene.eiem_export_entry_index].animation_id == 'OtherAction'
    assert {entry.object for entry in scene.eiem_export_entries if entry.object} == {obj, rig}
    scene.eiem_export_entries.clear()
    assert not model.all_groups() and action in bpy.data.actions.values()
    assert all(target.animation_data.action==action for target,_ in targets)

    # Importing a listed Action binds every supported slot in a single step.
    assert not bpy.context.scene.eiem_shortcut_commands
    assert bpy.ops.eiem.animation(operation='IMPORT',action_name=action.name,switch_group=switch.name)=={'FINISHED'}
    assert {row['kind'] for row in model.action_channels(model.active_clip(bpy.context).identity)}=={'SHAPE','BONE','MATERIAL'}
    extra=obj.shape_key_add(name='Extra')
    extra.keyframe_insert('value',frame=1);extra.value=1;extra.keyframe_insert('value',frame=31)
    assert bpy.ops.eiem.animation(operation='ADD')=={'FINISHED'}
    channels=model.action_channels(model.active_clip(bpy.context).identity)
    assert [row['name'] for row in channels if row['kind']=='SHAPE']==['Pulse','Extra']
    # A second take can reuse the lead Action with a different participant Action.
    partner=bpy.data.objects.new('Partner',rig.data.copy());bpy.context.collection.objects.link(partner)
    bpy.context.view_layer.update()
    partner.pose.bones['Root'].location.y=.5
    partner.pose.bones['Root'].keyframe_insert('location',frame=1)
    partner.pose.bones['Root'].location.y=1
    partner.pose.bones['Root'].keyframe_insert('location',frame=31)
    partner_action=partner.animation_data.action
    original=model.active_clip(bpy.context).identity
    for selected in bpy.context.selected_objects:selected.select_set(False)
    rig.select_set(True);partner.select_set(True)
    bpy.context.view_layer.objects.active=rig
    assert bpy.ops.eiem.animation(operation='ATTACH_SELECTED', switch_group=switch.name)=={'FINISHED'}
    first=model.active_clip(bpy.context)
    assert first.identity!=original and model.source_actions(first.identity)=={action,partner_action}
    first.hotkey='F7'
    partner.animation_data.action=None
    partner.pose.bones['Root'].location.y=-.5
    partner.pose.bones['Root'].keyframe_insert('location',frame=1)
    partner.pose.bones['Root'].location.y=-1
    partner.pose.bones['Root'].keyframe_insert('location',frame=31)
    alternative=partner.animation_data.action
    assert bpy.ops.eiem.animation(operation='ATTACH_SELECTED', switch_group=switch.name)=={'FINISHED'}
    second=model.active_clip(bpy.context);second.hotkey='F7'
    assert second.identity!=first.identity
    assert model.source_actions(second.identity)=={action,alternative}
    assert model.source_actions(first.identity)=={action,partner_action}
    assert len(model.all_groups())==3
    lead_skeleton,partner_skeleton='Lead','Partner'
    records={rig:addon.skeleton_author_nodes(rig),partner:addon.skeleton_author_nodes(partner)}
    export=addon.eiem_animation_mod.Export(obj,'',True)
    tracks,_,_=export.compile(addon,[],rig,records,{rig:lead_skeleton,partner:partner_skeleton},True)
    state=author_format3._controls_resource('Takes',[],[],[],[],bone_animations=tracks,return_state=True)
    for clip in (first,second):
        result=state['animations'][clip.identity]
        assert result['key']=='F7' and result['clock']=='clip'
        assert {row['skeleton'] for row in result['boneTracks']}=={lead_skeleton,partner_skeleton}
    assert not any(row[0].startswith('KeyAnimation') for row in state['bindings'])
    for identity in [entry.identity for entry in model.all_groups()]:
        model.remove_group(identity)
    assert rig.animation_data.action and partner.animation_data.action
    try:
        export.compile(addon,[],rig,records,{rig:lead_skeleton,partner:partner_skeleton},True)
        raise AssertionError('Unlisted Action was exported from the selected rigs')
    except ValueError as error:
        assert '加入并启用' in str(error)
    print('PASS animation groups: reuse the lead Action with alternative partner Actions and compile both shared-key takes')
finally:addon.unregister()
