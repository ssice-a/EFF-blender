"""Shared animation clips and channel adapters for EFF actions."""
import math
import json
import re
import uuid
import sys
from types import SimpleNamespace
import bpy
from mathutils import Matrix, Quaternion, Vector
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
if __package__:
    from . import eiem_animation_ui as animation_ui, eiem_face_rig, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_animation_ui as animation_ui
    import eiem_face_rig
    import eiem_vmd_face
    import eiem_vmd_retarget

SHARED_FIELDS=('label','enabled','start','end','loop','autoplay','speed','speed_variable','sample_rate','hotkey')
_syncing=False

def runtime_identity(clip):
    return getattr(clip,'runtime_id','') or clip.identity


def exported_group_labels(*clip_sets):
    return {clip['_groupIdentity']: clip['label'] or clip['_groupIdentity']
            for clips in clip_sets for clip in clips if clip.get('_groupIdentity')}


def group_settings(clip):
    return dict(((field,getattr(clip,field)) for field in SHARED_FIELDS),
                runtime_id=runtime_identity(clip))


def import_group_ids(collection, identities):
    """One import scope shares groups across adapters, isolated from other Mods."""
    mapping=json.loads(collection.get('eiem_animation_groups_json','{}'))
    scope=collection.get('eiem_import_id','') or collection.get('eiem_animation_scope','')
    if not scope:
        scope=uuid.uuid4().hex;collection['eiem_animation_scope']=scope
    used={clip.identity for clip in all_groups()} | set(mapping.values())
    for original in identities:
        if original in mapping:continue
        identity=original;suffix=2
        if identity in used:identity=original+'__'+scope[:8]
        stem=identity
        while identity in used:
            identity=stem+'_'+str(suffix);suffix+=1
        mapping[original]=identity;used.add(identity)
    collection['eiem_animation_groups_json']=json.dumps(mapping)
    return mapping


def sync_settings(clip, context):
    """Keep a shared group editable from any member without sharing its Action."""
    global _syncing
    if _syncing or not clip.identity: return
    _syncing=True
    try:
        clip.name=clip.label
        for mesh in bpy.data.meshes:
            for other in getattr(mesh,'eiem_shape_animations',()):
                if other.identity!=clip.identity or other.as_pointer()==clip.as_pointer(): continue
                for field in SHARED_FIELDS: setattr(other,field,getattr(clip,field))
                other.name=clip.label
        for obj in bpy.data.objects:
            for other in getattr(obj,'eiem_bone_animations',()):
                if other.identity!=clip.identity or other.as_pointer()==clip.as_pointer(): continue
                for field in SHARED_FIELDS: setattr(other,field,getattr(clip,field))
                other.name=clip.label
        for material in bpy.data.materials:
            for other in getattr(material,'eiem_material_animations',()):
                if other.identity!=clip.identity or other.as_pointer()==clip.as_pointer(): continue
                for field in SHARED_FIELDS: setattr(other,field,getattr(clip,field))
                other.name=clip.label
    finally: _syncing=False

def group_members(identity):
    """One member per Mesh datablock; linked Object instances share its tracks."""
    members=[];seen=set()
    for obj in sorted(bpy.data.objects,key=lambda o:o.name):
        if obj.type!='MESH' or obj.data.as_pointer() in seen: continue
        seen.add(obj.data.as_pointer())
        clips=[c for c in getattr(obj.data,'eiem_shape_animations',()) if c.identity==identity]
        if len(clips)>1: raise ValueError('网格包含重复播放组：'+obj.name)
        if clips: members.append((obj,clips[0]))
    return members

def bone_group_members(identity):
    members=[]
    for obj in sorted(bpy.data.objects,key=lambda o:o.name):
        if obj.type not in {'ARMATURE','EMPTY','CAMERA'}: continue
        clips=[c for c in getattr(obj,'eiem_bone_animations',()) if c.identity==identity]
        if len(clips)>1: raise ValueError('对象包含重复播放组：'+obj.name)
        if clips: members.append((obj,clips[0]))
    return members

def object_materials(obj):
    if obj.type == 'MESH':
        yield from (slot.material for slot in obj.material_slots if slot.material)
        for switch in obj.eiem_material_switches:
            yield from (option.material for option in switch.options if option.material)


def export_member_objects(scene, identity):
    """Find scene meshes, rigs and effects that carry this animation."""
    shapes = {obj.data for obj, _ in group_members(identity)}
    bones = {obj for obj, _ in bone_group_members(identity)}
    materials = {material for material, _ in material_group_members(identity)}
    objects = set()
    for obj in scene.objects:
        root = _addon.effect_editor.root_of(obj)
        if obj in bones:
            objects.add(root or obj)
        if obj.type != 'MESH' or root:
            continue
        if obj.data in shapes or obj.find_armature() in bones:
            objects.add(obj)
        elif materials.intersection(object_materials(obj)):
            used_slots = {poly.material_index for poly in obj.data.polygons}
            if any(index < len(obj.material_slots) and obj.material_slots[index].material in materials
                   for index in used_slots) or any(
                       switch.slot_index in used_slots and any(option.material in materials for option in switch.options)
                       for switch in obj.eiem_material_switches):
                objects.add(obj)
    return objects


def all_groups(scene=None):
    objects = bpy.data.objects if scene is None else scene.objects
    meshes = bpy.data.meshes if scene is None else {obj.data for obj in objects if obj.type == 'MESH'}
    materials = bpy.data.materials if scene is None else {
        material for obj in objects for material in object_materials(obj)
    }
    groups={}
    for mesh in meshes:
        for clip in getattr(mesh,'eiem_shape_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    for obj in objects:
        for clip in getattr(obj,'eiem_bone_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    for material in materials:
        for clip in getattr(material,'eiem_material_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    return sorted(groups.values(),key=lambda c:(c.label.casefold(),c.identity))

def material_group_members(identity):
    return [(material,clip) for material in sorted(bpy.data.materials,key=lambda item:item.name.casefold())
            for clip in getattr(material,'eiem_material_animations',()) if clip.identity==identity]


def material_group_tracks(identity, members):
    for material in dict.fromkeys(material for material, _ in members):
        for member, track in _addon.material_animation.action_tracks(
                material, strict=False, animation_ids={identity}):
            yield material, member, track


def source_actions(identity):
    actions={clip.action for _owner,clip in group_members(identity)+bone_group_members(identity)
             if clip.action}
    actions.update(action for material,clip in material_group_members(identity)
                   if (binding:=_addon.material_animation.resolve_source_action(material,clip))
                   and (action:=binding[0]))
    return actions

def face_curves(obj,clip):
    return (eiem_vmd_face.native_curves(curves(clip.action,clip.slot_handle,'OBJECT'))
            if obj.type=='ARMATURE' and not getattr(clip,'shared_bone_slot',False) else {})

def action_channels(identity):
    """Project actual Action channels, without maintaining a second channel list."""
    rows=[]
    for kind,members in (('SHAPE',group_members(identity)),('BONE',bone_group_members(identity))):
        for owner,clip in members:
            if not clip.action or (kind=='SHAPE' and not owner.data.shape_keys):continue
            found=shape_curves(owner,clip) if kind=='SHAPE' else bone_curves(owner,clip)
            for name in found:
                rows.append(dict(kind=kind,owner=owner,clip=clip,name=name,action=clip.action))
            if kind=='BONE':
                for name in face_curves(owner,clip):
                    rows.append(dict(kind='FACE',owner=owner,clip=clip,name=name,action=clip.action))
    for material,clip,track in material_group_tracks(identity,material_group_members(identity)):
        name=track['source_key'].split('.',1)[-1] or track['property']
        binding=_addon.material_animation.resolve_source_action(material,clip)
        rows.append(dict(kind='MATERIAL',owner=material,clip=clip,name=name,
                         action=binding[0] if binding else None))
    return rows

def selected_channel_plan(objects,identity='',source_action=None):
    """Validate all selected channel sources before changing any animation."""
    from . import eiem_effect_mounts

    objects=list(objects);plan=[]
    shape_members={owner.data.as_pointer():clip for owner,clip in group_members(identity)} if identity else {}
    bone_members={owner.as_pointer():clip for owner,clip in bone_group_members(identity)} if identity else {}
    for obj in unique_meshes(objects):
        keys=obj.data.shape_keys;animation=keys.animation_data if keys else None
        if (animation and animation.action
                and (source_action is None or animation.action==source_action)):
            descriptor=current_descriptor(obj,allow_external=True)
            existing=shape_members.get(obj.data.as_pointer())
            if existing and (existing.action!=descriptor[0].action or existing.slot_handle!=descriptor[0].slot_handle):
                raise ValueError(obj.name+' 在此动画组已有其他形态键 Action')
            added=[name for name in descriptor[1] if existing is None or
                   name not in {channel.name for channel in existing.channels}]
            if not added:continue
            plan.append(dict(kind='SHAPE',owner=obj,descriptor=descriptor,
                             existing=existing,new_channels=added,
                             action=descriptor[0].action,start=descriptor[2],end=descriptor[3]))
    for obj in dict.fromkeys(objects):
        if obj.get('eiem_face_picker'):
            continue
        animation=obj.animation_data
        if ((obj.type in {'ARMATURE', 'CAMERA'} or eiem_effect_mounts.eligible(obj))
                and animation and animation.action
                and (source_action is None or animation.action==source_action)):
            descriptor=current_bone_descriptor(obj)
            existing=bone_members.get(obj.as_pointer())
            if existing and (existing.action!=descriptor[0].action or existing.slot_handle!=descriptor[0].slot_handle):
                raise ValueError(obj.name+' 在此动画组已有其他骨骼 Action')
            added=[name for name in descriptor[1] if existing is None or
                   name not in {channel.name for channel in existing.channels}]
            if not added:continue
            plan.append(dict(kind='BONE',owner=obj,descriptor=descriptor,
                             existing=existing,new_channels=added,
                             action=descriptor[0].action,start=descriptor[2],end=descriptor[3]))
    materials = (bpy.data.materials if source_action is not None else
                 {material for obj in objects for material in object_materials(obj)})
    for material in sorted(materials,key=lambda item:item.name.casefold()):
        if not material.animation_data or not material.animation_data.action:continue
        if source_action is not None and material.animation_data.action!=source_action:continue
        tracks=_addon.material_animation.discover_action_tracks(material)
        linked = {clip.property for clip in material.eiem_material_animations
                  if clip.identity == identity and clip.linked_source}
        if conflict := next((track['property'] for track in tracks if track['property'] in linked), None):
            raise ValueError(material.name + ' 已共享 ' + conflict + '，请先移除此参数的共享绑定')
        existing={(clip.source_path,clip.property) for clip in material.eiem_material_animations
                  if clip.identity==identity
                  and not clip.linked_source
                  and _addon.material_animation.resolve_source_action(material,clip)==(
                      material.animation_data.action,
                      getattr(material.animation_data.action_slot,'handle',0))}
        tracks=[track for track in tracks if
                (next(iter(track['curves'].values())).data_path,track['property']) not in existing]
        frames=[point.co.x for track in tracks for curve in track['curves'].values()
                for point in curve.keyframe_points]
        if frames:
            plan.append(dict(kind='MATERIAL',owner=material,tracks=tracks,
                             action=material.animation_data.action,start=min(frames),end=max(frames)))
    return plan

def apply_channel_plan(plan,identity,settings):
    """Commit mixed channel contributions together, retaining source Actions."""
    global _syncing
    previous_syncing=_syncing;saved=[];saved_channels=[];_syncing=True
    try:
        for row in plan:
            owner=row['owner'];kind=row['kind']
            if row.get('existing') is not None:
                clip=row['existing'];saved_channels.append((clip,len(clip.channels)))
                for name in row['new_channels']:
                    channel=clip.channels.add();channel.name=name;channel.enabled=True
                continue
            container=owner.data if kind=='SHAPE' else owner
            attr={'SHAPE':'eiem_shape_animations','BONE':'eiem_bone_animations',
                  'MATERIAL':'eiem_material_animations'}[kind]
            index_attr={'SHAPE':'eiem_shape_animation_index','BONE':'eiem_bone_animation_index',
                        'MATERIAL':'eiem_material_animation_index'}[kind]
            clips=getattr(container,attr)
            saved.append((container,attr,len(clips),index_attr,getattr(container,index_attr)))
            if kind=='SHAPE':append_member(owner,identity,row['descriptor'],settings)
            elif kind=='BONE':
                action=row['descriptor'][0]
                previous=next((member for member in clips if member.action==action.action and
                               member.slot_handle==action.slot_handle),None)
                clip=append_bone_member(owner,identity,row['descriptor'],settings)
                if previous is not None:
                    clip.game_clock=previous.game_clock
                    clip.face_avatar_path=previous.face_avatar_path
                if row.get('shared_bone'):
                    clip.shared_bone_slot = True
                    clip.game_clock = row['source_game_clock']
            elif kind=='MATERIAL':
                if 'source' in row:
                    for source_clip, track in row['tracks']:
                        _addon.material_animation.add_linked_track(
                            owner,row['source'],source_clip,track,identity,settings)
                else:
                    _addon.material_animation.import_action(owner,identity,settings,tracks=row['tracks'])
        return sum(len(row['tracks']) if row['kind']=='MATERIAL' else len(row['new_channels'])
                   for row in plan)
    except Exception:
        for clip,count in reversed(saved_channels):
            while len(clip.channels)>count:clip.channels.remove(len(clip.channels)-1)
        for container,attr,count,index_attr,index in reversed(saved):
            clips=getattr(container,attr)
            while len(clips)>count:clips.remove(len(clips)-1)
            setattr(container,index_attr,index)
        raise
    finally:_syncing=previous_syncing

def create_action(objects,source_action=None,*,new_group=False):
    plan=selected_channel_plan(objects,source_action=source_action)
    if not plan:raise ValueError('请将 Action 绑定到骨架、形态键、EFF 材质或特效挂点，并确认有可导出的关键帧')
    if new_group:return create_action_from_plan(plan)
    actions={row['action'] for row in plan}
    existing=[clip for clip in all_groups() if actions & source_actions(clip.identity)]
    if len(existing)>1:raise ValueError('所选 Action 已属于多个动画组，请先选择要添加到的动画组')
    if existing:
        clip=existing[0]
        plan=selected_channel_plan(objects,clip.identity,source_action=source_action)
        if plan:apply_channel_plan(plan,clip.identity,group_settings(clip))
        return clip
    return create_action_from_plan(plan)


def create_action_from_plan(plan,sample_rate=60,frame_range=None):
    name=plan[0]['action'].name
    stem=re.sub(r'[^A-Za-z0-9_]','_',name).strip('_') or 'Action'
    if stem[0].isdigit():stem='Action_'+stem
    used={clip.identity for clip in all_groups()};identity=stem;suffix=2
    while identity in used:identity=stem+'_'+str(suffix);suffix+=1
    start,end=frame_range or (min(row['start'] for row in plan),max(row['end'] for row in plan))
    if not frame_range or end<=start:end=max(end,start+1)
    settings=dict(label=name,enabled=True,start=start,end=end,
                  loop=True,autoplay=False,speed=1,speed_variable='',sample_rate=sample_rate,hotkey='')
    apply_channel_plan(plan,identity,settings)
    return next(clip for clip in all_groups() if clip.identity==identity)

def add_action_channels(clip,objects):
    plan=selected_channel_plan(objects,clip.identity)
    if not plan:return 0
    return apply_channel_plan(plan,clip.identity,group_settings(clip))


def target_sources(identity, kind):
    if kind == 'MATERIAL':
        members = ((material, member) for material, member in material_group_members(identity)
                   if not member.linked_source)
    elif kind == 'SHAPE':
        members = group_members(identity)
    else:
        members = ((obj, member) for obj, member in bone_group_members(identity)
                   if obj.type == 'ARMATURE')
    return {owner.name: owner for owner, _ in members}


def source_material_tracks(material, identity):
    return _addon.material_animation.action_tracks(
        material, strict=False, animation_ids={identity}, include_linked=False)


def bind_selected_targets(clip, kind, source, objects, *, parameter=''):
    """Fan out one existing source slot/parameter to compatible selected targets."""
    identity = clip.identity
    plan, skipped = [], {}
    if kind == 'MATERIAL':
        animation = _addon.material_animation
        tracks = [(member, track) for member, track in source_material_tracks(source, identity)
                  if not parameter or parameter == track['property']]
        if not tracks:
            raise ValueError('源材质没有可共享的参数曲线')
        targets = {material for obj in objects for material in object_materials(obj)}
        targets.discard(source)
        for material in sorted(targets, key=lambda item: item.name.casefold()):
            if not material.is_editable:
                skipped[material.name] = '只读'
                continue
            occupied = {member.property for member in material.eiem_material_animations
                        if member.identity == identity}
            occupied.update(track['property'] for _, track in animation.action_tracks(
                material, strict=False, animation_ids={identity}))
            matching = [(member, track) for member, track in tracks
                        if track['property'] not in occupied and animation.linked_target_track(material, track)]
            if matching:
                plan.append(dict(kind=kind, owner=material, source=source, tracks=matching))
            else:
                skipped[material.name] = '无匹配参数或已有轨道'
    else:
        members = dict(group_members(identity) if kind == 'SHAPE' else bone_group_members(identity))
        member = members.get(source)
        if not member or not member.action:
            raise ValueError('源目标没有可共享的 Action')
        targets = unique_meshes(objects) if kind == 'SHAPE' else [
            obj for obj in dict.fromkeys(objects) if obj.type == 'ARMATURE']
        existing = {obj.data if kind == 'SHAPE' else obj for obj in members}
        for obj in targets:
            container = obj.data if kind == 'SHAPE' else obj
            if obj == source or (kind == 'SHAPE' and obj.data == source.data):
                continue
            if container in existing or not container.is_editable or (
                    kind == 'SHAPE' and obj.data.shape_keys and not obj.data.shape_keys.is_editable):
                skipped[obj.name] = '已有轨道或只读'
                continue
            if kind == 'SHAPE':
                found = shape_curves(obj, member) if obj.data.shape_keys else {}
            else:
                found = bone_curves(obj, member)
                # The source slot is also used for Blender evaluation during
                # export. Reject inconsistent rotation modes instead of sampling
                # a different pose from the one displayed in EFF preview.
                if any(source.pose.bones.get(name)
                       and source.pose.bones[name].rotation_mode != obj.pose.bones[name].rotation_mode
                       and any(c.data_path.rpartition('.')[2].startswith('rotation_') for c in tracks)
                       for name, tracks in found.items()):
                    skipped[obj.name] = '同名骨骼的旋转模式不一致'
                    continue
                if has_game_bone_curves(obj, found) and not member.game_clock:
                    skipped[obj.name] = '目标含游戏骨骼，源轨道须启用「跟随游戏动作」'
                    continue
            if found:
                descriptor = (member, found, clip.start, clip.end)
                plan.append(dict(kind=kind, owner=obj, descriptor=descriptor,
                                 new_channels=list(found), shared_bone=kind == 'BONE',
                                 source_game_clock=getattr(member, 'game_clock', False)))
            else:
                skipped[obj.name] = '无匹配的形态键或骨骼'
    if not plan:
        details = '、'.join(f'{name}（{reason}）' for name, reason in skipped.items())
        raise ValueError('没有可绑定的新目标' + ('：' + details if details else '，请先选中目标对象'))
    return apply_channel_plan(plan, identity, group_settings(clip)), skipped


def bind_source_actions(identity, *, kind=None, owner_name=''):
    """Bind the editable source slots, independently of temporary playback."""
    planned=[]
    members=[(obj,clip) for obj,clip in bone_group_members(identity)]
    if owner_name:
        members = [(obj, clip) for obj, clip in members if kind in ('BONE', 'FACE') and obj.name == owner_name]
    members.extend((obj.data.shape_keys,clip) for obj,clip in group_members(identity)
                   if not owner_name or (kind == 'SHAPE' and obj.name == owner_name))
    for target,member in members:
        action=member.action
        slot=next((slot for slot in action.slots if slot.handle==member.slot_handle),None) if action else None
        if not target or not slot:raise ValueError('源 Action 或插槽已丢失')
        planned.append((target,action,slot))
    material_bindings={}
    for material,member,_ in material_group_tracks(identity,material_group_members(identity)):
        source = member.source_material if member.linked_source else material
        if owner_name and (kind != 'MATERIAL' or source.name != owner_name):
            continue
        action,handle=_addon.material_animation.resolve_source_action(material,member)
        binding=(action,handle)
        if material_bindings.setdefault(source,binding)!=binding:
            raise ValueError(source.name+' 在此组使用了多个源 Action 或插槽，请在材质上分别编辑')
    for material,(action,handle) in material_bindings.items():
        slot=next((slot for slot in action.slots if slot.handle==handle),None) if handle else None
        if not slot and not hasattr(action,'fcurves'):
            raise ValueError(material.name+' 的源 Action 插槽已丢失')
        planned.append((material,action,slot))
    if not planned:raise ValueError('此组没有可编辑的源 Action')
    for target,action,slot in planned:
        animation=target.animation_data_create()
        animation.action=action
        if slot:animation.action_slot=slot


def focus_target(context, kind, owner_name):
    """Select the source object so its keys are visible in Blender's Action Editor."""
    if kind == 'MATERIAL':
        material = bpy.data.materials.get(owner_name)
        if material is None:
            raise ValueError('源材质已删除')
        current = context.view_layer.objects.active
        candidates = sorted(context.view_layer.objects, key=lambda obj: (obj != current, obj.name))
        for obj in candidates:
            if obj.type != 'MESH' or not obj.visible_get():
                continue
            index = next((i for i, slot in enumerate(obj.material_slots) if slot.material == material), -1)
            if index >= 0:
                obj.active_material_index = index
                break
        else:
            raise ValueError('请在当前视图显示一个实际使用源材质的网格')
    elif kind == 'SHAPE':
        original = bpy.data.objects.get(owner_name)
        obj = next((obj for obj in context.view_layer.objects
                    if original and obj.type == 'MESH' and obj.data == original.data
                    and obj.visible_get()), None)
    else:
        obj = context.view_layer.objects.get(owner_name)
    if obj is None or not obj.visible_get():
        raise ValueError('请先在当前视图显示源目标')
    obj.select_set(True)
    context.view_layer.objects.active = obj

def action_source_objects(action):
    """Find real users of an Action; resolving bindings is an explicit UI action."""
    result=[]
    for obj in bpy.data.objects:
        targets=[obj]
        if obj.type=='MESH':
            if obj.data.shape_keys:targets.append(obj.data.shape_keys)
        if any(target.animation_data and target.animation_data.action==action for target in targets):
            result.append(obj)
    return result

def remove_action_channel(identity,kind,owner_name,channel_name):
    if kind=='MATERIAL':
        material=bpy.data.materials.get(owner_name)
        if material is None:raise ValueError('通道材质已删除')
        if any(member.linked_source and member.source_material == material
               and member.property == channel_name for _, member in material_group_members(identity)):
            raise ValueError('其他材质正在使用该曲线，请先移除它们的绑定')
        _addon.material_animation.remove_track(material,identity,channel_name)
        return
    members=group_members(identity) if kind=='SHAPE' else bone_group_members(identity)
    owner,clip=next(((obj,clip) for obj,clip in members if obj.name==owner_name),(None,None))
    if clip is None:raise ValueError('动作通道已删除')
    if not channel_name:
        if kind == 'SHAPE':
            remove_member(owner, identity)
        else:
            remove_bone_member(owner, identity)
        return
    if kind=='FACE' and channel_name:
        if clip.action:
            target_path=eiem_vmd_face.control_path(channel_name)
            if hasattr(clip.action,'fcurves'):
                for curve in [c for c in clip.action.fcurves if c.data_path==target_path]:
                    clip.action.fcurves.remove(curve)
            else:
                slot=next((s for s in clip.action.slots if s.handle==clip.slot_handle and s.target_id_type=='OBJECT'),None)
                if slot is not None:
                    for layer in clip.action.layers:
                        for strip in layer.strips:
                            bag=strip.channelbag(slot) if hasattr(strip,'channelbag') else None
                            if bag:
                                for curve in [c for c in bag.fcurves if c.data_path==target_path]:
                                    bag.fcurves.remove(curve)
        index=next((i for i,item in enumerate(clip.channels) if item.name==channel_name),None)
        if index is not None:
            clip.channels.remove(index)
        if not bone_curves(owner,clip) and not face_curves(owner,clip):
            remove_bone_member(owner,identity)
        return
    index=next((i for i,item in enumerate(clip.channels) if item.name==channel_name),None)
    if index is None:raise ValueError('动作通道已删除')
    clip.channels.remove(index)
    if not clip.channels:
        if kind=='SHAPE':remove_member(owner,identity)
        else:remove_bone_member(owner,identity)


def active_clip(context, groups=None):
    groups=all_groups() if groups is None else groups
    identity=context.scene.eiem_animation_group
    for clip in groups:
        if clip.identity==identity: return clip
    obj=context.object
    if not identity and obj and obj.type=='MESH':
        clips=obj.data.eiem_shape_animations;index=obj.data.eiem_shape_animation_index
        if 0<=index<len(clips) and any(clip.identity==clips[index].identity for clip in groups):return clips[index]
    if not identity and obj and obj.type in {'ARMATURE','EMPTY','CAMERA'}:
        clips=obj.eiem_bone_animations;index=obj.eiem_bone_animation_index
        if 0<=index<len(clips) and any(clip.identity==clips[index].identity for clip in groups):return clips[index]
    return groups[0] if groups else None

def set_active_group(context,identity):
    if not any(c.identity==identity for c in all_groups()): raise ValueError('播放组已删除')
    context.scene.eiem_animation_group=identity

def member_clip(identity,obj):
    return next((c for c in obj.data.eiem_shape_animations if c.identity==identity),None)

def bone_member_clip(identity,obj):
    return next((c for c in obj.eiem_bone_animations if c.identity==identity),None)

def unique_meshes(objects):
    result=[];seen=set()
    for obj in objects:
        if obj.type!='MESH' or obj.data.as_pointer() in seen: continue
        seen.add(obj.data.as_pointer());result.append(obj)
    return result

def current_descriptor(obj, *, allow_external=False):
    if not allow_external and not obj.data.get('eiem_section'): raise ValueError(obj.name+' 没有 EFF 来源绑定')
    if obj.data.library: raise ValueError(obj.name+' 是只读链接网格，请先建立本地副本')
    keys=obj.data.shape_keys;animation=keys.animation_data if keys else None
    if not animation or not animation.action: raise ValueError(obj.name+'：请先给形态键权重插入关键帧')
    local=SimpleNamespace(action=animation.action,slot_handle=getattr(getattr(animation,'action_slot',None),'handle',0))
    found=shape_curves(obj,local)
    if not found: raise ValueError(obj.name+' 的当前 Action 没有形态键权重曲线')
    frames=[p.co.x for c in found.values() for p in c.keyframe_points]
    if not frames: raise ValueError(obj.name+' 的动作没有关键帧')
    return local,found,min(frames),max(frames)

def current_bone_descriptor(obj):
    if obj.type not in {'ARMATURE','EMPTY','CAMERA'} or (obj.type=='ARMATURE' and not obj.data.bones): raise ValueError(obj.name+' 不是有效骨架/挂点/相机')
    animation=obj.animation_data
    if not animation or not animation.action: raise ValueError(obj.name+'：请先给变换插入关键帧')
    local=SimpleNamespace(action=animation.action,
        slot_handle=getattr(getattr(animation,'action_slot',None),'handle',0))
    found=bone_curves(obj,local)
    if obj.type=='ARMATURE':
        found.update({name:[curve] for name,curve in
                      eiem_vmd_face.native_curves(curves(local.action,local.slot_handle,'OBJECT')).items()})
    if not found: raise ValueError(obj.name+' 的当前 Action 没有变换曲线')
    frames=[point.co.x for curves_for_bone in found.values()
            for curve in curves_for_bone for point in curve.keyframe_points]
    if obj.type=='CAMERA' and obj.data and obj.data.animation_data and obj.data.animation_data.action:
        cam_anim=obj.data.animation_data
        cam_slot=getattr(getattr(cam_anim,'action_slot',None),'handle',0)
        for curve in curves(cam_anim.action,cam_slot,'CAMERA'):
            frames.extend(point.co.x for point in curve.keyframe_points)
    if not frames: raise ValueError(obj.name+' 的动作没有关键帧')
    return local,found,min(frames),max(frames)

def append_member(obj,identity,descriptor,settings):
    clip=obj.data.eiem_shape_animations.add();clip.identity=identity
    clip.action=descriptor[0].action;clip.slot_handle=descriptor[0].slot_handle
    for field,value in settings.items(): setattr(clip,field,value)
    clip.name=clip.label
    for name in descriptor[1]: item=clip.channels.add();item.name=name;item.enabled=True
    obj.data.eiem_shape_animation_index=len(obj.data.eiem_shape_animations)-1
    return clip

def append_bone_member(obj,identity,descriptor,settings):
    clip=obj.eiem_bone_animations.add();clip.identity=identity
    clip.action=descriptor[0].action;clip.slot_handle=descriptor[0].slot_handle
    for field,value in settings.items(): setattr(clip,field,value)
    clip.name=clip.label
    for name in descriptor[1]: item=clip.channels.add();item.name=name;item.enabled=True
    obj.eiem_bone_animation_index=len(obj.eiem_bone_animations)-1
    return clip

def create_group(objects):
    global _syncing
    members=unique_meshes(objects)
    armatures=[];seen=set()
    for obj in objects:
        if obj.type in {'ARMATURE','EMPTY','CAMERA'} and obj.as_pointer() not in seen:
            seen.add(obj.as_pointer());armatures.append(obj)
    if not members and not armatures: raise ValueError('请选择带动画的网格、骨架、相机或挂点 Empty')
    # Validate the entire selection before touching any member's settings.
    shape_descriptors=[current_descriptor(o) for o in members]
    bone_descriptors=[current_bone_descriptor(o) for o in armatures]
    descriptors=shape_descriptors+bone_descriptors
    start=min(d[2] for d in descriptors);end=max(d[3] for d in descriptors)
    settings=dict(label=descriptors[0][0].action.name,enabled=True,start=start,end=max(end,start+1),loop=True,autoplay=False,speed=1,sample_rate=60,hotkey='')
    identity=uuid.uuid4().hex[:16];added=[];added_bones=[];_syncing=True
    try:
        for obj,descriptor in zip(members,shape_descriptors):
            added.append(obj);append_member(obj,identity,descriptor,settings)
        for obj,descriptor in zip(armatures,bone_descriptors):
            added_bones.append(obj);append_bone_member(obj,identity,descriptor,settings)
        if members:return members[0].data.eiem_shape_animations[-1]
        return armatures[0].eiem_bone_animations[-1]
    except Exception:
        for obj in added: remove_member(obj,identity)
        for obj in added_bones: remove_bone_member(obj,identity)
        raise
    finally: _syncing=False

def add_members(clip,objects):
    global _syncing
    current={o.data.as_pointer() for o,c in group_members(clip.identity)}
    members=[o for o in unique_meshes(objects) if o.data.as_pointer() not in current]
    descriptors=[current_descriptor(o) for o in members]
    settings=group_settings(clip);added=[];_syncing=True
    try:
        for obj,descriptor in zip(members,descriptors):
            added.append(obj);append_member(obj,clip.identity,descriptor,settings)
        return len(members)
    except Exception:
        for obj in added: remove_member(obj,clip.identity)
        raise
    finally: _syncing=False

def add_bone_members(clip,objects):
    global _syncing
    current={o.as_pointer() for o,c in bone_group_members(clip.identity)}
    members=[];seen=set()
    for obj in objects:
        if obj.type in {'ARMATURE','EMPTY','CAMERA'} and obj.as_pointer() not in current and obj.as_pointer() not in seen:
            seen.add(obj.as_pointer());members.append(obj)
    descriptors=[current_bone_descriptor(o) for o in members]
    settings=group_settings(clip);added=[];_syncing=True
    try:
        for obj,descriptor in zip(members,descriptors):
            added.append(obj);append_bone_member(obj,clip.identity,descriptor,settings)
        return len(members)
    except Exception:
        for obj in added: remove_bone_member(obj,clip.identity)
        raise
    finally: _syncing=False

def remove_member(obj,identity):
    for index in range(len(obj.data.eiem_shape_animations)-1,-1,-1):
        if obj.data.eiem_shape_animations[index].identity==identity: obj.data.eiem_shape_animations.remove(index)
    obj.data.eiem_shape_animation_index=min(obj.data.eiem_shape_animation_index,max(0,len(obj.data.eiem_shape_animations)-1))

def remove_bone_member(obj,identity):
    for index in range(len(obj.eiem_bone_animations)-1,-1,-1):
        if obj.eiem_bone_animations[index].identity==identity: obj.eiem_bone_animations.remove(index)
    obj.eiem_bone_animation_index=min(obj.eiem_bone_animation_index,max(0,len(obj.eiem_bone_animations)-1))

def remove_group(identity):
    for obj,clip in group_members(identity): remove_member(obj,identity)
    for obj,clip in bone_group_members(identity): remove_bone_member(obj,identity)
    for material in {material for material,_clip in material_group_members(identity)}:
        _addon.material_animation.remove_track(material,identity)

def curves(action, slot_handle, target_id_type='KEY'):
    if action is None: return []
    if hasattr(action, 'fcurves'): return list(action.fcurves)
    slot=next((s for s in action.slots if s.handle==slot_handle and s.target_id_type==target_id_type),None)
    if slot is None: raise ValueError('请选择该动画的 '+target_id_type+' 插槽')
    result=[]
    for layer in action.layers:
        for strip in layer.strips:
            if hasattr(strip,'channelbag'):
                bag=strip.channelbag(slot)
                if bag: result.extend(bag.fcurves)
    return result

def shape_curves(obj, clip):
    keys=obj.data.shape_keys
    if not keys: raise ValueError('当前网格没有形态键')
    reference=keys.reference_key
    names={key.path_from_id('value'):key.name for key in keys.key_blocks if key!=reference}
    found={}
    for curve in curves(clip.action,clip.slot_handle):
        name=names.get(curve.data_path) if curve.array_index==0 else None
        if name is not None:
            if name in found: raise ValueError('动作中同一形态键存在重复曲线：'+name)
            found[name]=curve
    return found

TRANSFORM_PROPERTIES={'location','rotation_quaternion','rotation_euler','scale'}

def bone_curves(obj,clip):
    action_curves=curves(clip.action,clip.slot_handle,'OBJECT')
    if obj.type in {'EMPTY','CAMERA'}:
        tracks=[c for c in action_curves if c.data_path in TRANSFORM_PROPERTIES]
        return {'Transform':tracks} if tracks else {}
    by_path={}
    for curve in action_curves:
        path,_,prop=curve.data_path.rpartition('.')
        if prop in TRANSFORM_PROPERTIES:
            by_path.setdefault(path,[]).append(curve)
    found={}
    for bone in obj.pose.bones:
        tracks=by_path.get(bone.path_from_id())
        if tracks: found[bone.name]=tracks
    return found


def has_game_bone_curves(obj, names):
    return obj.type=='ARMATURE' and any(_addon.is_source_bone(obj.data.bones[name]) for name in names)


def compatible_action(self, action):
    return any(s.target_id_type=='KEY' for s in action.slots) if hasattr(action,'slots') else any(c.data_path.startswith('key_blocks[') for c in action.fcurves)

def compatible_bone_action(self,action):
    return any(s.target_id_type=='OBJECT' for s in action.slots) if hasattr(action,'slots') else any(c.data_path.startswith('pose.bones[') for c in action.fcurves)

def add_current(obj):
    return create_group([obj])

def export_clips(obj, addon, include_hotkeys=True, *, clips=None, control_records=None):
    result=[];keys=obj.data.shape_keys
    if not keys:return result
    for clip in obj.data.eiem_shape_animations if clips is None else clips:
        if not clip.enabled: continue
        if not clip.action: raise ValueError('形态动画缺少 Action：'+clip.label)
        if keys.animation_data and (keys.animation_data.drivers or any(not t.mute for t in keys.animation_data.nla_tracks)):
            raise ValueError('形态动画暂不导出驱动器或 NLA，请先烘焙为独立 Action')
        if clip.end<=clip.start or not math.isfinite(clip.speed) or clip.speed<=0 or clip.sample_rate<1: raise ValueError('动画范围、采样率或速度无效：'+clip.label)
        fps=bpy.context.scene.render.fps/bpy.context.scene.render.fps_base
        duration=(clip.end-clip.start)/fps;count=max(2,math.ceil(duration*clip.sample_rate-1e-4)+1)
        found=shape_curves(obj,clip);channels={}
        for name,curve in found.items():
            key=keys.key_blocks[name]
            if control_records is not None:
                channel=addon.shape_channel_name(obj,key)
                control=control_records.get(channel)
                if control is None:
                    control=dict(shape=channel,enabled=True,
                        identity='auto_'+uuid.uuid5(uuid.NAMESPACE_OID,channel).hex[:16],
                        variable='',label=name,default=key.value,minimum=key.slider_min,
                        maximum=key.slider_max,hotkey_increase='',hotkey_decrease='',hotkey_speed=1.)
                    control_records[channel]=control
                minimum,maximum,enabled=control['minimum'],control['maximum'],control['enabled']
            else:
                control=next((c for c in obj.data.eiem_shape_controls if c.shape==name),None)
                if control is None:control=addon.add_shape_control(obj,name)
                minimum,maximum,enabled=control.minimum,control.maximum,control.enabled
            if not enabled:raise ValueError('动画频道的形态控制已禁用：'+name)
            values=[float(curve.evaluate(clip.start+(clip.end-clip.start)*i/(count-1))) for i in range(count)]
            if not all(math.isfinite(v) and minimum-1e-6<=v<=maximum+1e-6 for v in values): raise ValueError('动画权重超出形态键范围：'+name)
            channels[addon.shape_channel_name(obj,key)]=values
        if not channels:continue
        result.append(dict(id=runtime_identity(clip),_groupIdentity=clip.identity,label=clip.label,key=clip.hotkey if include_hotkeys else '',duration=duration,speed=clip.speed,speedVariable=clip.speed_variable or None,loop=clip.loop,autoplay=clip.autoplay,sample_rate=clip.sample_rate,channels=channels))
    return result

def suspend_unrelated_meshes(scene, rigs):
    """Temporarily hide scene Mesh objects not referenced by any sampled rig's
    constraints, drivers, or parent chain so per-frame depsgraph evaluation does
    not recompute high-poly shape keys, armature skinning, and cloth modifiers
    thousands of times while sampling bone poses."""
    keep = set()
    def _mark(target):
        if target is not None and hasattr(target, 'as_pointer'):
            keep.add(target.as_pointer())
    for rig in rigs:
        if rig is None:
            continue
        cur = getattr(rig, 'parent', None)
        while cur is not None:
            _mark(cur)
            cur = getattr(cur, 'parent', None)
        for con in getattr(rig, 'constraints', ()):
            _mark(getattr(con, 'target', None))
        pose = getattr(rig, 'pose', None)
        if pose is not None:
            for pb in pose.bones:
                for con in pb.constraints:
                    _mark(getattr(con, 'target', None))
                    for sub in ('pole_target', 'target_space_object'):
                        _mark(getattr(con, sub, None))
        ad = getattr(rig, 'animation_data', None)
        if ad is not None:
            for drv in getattr(ad, 'drivers', ()):
                driver = getattr(drv, 'driver', None)
                if driver is not None:
                    for var in getattr(driver, 'variables', ()):
                        for tgt in getattr(var, 'targets', ()):
                            _mark(getattr(tgt, 'id', None))
    def _has_hide_anim(ob):
        ad = getattr(ob, 'animation_data', None)
        if ad is None:
            return False
        for drv in getattr(ad, 'drivers', ()):
            if getattr(drv, 'data_path', '') == 'hide_viewport':
                return True
        act = getattr(ad, 'action', None)
        if act is not None:
            try:
                fcurves = curves(act, getattr(ad, 'action_slot_handle', None), 'OBJECT')
            except Exception:
                fcurves = getattr(act, 'fcurves', ())
            for fc in fcurves:
                if getattr(fc, 'data_path', '') == 'hide_viewport':
                    return True
        return False
    view_layers = tuple(getattr(scene, 'view_layers', ()))
    suspended = []
    for ob in getattr(scene, 'objects', ()):
        if (getattr(ob, 'type', None) == 'MESH'
                and not getattr(ob, 'hide_viewport', True)
                and getattr(ob, 'library', None) is None
                and hasattr(ob, 'as_pointer') and ob.as_pointer() not in keep
                and not _has_hide_anim(ob)):
            selected_layers = []
            for vl in view_layers:
                try:
                    if ob.select_get(view_layer=vl):
                        selected_layers.append(vl)
                except (AttributeError, RuntimeError):
                    pass
            try:
                ob.hide_viewport = True
                suspended.append((ob, selected_layers))
            except (AttributeError, RuntimeError):
                pass
    return suspended


def restore_suspended_meshes(suspended):
    for item in suspended:
        if isinstance(item, tuple):
            ob, selected_layers = item
        else:
            ob, selected_layers = item, ()
        try:
            ob.hide_viewport = False
        except (AttributeError, RuntimeError):
            pass
        for vl in selected_layers:
            try:
                ob.select_set(True, view_layer=vl)
            except (AttributeError, RuntimeError):
                pass


def export_bone_clips(obj,addon,skeleton_id,include_hotkeys=True,*,animation_ids=None):
    result=[];scene=bpy.context.scene;fps=scene.render.fps/scene.render.fps_base
    basis=addon.unity_transform_matrix_to_blender_basis()
    inverse_basis=basis.inverted()
    records=addon.skeleton_author_nodes(obj)
    path_by_name={bone.name:record[0] for bone,record,source in records}
    # Blender's display bones can omit native rest scale. Express the sampled
    # motion relative to that display rest, then compose it with native rest.
    rest_conversion={}
    for bone,record,_ in records:
        _,_,p,q,s=record
        native_rest=Matrix.LocRotScale(Vector(p),Quaternion((q[3],q[0],q[1],q[2])),Vector(s))
        display_rest=bone.parent.matrix_local.inverted()@bone.matrix_local if bone.parent else bone.matrix_local
        rest_conversion[bone.name]=native_rest @ (inverse_basis@display_rest@basis).inverted()
    for clip in obj.eiem_bone_animations:
        if not clip.enabled or (animation_ids is not None and clip.identity not in animation_ids): continue
        if not clip.action: raise ValueError('骨骼/挂点动画缺少 Action：'+clip.label)
        animation=obj.animation_data
        if animation and (animation.drivers or any(not track.mute for track in animation.nla_tracks)):
            raise ValueError('骨骼/挂点动画暂不导出驱动器或 NLA，请先烘焙为独立 Action')
        if clip.end<=clip.start or not math.isfinite(clip.speed) or clip.speed<=0 or clip.sample_rate<1:
            raise ValueError('动画范围、采样率或速度无效：'+clip.label)
        found=bone_curves(obj,clip)
        selected=list(found)
        facial=face_curves(obj,clip)
        if not selected and not facial:continue
        missing=[name for name in selected if name not in path_by_name]
        if missing: raise ValueError('骨骼/挂点动画找不到骨架路径：'+missing[0])
        if has_game_bone_curves(obj,selected) and not clip.game_clock:
            raise ValueError(clip.label+' 包含游戏骨骼，请启用「跟随游戏动作」后导出。')
        duration=(clip.end-clip.start)/fps
        count=max(2,math.ceil(duration*clip.sample_rate-1e-4)+1)
        face_tracks={name:[min(1,max(0,float(curve.evaluate(clip.start+(clip.end-clip.start)*i/(count-1)))))
                           for i in range(count)] for name,curve in facial.items()}
        tracks={name:[] for name in selected}
        original_frame,original_subframe=scene.frame_current,scene.frame_subframe
        had_animation=obj.animation_data is not None
        animation=obj.animation_data_create()
        original_action=animation.action
        original_slot=getattr(animation,'action_slot',None)
        old_pose=[(obj.pose.bones[name],obj.pose.bones[name].matrix_basis.copy()) for name in selected]
        suspended=suspend_unrelated_meshes(scene,(obj,)) if selected else []
        with eiem_face_rig.suspend_live_solver():
            try:
                animation.action=clip.action
                if hasattr(clip.action,'slots'):
                    slot=next((item for item in clip.action.slots
                               if item.handle==clip.slot_handle and item.target_id_type=='OBJECT'),None)
                    if slot is None:raise ValueError('骨骼/挂点动画缺少匹配的 Action 插槽：'+clip.label)
                    animation.action_slot=slot
                depsgraph=bpy.context.evaluated_depsgraph_get()
                depsgraph.update()
                prev_rot={}
                for index in range(count if selected else 0):
                    frame=clip.start+(clip.end-clip.start)*index/(count-1)
                    whole=math.floor(frame);scene.frame_set(whole,subframe=frame-whole)
                    evaluated=obj.evaluated_get(depsgraph)
                    pose_bones=evaluated.pose.bones
                    for name in selected:
                        pose=pose_bones.get(name)
                        if pose is None: raise ValueError('求值后的骨架缺少骨骼：'+name)
                        local=pose.matrix.copy()
                        if pose.parent: local=pose.parent.matrix.inverted()@local
                        local=rest_conversion[name]@inverse_basis@local@basis
                        position,rotation,scale=local.decompose()
                        rebuilt=Matrix.LocRotScale(position,rotation,scale)
                        if (max(abs(local[r][c]-rebuilt[r][c])
                                                 for r in range(4) for c in range(4))>1e-4):
                            raise ValueError('骨骼/挂点动画包含不可表达的剪切或缩放：'+name)
                        rotation.normalize()
                        pq=prev_rot.get(name)
                        if pq is not None and pq.dot(rotation)<0.0:
                            rotation.negate()
                        prev_rot[name]=rotation.copy()
                        sample=tuple(position)+(rotation.x,rotation.y,rotation.z,rotation.w)+tuple(scale)
                        if not all(math.isfinite(value) for value in sample):
                            raise ValueError('骨骼/挂点动画包含无效 TRS：'+name)
                        tracks[name].append(sample)
            finally:
                restore_suspended_meshes(suspended)
                animation.action=original_action
                if original_action and original_slot is not None:animation.action_slot=original_slot
                if not had_animation:obj.animation_data_clear()
                scene.frame_set(original_frame,subframe=original_subframe)
                for bone,matrix in old_pose:bone.matrix_basis=matrix
        payload=addon.bone_animation.encode_animation(dict(
            id=runtime_identity(clip),skeleton=skeleton_id,duration=duration,
            sample_rate=int(clip.sample_rate),loop=clip.loop,
            tracks=[dict(path=path_by_name[name],samples=values)
                    for name,values in tracks.items()])) if tracks else None
        result.append(dict(id=runtime_identity(clip),_groupIdentity=clip.identity,skeleton=skeleton_id,data=payload,
            label=clip.label,key=clip.hotkey if include_hotkeys else '',
            duration=duration,speed=clip.speed,speedVariable=clip.speed_variable or None,loop=clip.loop,autoplay=clip.autoplay,
            sample_rate=int(clip.sample_rate),clock='game' if clip.game_clock else 'eff',face_tracks=face_tracks))
    return result

def _camera_data_slot(obj, clip):
    if obj.type != 'CAMERA' or not clip.action or not hasattr(clip.action, 'slots'):
        return None
    handle = getattr(clip, 'camera_data_slot_handle', 0)
    if handle:
        slot = next((s for s in clip.action.slots if s.handle == handle and s.target_id_type == 'CAMERA'), None)
        if slot is not None:
            return slot
    return next((s for s in clip.action.slots if s.target_id_type == 'CAMERA'), None)


def _camera_cut_indices(obj, clip, frames):
    """Detect sample indices i where a CONSTANT camera keyframe switches between frames[i] and frames[i+1]."""
    all_curves = list(curves(clip.action, clip.slot_handle, 'OBJECT'))
    cam_slot = _camera_data_slot(obj, clip)
    if cam_slot is not None:
        all_curves.extend(curves(clip.action, cam_slot.handle, 'CAMERA'))
    elif obj.data and obj.data.animation_data and obj.data.animation_data.action:
        ad = obj.data.animation_data
        all_curves.extend(curves(ad.action, getattr(getattr(ad, 'action_slot', None), 'handle', 0), 'CAMERA'))
    intervals = []
    for curve in all_curves:
        pts = curve.keyframe_points
        for i in range(len(pts) - 1):
            if pts[i].interpolation == 'CONSTANT':
                intervals.append((pts[i].co.x, pts[i + 1].co.x))
    if not intervals:
        return []
    cuts = []
    for i in range(len(frames) - 1):
        f0, f1 = frames[i], frames[i + 1]
        if any(f0 < b - 1e-5 and b <= f1 + 1e-5 for _a, b in intervals):
            cuts.append(i)
    return cuts


def export_camera_clips(obj, addon, include_hotkeys=True, *, anchor_rig=None, clips=None, animation_ids=None):
    """Sample CAMERA object(s) relative to anchor_rig into Unity camera TRS + vertical FOV + hard cuts,
    or emit a lossless EFF_CAMERA_VMD_CURVES/1 payload when camera_use_vmd_curve is enabled."""
    import os
    result = []
    if obj.type != 'CAMERA' or not obj.data:
        return result
    scene = bpy.context.scene
    fps = scene.render.fps / scene.render.fps_base
    basis = addon.unity_transform_matrix_to_blender_basis()
    inverse_basis = basis.inverted()
    cam_flip = Matrix.Diagonal((1.0, 1.0, -1.0, 1.0))
    for clip in (obj.eiem_bone_animations if clips is None else clips):
        if not clip.enabled or (animation_ids is not None and clip.identity not in animation_ids):
            continue
        if not clip.action:
            raise ValueError('相机动画缺少 Action：' + clip.label)
        if clip.end <= clip.start or not math.isfinite(clip.speed) or clip.speed <= 0 or clip.sample_rate < 1:
            raise ValueError('相机动画范围、采样率或速度无效：' + clip.label)
        space = getattr(clip, 'camera_space', 'stage') or 'stage'
        height_ref = float(getattr(clip, 'camera_height_ref', 0.0) or 0.0)
        height_scale_mode = getattr(clip, 'camera_height_scale_mode', 'uniform') or 'uniform'
        raw_vmd = (getattr(clip, 'camera_vmd_path', '') or '').strip()
        if getattr(clip, 'camera_use_vmd_curve', False) and raw_vmd:
            resolved_vmd = bpy.path.abspath(raw_vmd)
            if not os.path.isfile(resolved_vmd):
                raise ValueError('镜头曲线引用的源 VMD 文件不存在（可关闭「无损原版 VMD 曲线」改用 Blender 采样导出）：' + resolved_vmd)
            if __package__:
                from . import eiem_vmd_import
            else:
                import eiem_vmd_import
            curve_clip = eiem_vmd_import.build_vmd_camera_curve_clip(
                resolved_vmd, runtime_identity(clip), clip.label,
                scale=float(getattr(clip, 'camera_vmd_scale', 0.08) or 0.08),
                start=int(getattr(clip, 'camera_vmd_start', 0) or 0),
                end=int(getattr(clip, 'camera_vmd_end', -1)),
                space=space, height_ref=height_ref, height_scale_mode=height_scale_mode,
                loop=bool(clip.loop), autoplay=bool(clip.autoplay),
                key=clip.hotkey if include_hotkeys else '')
            curve_clip['_groupIdentity'] = clip.identity
            curve_clip['speed'] = clip.speed
            curve_clip['speedVariable'] = clip.speed_variable or None
            curve_clip['sample_rate'] = int(clip.sample_rate)
            result.append(curve_clip)
            continue
        duration = (clip.end - clip.start) / fps
        count = max(2, math.ceil(duration * clip.sample_rate - 1e-4) + 1)
        frames = [clip.start + (clip.end - clip.start) * i / (count - 1) for i in range(count)]
        cam_slot = _camera_data_slot(obj, clip)
        cam_data_curves = curves(clip.action, cam_slot.handle, 'CAMERA') if cam_slot is not None else []
        has_near_curve = any(c.data_path == 'clip_start' for c in cam_data_curves)

        original_frame, original_subframe = scene.frame_current, scene.frame_subframe
        had_obj_anim = obj.animation_data is not None
        obj_anim = obj.animation_data_create()
        orig_obj_action, orig_obj_slot = obj_anim.action, getattr(obj_anim, 'action_slot', None)
        had_cam_anim = obj.data.animation_data is not None
        cam_anim = obj.data.animation_data_create() if cam_slot is not None else obj.data.animation_data
        orig_cam_action = cam_anim.action if cam_anim else None
        orig_cam_slot = getattr(cam_anim, 'action_slot', None) if cam_anim else None
        transforms, fovs, nears = [], [], ([] if has_near_curve else None)
        try:
            obj_anim.action = clip.action
            if hasattr(clip.action, 'slots'):
                slot = next((s for s in clip.action.slots
                             if s.handle == clip.slot_handle and s.target_id_type == 'OBJECT'), None)
                if slot is None:
                    raise ValueError('相机动画缺少匹配的 OBJECT 插槽：' + clip.label)
                obj_anim.action_slot = slot
            if cam_slot is not None and cam_anim is not None:
                cam_anim.action = clip.action
                cam_anim.action_slot = cam_slot
            depsgraph = bpy.context.evaluated_depsgraph_get()
            prev_cam_rot = None
            for frame in frames:
                whole = math.floor(frame)
                scene.frame_set(whole, subframe=frame - whole)
                depsgraph.update()
                eval_cam = obj.evaluated_get(depsgraph)
                anchor_inv = (anchor_rig.evaluated_get(depsgraph).matrix_world.inverted()
                              if anchor_rig is not None else Matrix.Identity(4))
                local_blender = anchor_inv @ eval_cam.matrix_world
                local_unity = inverse_basis @ local_blender @ cam_flip
                pos, rot, _scale = local_unity.decompose()
                rot.normalize()
                if prev_cam_rot is not None and prev_cam_rot.dot(rot) < 0.0:
                    rot.negate()
                prev_cam_rot = rot.copy()
                sample = (float(pos.x), float(pos.y), float(pos.z),
                          float(rot.x), float(rot.y), float(rot.z), float(rot.w),
                          1.0, 1.0, 1.0)
                if not all(math.isfinite(v) for v in sample):
                    raise ValueError('相机动画包含无效变换：' + clip.label)
                transforms.append(sample)
                fov_deg = max(1.0, min(179.0, float(math.degrees(eval_cam.data.angle_y))))
                fovs.append(fov_deg)
                if nears is not None:
                    nears.append(max(0.005, float(eval_cam.data.clip_start)))
        finally:
            obj_anim.action = orig_obj_action
            if orig_obj_action and orig_obj_slot is not None:
                obj_anim.action_slot = orig_obj_slot
            if not had_obj_anim:
                obj.animation_data_clear()
            if cam_anim is not None:
                cam_anim.action = orig_cam_action
                if orig_cam_action and orig_cam_slot is not None:
                    cam_anim.action_slot = orig_cam_slot
                if not had_cam_anim:
                    obj.data.animation_data_clear()
            scene.frame_set(original_frame, subframe=original_subframe)
        cuts = _camera_cut_indices(obj, clip, frames)
        result.append(dict(
            id=runtime_identity(clip), _groupIdentity=clip.identity,
            label=clip.label, key=clip.hotkey if include_hotkeys else '',
            duration=duration, speed=clip.speed, speedVariable=clip.speed_variable or None,
            loop=clip.loop, autoplay=clip.autoplay, sample_rate=int(clip.sample_rate),
            transforms=transforms, fovs=fovs, nears=nears,
            space=space, height_ref=height_ref, height_scale_mode=height_scale_mode,
            cuts=cuts))
    return result


def collect_audio_tracks(objects, include_hotkeys=True, *, animation_ids=None, exported_groups=None):
    """Collect attached audio clips from exported EFF_PG_bone_animation members."""
    import os
    fps = bpy.context.scene.render.fps / bpy.context.scene.render.fps_base
    tracks = {}
    for obj in objects:
        for clip in getattr(obj, 'eiem_bone_animations', ()):
            if not clip.enabled:
                continue
            if animation_ids is not None and clip.identity not in animation_ids:
                continue
            if exported_groups is not None and clip.identity not in exported_groups:
                continue
            raw_path = getattr(clip, 'audio_path', '') or ''
            if not raw_path.strip():
                continue
            resolved = bpy.path.abspath(raw_path)
            if not os.path.isfile(resolved):
                raise ValueError('动画关联的音频文件不存在：' + resolved)
            rid = runtime_identity(clip)
            audio_id = 'Audio' + rid
            if audio_id in tracks:
                continue
            duration = max(0.01, (clip.end - clip.start) / fps)
            tracks[audio_id] = dict(
                id=audio_id, sourcePath=resolved, label=(clip.label or rid) + ' 音频',
                duration=duration, volume=float(getattr(clip, 'audio_volume', 1.0)),
                offset=float(getattr(clip, 'audio_offset', 0.0)),
                loop=bool(clip.loop), autoplay=bool(clip.autoplay),
                mute_game_bgm=bool(getattr(clip, 'audio_mute_bgm', False)),
                key='', bind_clip=rid, master=bool(getattr(clip, 'audio_master', True)))
    return list(tracks.values())


class EFF_PG_animation_channel(bpy.types.PropertyGroup):
    enabled: BoolProperty(name='参与播放',default=True)
class EFF_PG_shape_animation(bpy.types.PropertyGroup):
    identity: StringProperty()
    runtime_id: StringProperty(options={'HIDDEN'})
    speed_variable: StringProperty(options={'HIDDEN'})
    label: StringProperty(name='名称',default='动画片段',update=sync_settings)
    enabled: BoolProperty(name='导出',default=True,update=sync_settings)
    action: PointerProperty(name='形态 Action',type=bpy.types.Action,poll=compatible_action)
    slot_handle: IntProperty(name='Action 插槽')
    start: FloatProperty(name='起始帧',default=1,update=sync_settings)
    end: FloatProperty(name='结束帧',default=60,update=sync_settings)
    loop: BoolProperty(name='循环播放',default=True,update=sync_settings)
    autoplay: BoolProperty(name='初始自动播放',default=False,update=sync_settings)
    speed: FloatProperty(name='默认倍率',default=1,min=.001,update=sync_settings)
    sample_rate: IntProperty(name='采样率',default=60,min=1,update=sync_settings)
    advanced: BoolProperty(name='更多设置',default=False)
    expanded: BoolProperty(name='展开网格频道',default=True)
    hotkey: StringProperty(name='游戏快捷键',update=sync_settings)
    channels: CollectionProperty(type=EFF_PG_animation_channel)

class EFF_PG_bone_animation(bpy.types.PropertyGroup):
    identity: StringProperty()
    runtime_id: StringProperty(options={'HIDDEN'})
    speed_variable: StringProperty(options={'HIDDEN'})
    label: StringProperty(name='名称',default='动画片段',update=sync_settings)
    enabled: BoolProperty(name='导出',default=True,update=sync_settings)
    action: PointerProperty(name='骨骼 / 挂点 Action',type=bpy.types.Action,poll=compatible_bone_action)
    slot_handle: IntProperty(name='Action 插槽')
    shared_bone_slot: BoolProperty(options={'HIDDEN'})
    start: FloatProperty(name='起始帧',default=1,update=sync_settings)
    end: FloatProperty(name='结束帧',default=60,update=sync_settings)
    loop: BoolProperty(name='循环播放',default=True,update=sync_settings)
    autoplay: BoolProperty(name='初始自动播放',default=False,update=sync_settings)
    game_clock: BoolProperty(name='跟随游戏动作',description='按游戏当前动作相位播放骨骼及游戏表情')
    face_avatar_path: StringProperty(name='表情预览 Avatar JSON',subtype='FILE_PATH')
    camera_space: EnumProperty(name='镜头空间',items=(
        ('stage','舞台空间（锁定起点）','起始瞬间锁定角色锚点'),
        ('actor','跟随角色（实时锚点）','每帧跟随角色实时位置与朝向')),default='stage')
    camera_height_ref: FloatProperty(name='参考身高（米）',default=0.0,min=0.0,soft_max=2.5,
                                     description='0 不缩放；填源模型头高×比例（Tda 约 1.2204）可按角色身高自动对齐镜位')
    camera_height_scale_mode: EnumProperty(name='身高缩放模式',items=(
        ('y_only','仅高度与镜距（推荐舞蹈/多人）','按身高缩放垂直 Y 高度与极坐标镜距，保持多人水平构图不跑偏'),
        ('uniform','全轴等比（单人近景）','X/Y/Z 与镜距按身高全轴等比缩放')),default='uniform')
    camera_use_vmd_curve: BoolProperty(name='无损原版 VMD 曲线 (camera.curve=1)',default=False,
                                       description='直接导出原版 VMD 6 通道贝塞尔极坐标曲线与 1 帧硬切（关闭则导出手修后的 Blender 相机采样）')
    camera_vmd_path: StringProperty(name='源镜头 VMD',subtype='FILE_PATH',
                                    description='用于 camera.curve=1 无损导出的原始 VMD 镜头文件路径')
    camera_vmd_scale: FloatProperty(name='VMD 位移比例',default=0.08,min=0.001,soft_max=1.0,options={'HIDDEN'})
    camera_vmd_start: IntProperty(name='VMD 起始帧',default=0,min=0,options={'HIDDEN'})
    camera_vmd_end: IntProperty(name='VMD 结束帧',default=-1,min=-1,options={'HIDDEN'})
    camera_data_slot_handle: IntProperty(options={'HIDDEN'})
    audio_path: StringProperty(name='配乐 / 语音文件',subtype='FILE_PATH',
                               description='可选 WAV/MP3/FLAC/M4A 音频文件，随该动画同步播放（自动使用 script_version=3）')
    audio_volume: FloatProperty(name='音频音量',default=1.0,min=0.0,max=2.0)
    audio_offset: FloatProperty(name='音频偏移（秒）',default=0.0)
    audio_mute_bgm: BoolProperty(name='播放时静音游戏 BGM',default=False)
    audio_master: BoolProperty(name='音频为主时钟',default=True)
    speed: FloatProperty(name='默认倍率',default=1,min=.001,update=sync_settings)
    sample_rate: IntProperty(name='采样率',default=60,min=1,update=sync_settings)
    advanced: BoolProperty(name='更多设置',default=False)
    expanded: BoolProperty(name='展开骨骼频道',default=True)
    hotkey: StringProperty(name='游戏快捷键',update=sync_settings)
    channels: CollectionProperty(type=EFF_PG_animation_channel)

def fit_clip_range(clip):
    frames = [point.co.x for obj, member in group_members(clip.identity)
              for curve in shape_curves(obj, member).values()
              for point in curve.keyframe_points]
    for obj, member in bone_group_members(clip.identity):
        tracks = bone_curves(obj, member)
        frames.extend(point.co.x for curves_for_bone in tracks.values()
                      for curve in curves_for_bone for point in curve.keyframe_points)
        frames.extend(point.co.x for curve in face_curves(obj, member).values()
                      for point in curve.keyframe_points)
    for _material, _member, track in material_group_tracks(clip.identity, material_group_members(clip.identity)):
        frames.extend(point.co.x for curve in track['curves'].values()
                      for point in curve.keyframe_points)
    if not frames:
        raise ValueError('当前动画没有关键帧')
    clip.start = min(frames)
    clip.end = max(max(frames), clip.start + 1)


def stop_preview(context):
    cls=EFF_OT_animation_preview;saved=cls._saved
    if not saved: return
    if context.screen and context.screen.is_animation_playing: bpy.ops.screen.animation_cancel(restore_frame=False)
    live=[]
    for record in saved['members']:
        target=record['target']
        try:
            anim=target.animation_data
        except ReferenceError:
            continue
        if anim:
            anim.action=record['action']
            if record['action'] and record['slot']: anim.action_slot=record['slot']
        if not record['had_animation']: target.animation_data_clear()
        live.append(record)
    scene=saved['scene'];scene.frame_start=saved['start'];scene.frame_end=saved['end'];scene.frame_set(saved['frame'],subframe=saved['subframe'])
    for record in live:
        for key,value in record.get('values',()): key.value=value
        for bone,matrix in record.get('pose',()): bone.matrix_basis=matrix
        for owner_path,property_name,value in record.get('properties',()):
            try:
                owner=record['target'].path_resolve(owner_path)
            except ValueError:
                continue  # The author removed this property during preview.
            setattr(owner,property_name,value)
    bpy.data.actions.remove(saved['preview']);cls._saved=None


@bpy.app.handlers.persistent
def stop_preview_before_scene_change(*_args):
    stop_preview(bpy.context)


def copy_preview_curve(target, source, start, speed, source_frames, *, target_path=None):
    # Blender's copy API adds under the original path before we can remap it.
    source_path_free = (target_path is None or target_path == source.data_path
                        or target.find(source.data_path, index=source.array_index) is None)
    if source_path_free and source.keyframe_points and not source.modifiers and not source.sampled_points:
        curve=target.new_from_fcurve(source)
        if target_path is not None:
            curve.data_path = target_path
        for point in curve.keyframe_points:
            left, right=point.handle_left.copy(), point.handle_right.copy()
            point.handle_left_type=point.handle_right_type='FREE'
            point.co.x=1+(point.co.x-start)/speed
            point.handle_left=(1+(left.x-start)/speed,left.y)
            point.handle_right=(1+(right.x-start)/speed,right.y)
    else:
        curve=target.new(data_path=target_path or source.data_path,index=source.array_index)
        curve.keyframe_points.add(len(source_frames))
        for point,frame in zip(curve.keyframe_points,source_frames):
            point.co=(1+(frame-start)/speed,source.evaluate(frame))
            point.interpolation='LINEAR'
    curve.update()


def start_preview(context,clip):
    cls=EFF_OT_animation_preview
    if cls._saved: raise ValueError('请先停止当前插件预览')
    if clip.end<=clip.start or not math.isfinite(clip.speed) or clip.speed<=0: raise ValueError('动画范围或速度无效')
    members=group_members(clip.identity);planned=[];bone_members=bone_group_members(clip.identity);planned_bones=[];seen=set()
    count=max(2,math.ceil((clip.end-clip.start)/clip.speed)+1)
    source_frames=[clip.start+(clip.end-clip.start)*i/(count-1) for i in range(count)]
    # Check every member before replacing the first Action. An invalid slot or
    # removed channel must not leave a partial preview in the author's scene.
    for obj,member in members:
        keys=obj.data.shape_keys
        if not keys or not member.action:continue
        found=shape_curves(obj,member);selected=list(found)
        if not selected:continue
        if keys.as_pointer() in seen: raise ValueError('多个动画成员共用 Shape Keys 数据，请先建立独立副本')
        seen.add(keys.as_pointer());planned.append((keys,found,selected))
    for obj,member in bone_members:
        if not member.action: raise ValueError(obj.name+'：骨骼/挂点动画缺少 Action')
        found=bone_curves(obj,member);selected=list(found)
        facial={}
        if obj.type=='ARMATURE' and (member.face_avatar_path or eiem_face_rig.has_avatar(obj)):
            native=face_curves(obj,member)
            if native:
                basis=_addon.unity_transform_matrix_to_blender_basis()
                if member.face_avatar_path:
                    plan=eiem_vmd_face.face_plan(bpy.path.abspath(member.face_avatar_path),native,
                        eiem_vmd_retarget.source_bones(obj),basis)
                else:
                    plan=eiem_face_rig.build_legacy_face_plan(obj,native,basis)
                if plan is not None:
                    facial=eiem_vmd_face.sample_face(native,plan,source_frames)
                    facial={name:samples for name,samples in facial.items() if name not in found}
        if not selected and not facial:continue
        if obj.as_pointer() in seen: raise ValueError('动画组重复包含同一对象：'+obj.name)
        seen.add(obj.as_pointer());planned_bones.append((obj,found,selected,facial))
    planned_materials={}
    for material,_member,track in material_group_tracks(clip.identity,material_group_members(clip.identity)):
        channels=planned_materials.setdefault(material,{})
        for curve in track['curves'].values():
            key=(track['source_path'],curve.array_index)
            if channels.setdefault(key,curve)!=curve:
                raise ValueError(material.name+' 在此组有多个动画写入同一材质参数')
    if not (planned or planned_bones or planned_materials):
        raise ValueError('播放组没有可供离线预览的轨道')
    preview=bpy.data.actions.new('EFF 动画组预览');scene=context.scene
    saved=dict(scene=scene,start=scene.frame_start,end=scene.frame_end,frame=scene.frame_current,subframe=scene.frame_subframe,preview=preview,members=[])
    cls._saved=saved
    try:
        strip=preview.layers.new('预览').strips.new(type='KEYFRAME')
        duration_frames=(clip.end-clip.start)/clip.speed
        for keys,found,selected in planned:
            had_animation=bool(keys.animation_data);keys.animation_data_create();anim=keys.animation_data
            saved['members'].append(dict(target=keys,action=anim.action,slot=getattr(anim,'action_slot',None),had_animation=had_animation,values=[(k,k.value) for k in keys.key_blocks]))
            slot=preview.slots.new(id_type='KEY',name=keys.name);bag=strip.channelbag(slot,ensure=True)
            for name in selected:
                copy_preview_curve(bag.fcurves,found[name],clip.start,clip.speed,source_frames)
            anim.action=preview;anim.action_slot=slot
        for obj,found,selected,facial in planned_bones:
            had_animation=bool(obj.animation_data);obj.animation_data_create();anim=obj.animation_data
            pose=[(obj.pose.bones[name],obj.pose.bones[name].matrix_basis.copy())
                  for name in (*selected,*facial)] if obj.type=='ARMATURE' else []
            saved['members'].append(dict(target=obj,action=anim.action,slot=getattr(anim,'action_slot',None),had_animation=had_animation,pose=pose))
            slot=preview.slots.new(id_type='OBJECT',name=obj.name);bag=strip.channelbag(slot,ensure=True)
            for name in selected:
                for source_curve in found[name]:
                    copy_preview_curve(bag.fcurves,source_curve,clip.start,clip.speed,source_frames)
            if facial:
                from .eiem_vmd_import import _write_pose
                _write_pose(bag.fcurves,obj,[1+duration_frames*i/(count-1) for i in range(count)],facial)
            anim.action=preview;anim.action_slot=slot
            if obj.type=='CAMERA' and obj.data:
                member=bone_member_clip(clip.identity,obj)
                cam_slot=_camera_data_slot(obj,member) if member else None
                if cam_slot is not None:
                    cam_curves=curves(member.action,cam_slot.handle,'CAMERA')
                    if cam_curves:
                        had_cam=bool(obj.data.animation_data);cam_anim=obj.data.animation_data_create()
                        saved['members'].append(dict(target=obj.data,action=cam_anim.action,
                                                     slot=getattr(cam_anim,'action_slot',None),
                                                     had_animation=had_cam,
                                                     properties=[('', 'lens', float(obj.data.lens))]))
                        pslot=preview.slots.new(id_type='CAMERA',name=obj.data.name)
                        pbag=strip.channelbag(pslot,ensure=True)
                        for source_curve in cam_curves:
                            copy_preview_curve(pbag.fcurves,source_curve,clip.start,clip.speed,source_frames)
                        cam_anim.action=preview;cam_anim.action_slot=pslot
        for material,channels in planned_materials.items():
            properties=[]
            for path in dict.fromkeys(path for path,_ in channels):
                owner_path,_,property_name=path.rpartition('.')
                owner=material.path_resolve(owner_path)
                value=getattr(owner,property_name)
                properties.append((owner_path,property_name,value if isinstance(value,(int,float)) else tuple(value)))
            had_animation=bool(material.animation_data)
            anim=material.animation_data_create()
            saved['members'].append(dict(target=material,action=anim.action,slot=anim.action_slot,
                                         had_animation=had_animation,properties=properties))
            slot=preview.slots.new(id_type='MATERIAL',name=material.name)
            bag=strip.channelbag(slot,ensure=True)
            for (path, _), source_curve in channels.items():
                copy_preview_curve(bag.fcurves, source_curve, clip.start, clip.speed, source_frames,
                                   target_path=path)
            anim.action=preview;anim.action_slot=slot
        scene.frame_start=1;scene.frame_end=math.ceil(1+duration_frames);scene.frame_set(1)
        if context.screen and not context.screen.is_animation_playing: bpy.ops.screen.animation_play()
    except Exception:
        stop_preview(context);raise

class EFF_OT_animation_preview(bpy.types.Operator):
    bl_options={'INTERNAL'}
    bl_idname='eiem.animation_preview';bl_label='预览动画'
    stop: BoolProperty(default=False)
    identity: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    _saved=None
    def execute(self,context):
        try:
            if self.stop:
                stop_preview(context)
                return {'FINISHED'}
            clip=(next((item for item in all_groups() if item.identity==self.identity),None)
                  if self.identity else active_clip(context))
            if not clip: raise ValueError('请先选择播放组')
            start_preview(context,clip)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError,StopIteration) as error:self.report({'ERROR'},str(error));return {'CANCELLED'}


_classes=(EFF_PG_animation_channel,EFF_PG_shape_animation,EFF_PG_bone_animation,EFF_OT_animation_preview)
def register(addon):
    global _addon
    _addon=addon
    animation_ui.register(sys.modules[__name__])
    for cls in _classes:bpy.utils.register_class(cls)
    bpy.types.Mesh.eiem_shape_animations=CollectionProperty(type=EFF_PG_shape_animation)
    bpy.types.Mesh.eiem_shape_animation_index=IntProperty(default=0,min=0)
    bpy.types.Object.eiem_bone_animations=CollectionProperty(type=EFF_PG_bone_animation)
    bpy.types.Object.eiem_bone_animation_index=IntProperty(default=0,min=0)
    bpy.types.Scene.eiem_animation_group=StringProperty(name='当前 EFF 动作')
    for handlers in (bpy.app.handlers.save_pre,bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre):
        handlers.append(stop_preview_before_scene_change)
def unregister():
    stop_preview(bpy.context)
    for handlers in (bpy.app.handlers.save_pre,bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre):
        handlers.remove(stop_preview_before_scene_change)
    del bpy.types.Object.eiem_bone_animation_index;del bpy.types.Object.eiem_bone_animations
    del bpy.types.Mesh.eiem_shape_animation_index;del bpy.types.Mesh.eiem_shape_animations
    del bpy.types.Scene.eiem_animation_group
    for cls in reversed(_classes):bpy.utils.unregister_class(cls)
    animation_ui.unregister()
